"""Test the WeaveMessage to CapabilityRequest extraction boundary."""

import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys

import yaml
from jsonschema.exceptions import ValidationError

from claude import claude_structured_output, parse_response, request_body
from extraction import clean_text, json_value_schema, nonblank, object_schema, validate


FIXTURES = Path(__file__).resolve().parent / "weave-chat-capability-request"
ROUTE = ("image_search", "image_search")
MESSAGE_IDS = ("request_id", "user_id", "session_id", "conversation_id", "message_id")
REQUEST_IDS = ("request_id", "session_id", "user_id")
STRING = {"type": "string"}
NULL = {"type": "null"}
NULLABLE_STRING = {"anyOf": [STRING, NULL]}


def read_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_catalog(path):
    catalog = read_yaml(path)["weave_chat_capability_list"]
    [entry] = catalog["capabilities"]
    if (entry["capability_id"], entry["operation_id"]) != ROUTE:
        raise ValueError("The Weave test catalog must contain image_search / image_search")
    if entry["request_text"] != {"argument_key": "query", "required": True}:
        raise ValueError("The image search route requires the query argument")
    if entry["required_context"] or not nonblank(entry["definition_ref"]):
        raise ValueError("Expected no additional route prerequisites and a named definition")
    return catalog, entry


def response_schema(entry, weave_input=None):
    # Claude receives the closed, normalized Chat response shape used by these fixtures.
    creator_response = object_schema({"message": NULLABLE_STRING, "custom_input": NULLABLE_STRING})
    frequency = object_schema(dict.fromkeys(("dimension", "timestamp", "content"), NULLABLE_STRING))
    node = object_schema({
        "node_id": STRING,
        "capability_id": {"const": entry["capability_id"]},
        "operation_id": {"const": entry["operation_id"]},
        "definition_ref": {"const": entry["definition_ref"]},
        "depends_on": {"type": "array", "items": STRING},
        "input_mapping": object_schema({"search_brief": STRING}),
        "result": NULL,
        "status": {"const": "pending"},
        "attempt_id": STRING,
    })
    request = object_schema({
        "request_id": STRING,
        "operation_id": {"const": entry["operation_id"]},
        "user_id": STRING,
        "session_id": STRING,
        "context": object_schema({
            "user_response": {"anyOf": [creator_response, NULL]},
            "weave_input": json_value_schema(weave_input, field="weave_input"),
            "human_context": object_schema({"frequencies": {"type": "array", "items": frequency}}),
        }),
        "capabilities": {"type": "array", "items": node},
    })
    return object_schema({"capability_request": {"anyOf": [request, NULL]}})


def fixture_inputs(case):
    message = deepcopy(case.get("weave_message", {
        "request_id": f"request_{case['id']}",
        "user_id": "user_weave_fixture",
        "session_id": "session_weave_fixture",
        "conversation_id": "conversation_weave_fixture",
        "message_id": case["id"],
        "message": case.get("message", ""),
        "metadata": {
            "source": case.get("source", "chat"),
            "stage_id": case.get("stage_id"),
            "stage_version": case.get("stage_version"),
            "timestamp": "2026-01-01T12:00:00Z",
        },
    }))
    text = message.get("message") if isinstance(message, dict) else None
    weave_input = deepcopy(case.get("weave_input", {"message": text}))
    return message, weave_input


def prepare_case(case, *, inputs=None):
    message, weave_input = fixture_inputs(case) if inputs is None else inputs
    if not isinstance(message, dict) or set(message) != {*MESSAGE_IDS, "message", "metadata"}:
        raise ValueError("WeaveMessage must contain exactly its contract fields")
    for key in MESSAGE_IDS:
        if not nonblank(message.get(key)):
            raise ValueError(f"Missing weave_message.{key}")
    if not isinstance(message["message"], str):
        raise ValueError("weave_message.message must be a string")
    metadata = message["metadata"]
    if set(metadata) != {"source", "stage_id", "stage_version", "timestamp"}:
        raise ValueError("WeaveMessage metadata must contain exactly its contract fields")
    if metadata["source"] not in ("stage", "chat"):
        raise ValueError("weave_message.metadata.source must be stage or chat")
    if metadata["stage_id"] is not None and not isinstance(metadata["stage_id"], str):
        raise ValueError("stage_id must be a string or null")
    if metadata["stage_version"] is not None and type(metadata["stage_version"]) is not int:
        raise ValueError("stage_version must be an integer or null")
    timestamp = metadata["timestamp"]
    if isinstance(timestamp, datetime):
        metadata["timestamp"] = timestamp.isoformat()
    elif isinstance(timestamp, str):
        datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    else:
        raise ValueError("weave_message.metadata.timestamp must be an ISO 8601 datetime")

    # Resolution of the originating turn and reference is a fixture input, outside the model.
    creator = {
        "message": clean_text(case.get("creator_message"), "creator_message"),
        "custom_input": clean_text(case.get("creator_custom_input"), "creator_custom_input"),
    }
    response = creator if case.get("origin_verified", True) and any(creator.values()) else None
    reference = clean_text(case.get("verified_reference"), "verified_reference") if response else None
    if weave_input is not None and not isinstance(weave_input, dict):
        raise ValueError("weave_input must be an object or null")
    runtime = {
        **{key: message[key] for key in REQUEST_IDS},
        "node_id": "weave_chat_image_search",
        "attempt_id": f"attempt_{case['id']}",
        "search_allowed": (
            response is not None and nonblank(message["message"]) and case.get("search_allowed", True) is True
        ),
        "user_response": response,
        "weave_input": weave_input,
        "human_context": {"frequencies": deepcopy(case.get("frequencies", []))},
        "verified_reference": reference,
    }
    return {"weave_message": message, "runtime_metadata": runtime}


def build_candidate(entry, runtime, search_brief):
    return {
        **{key: runtime[key] for key in REQUEST_IDS},
        "operation_id": entry["operation_id"],
        "context": {
            "user_response": runtime["user_response"],
            "weave_input": runtime["weave_input"],
            "human_context": runtime["human_context"],
        },
        "capabilities": [{
            "node_id": runtime["node_id"],
            "capability_id": entry["capability_id"],
            "operation_id": entry["operation_id"],
            "definition_ref": entry["definition_ref"],
            "depends_on": [],
            "input_mapping": {"search_brief": search_brief},
            "result": None,
            "status": "pending",
            "attempt_id": runtime["attempt_id"],
        }],
    }


def mock_response(case, entry, runtime):
    candidate = None
    if "mock_brief" in case:
        candidate = deepcopy(build_candidate(entry, runtime, case["mock_brief"]))
        candidate["capabilities"][0].update(case.get("mock_node_patch", {}))
        candidate["context"].update(case.get("mock_context_patch", {}))
        candidate.update(case.get("mock_request_patch", {}))
        if case.get("mock_duplicate_node"):
            candidate["capabilities"].append(deepcopy(candidate["capabilities"][0]))
    return {
        "stop_reason": case.get("mock_stop", "end_turn"),
        "content": [{
            "type": "text",
            "text": case.get("mock_json", json.dumps({"capability_request": candidate})),
        }],
    }


def validate_candidate(raw, schema, entry, runtime):
    validate(raw, schema)
    request = raw["capability_request"]
    if request is None:
        return None
    if not runtime["search_allowed"]:
        raise ValueError("Image search lacks a verified, authorized creator turn")
    if len(request["capabilities"]) != 1:
        raise ValueError("Expected exactly one capability node")
    [node] = request["capabilities"]
    brief = node["input_mapping"]["search_brief"]
    if not nonblank(brief):
        raise ValueError("search_brief must be nonblank")
    expected = build_candidate(entry, runtime, brief)
    for key in REQUEST_IDS:
        if request[key] != expected[key]:
            raise ValueError(f"Unexpected {key} in CapabilityRequest")
    for key, value in expected["context"].items():
        if request["context"][key] != value:
            raise ValueError(f"Unexpected context.{key} in CapabilityRequest")
    for key in ("node_id", "attempt_id", "depends_on"):
        if node[key] != expected["capabilities"][0][key]:
            raise ValueError(f"Unexpected {key} in capability node")
    return request


def check_expected(request, expectation):
    if "search" not in expectation:
        if request is not None:
            raise AssertionError("False positive: expected capability_request: null")
        return
    if request is None:
        raise AssertionError("Missed capability: expected an image search request")
    brief = request["capabilities"][0]["input_mapping"]["search_brief"]
    for pattern in expectation["search"].get("includes", []):
        if not re.search(pattern, brief, re.IGNORECASE):
            raise AssertionError(f"search_brief is missing content matching {pattern!r}")
    for pattern in expectation["search"].get("excludes", []):
        if re.search(pattern, brief, re.IGNORECASE):
            raise AssertionError(f"search_brief contains unwanted content matching {pattern!r}")


def check_value(actual, expected):
    return {"expected": expected, "actual": actual, "matches": actual == expected}


def run_case(case, args, system, entry):
    expectation = case["expect"]
    rejection = expectation.get("reject")
    kind = "rejection" if rejection else "search" if "search" in expectation else "no_request"
    row = {
        "id": case["id"], "kind": kind, "source": "claude" if args.live else "mock",
        "user_response": None, "input_mapping": None,
    }
    phase = "weave_message"
    try:
        inputs = fixture_inputs(case)
        row["weave_input"] = inputs[1]
        payload = prepare_case(case, inputs=inputs)
        runtime = payload["runtime_metadata"]
        row["user_response"] = runtime["user_response"]
        schema = response_schema(entry, runtime["weave_input"])
        phase = "provider"
        body = request_body(args.model, system, payload, schema, args.max_tokens)
        response = claude_structured_output(body) if args.live else mock_response(case, entry, runtime)
        phase = "structured_response"
        raw = parse_response(response)
        row["candidate"] = raw
        candidate = raw.get("capability_request") if isinstance(raw, dict) else None
        if isinstance(candidate, dict):
            row["identity_check"] = {
                key: check_value(candidate.get(key), payload["weave_message"][key]) for key in REQUEST_IDS
            }
            nodes = candidate.get("capabilities")
            node = nodes[0] if isinstance(nodes, list) and len(nodes) == 1 and isinstance(nodes[0], dict) else {}
            row["route_check"] = {
                "request.operation_id": check_value(candidate.get("operation_id"), entry["operation_id"]),
                **{f"node.{key}": check_value(node.get(key), entry[key])
                   for key in ("capability_id", "operation_id", "definition_ref")},
            }
        phase = "capability_request"
        request = validate_candidate(raw, schema, entry, runtime)
        row["capability_request"] = request
        if request is not None:
            row["input_mapping"] = request["capabilities"][0]["input_mapping"]
        phase = "expectation"
        if rejection:
            raise AssertionError(f"Expected rejection during {rejection['phase']}")
        check_expected(request, expectation)
    except AssertionError as error:
        return {**row, "status": "fail", "phase": phase, "detail": str(error)}
    except (ValueError, ValidationError, KeyError, TypeError, OSError) as error:
        detail = error.message if isinstance(error, ValidationError) else str(error)
        if rejection and phase == rejection["phase"] and rejection["contains"] in detail:
            return {**row, "status": "pass", "phase": phase, "rejected": detail}
        status = "error" if phase == "provider" else "fail"
        return {**row, "status": status, "phase": phase, "detail": detail}
    return {**row, "status": "pass"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=FIXTURES / "suite.yaml")
    parser.add_argument("--catalog", type=Path, default=FIXTURES / "weave_chat_capability_list.yaml")
    parser.add_argument("--prompt", type=Path, default=FIXTURES / "weave_capability_request_extraction_prompt.txt")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--case", action="append", help="Select a named case. May be repeated.")
    scope.add_argument("--all-cases", action="store_true", help="Run the full suite and display each result")
    parser.add_argument("--show-capability-request", action="store_true", help="Print the creator response, Weave input, mapping, and validated request")
    parser.add_argument("--report", type=Path, help="Write per-case results as JSON")
    parser.add_argument("--model", default=os.environ.get("ANTHROPIC_MODEL"))
    parser.add_argument("--max-tokens", type=int, default=1024)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Evaluate semantic cases through Claude")
    mode.add_argument("--show-request", action="store_true", help="Preview one Claude request without sending it")
    args = parser.parse_args()
    if args.all_cases and args.show_request:
        parser.error("--all-cases cannot be combined with --show-request")
    if args.max_tokens < 1:
        parser.error("--max-tokens must be positive")
    if args.live and not (args.model and nonblank(os.environ.get("ANTHROPIC_API_KEY"))):
        parser.error("--live requires ANTHROPIC_API_KEY and --model or ANTHROPIC_MODEL")

    try:
        catalog, entry = load_catalog(args.catalog)
        prompt = args.prompt.read_text(encoding="utf-8").strip()
        if not prompt:
            raise ValueError("The extraction prompt is empty")
        system = prompt + "\n\nTRUSTED WEAVE CHAT CAPABILITY LIST\n" + json.dumps(catalog, ensure_ascii=False)
        cases = read_yaml(args.suite)["cases"]
        ids = [case["id"] for case in cases]
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("Suite must contain unique case IDs")
        if args.case:
            unknown = set(args.case) - set(ids)
            if unknown:
                raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
            cases = [case for case in cases if case["id"] in args.case]
        if args.show_request:
            if len(cases) != 1 or not args.model:
                raise ValueError("--show-request requires one --case and --model or ANTHROPIC_MODEL")
            payload = prepare_case(cases[0])
            schema = response_schema(entry, payload["runtime_metadata"]["weave_input"])
            body = request_body(args.model, system, payload, schema, args.max_tokens)
            print(json.dumps(body, ensure_ascii=False, indent=2))
            return 0
        if args.live:
            cases = [case for case in cases if not case["expect"].get("reject")]
            if not cases:
                raise ValueError("Selected cases exercise offline rejections")
        show_results = args.show_capability_request or args.all_cases
        print(f"Selected {len(cases)}/{len(ids)} cases")
        rows = []
        for case in cases:
            row = run_case(case, args, system, entry)
            rows.append(row)
            prefix = f"[{len(rows)}/{len(cases)}] " if show_results else ""
            print(f"{prefix}{row['status'].upper():5} {row['id']} [{row['kind']}, {row['source']}]", flush=True)
            if "detail" in row:
                print(f"      {row['phase']}: {row['detail']}")
            if show_results:
                details = {key: row.get(key) for key in ("user_response", "weave_input", "input_mapping")}
                if "capability_request" in row:
                    details["capability_request"] = row["capability_request"]
                print(json.dumps(details, ensure_ascii=False, indent=2))
                if "rejected" in row:
                    print(f"      {row['phase']}: rejected as expected · {row['rejected']}")
        counts = Counter(row["status"] for row in rows)
        print(f"\n{len(rows)} cases · {counts['pass']} passed · {counts['fail']} failed · {counts['error']} errors")
        if args.report:
            report = {"mode": "live" if args.live else "offline", "model": args.model, "counts": counts, "cases": rows}
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        return int(bool(counts["fail"] or counts["error"]))
    except (KeyError, OSError, TypeError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
