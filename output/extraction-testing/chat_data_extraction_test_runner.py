"""Exercise the Chat DataManager boundary with canned or live Claude responses."""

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
from extraction import TEXT_SOURCES, clean_text, nonblank, object_schema, validate
from run import load_json


ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "chat-data-extraction"
REGENERATE = ("image_generation", "regenerate")
INPUT_FIELDS = (*TEXT_SOURCES, "conversation_id", "message_id", "options", "action")
INTERACTION_FIELDS = ("user_id", "session_id", "conversation_id", "message_id")


def load_catalog(path):
    catalog = yaml.safe_load(path.read_text(encoding="utf-8"))["chat_capability_list"]
    routes = {}
    for row in catalog["capabilities"]:
        route = (row["capability_id"], row["operation_id"])
        if route in routes or not all(nonblank(value) for value in route):
            raise ValueError(f"Invalid or duplicate catalog route: {route!r}")
        argument = row["request_text"]
        if not nonblank(argument["argument_key"]) or type(argument["required"]) is not bool:
            raise ValueError(f"Invalid request_text for {route!r}")
        if not all(nonblank(row[key]) for key in ("description", "definition_ref")):
            raise ValueError(f"Invalid catalog definition for {route!r}")
        if any(key != "referenced_image_generation" for key in row["required_context"]):
            raise ValueError(f"Unsupported required_context for {route!r}")
        routes[route] = row
    if not routes:
        raise ValueError("Catalog must contain at least one route")
    return catalog, routes


def load_chat_contract():
    return load_json(FIXTURES / "chat_extracted_data.schema.json")


def response_schema(contract, routes):
    schema = deepcopy(contract)
    schema.pop("$schema", None)
    fields = schema["properties"]
    # The provider supports minItems: 1. The handoff validator enforces the upper bound.
    del fields["extraction_results"]["maxItems"]
    branches = []
    for (capability_id, operation_id), row in routes.items():
        argument = row["request_text"]
        text = {"type": "string"}
        value_schema = text if argument["required"] else {"anyOf": [text, {"type": "null"}]}
        branches.append(object_schema({
            "capability_id": {"type": "string", "const": capability_id},
            "description": {"type": "string", "const": row["description"]},
            "extracted_value": object_schema({
                "operation_id": {"type": "string", "const": operation_id},
                "arguments": object_schema({argument["argument_key"]: value_schema}),
            }),
            "confidence": {"type": "number"},
        }))
    fields["capability_requests"] = {"type": "array", "items": {"anyOf": branches}}
    return schema


def prepare_case(case, capability_list):
    interaction = deepcopy(case.get("interaction_result", {
        "user_id": "user_chat_fixture",
        "session_id": "session_chat_fixture",
        "conversation_id": "conversation_chat_fixture",
        "message_id": case["id"],
        "timestamp": "2026-01-01T12:00:00Z",
        "user_input": case.get("user_input", {}),
    }))
    for key in INTERACTION_FIELDS:
        if not nonblank(interaction.get(key)):
            raise ValueError(f"Missing interaction_result.{key}")
    timestamp = interaction.get("timestamp")
    if isinstance(timestamp, str):
        datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    elif isinstance(timestamp, datetime):
        interaction["timestamp"] = timestamp.isoformat()
    else:
        raise ValueError("interaction_result.timestamp must be an ISO 8601 datetime")
    raw_input = interaction["user_input"]
    user_input = {key: raw_input.get(key) for key in INPUT_FIELDS}
    for key in ("conversation_id", "message_id"):
        if user_input[key] is not None and user_input[key] != interaction[key]:
            raise ValueError(f"user_input.{key} does not match the verified interaction")
    for key in TEXT_SOURCES:
        user_input[key] = clean_text(user_input[key], key)
    if case.get("message_verified", True) is not True:
        user_input["message"] = None

    # Fixtures represent labels and action text already resolved against rendered UI state.
    user_input["options"] = case.get("verified_options")
    action = clean_text(user_input["action"], "action")
    action_text = clean_text(case.get("verified_action_text"), "verified_action_text") if action else None
    user_input["action"] = action if action_text else None
    interaction["user_input"] = user_input
    base = {
        "stage_id": None,
        "session_id": interaction["session_id"],
        "user_id": interaction["user_id"],
        "definition": {"id": None, "version": None},
        "capability_list": capability_list,
        "extraction_results": [{
            "target_id": None,
            "description": None,
            "extracted_value": None,
            "target_satisfied": None,
        }],
        "missing_targets": None,
        "capability_requests": [],
    }
    reference = case.get("referenced_image_generation")
    if reference and (
        not reference.get("eligible", True)
        or reference.get("user_id", interaction["user_id"]) != interaction["user_id"]
        or reference.get("session_id", interaction["session_id"]) != interaction["session_id"]
    ):
        reference = None
    if reference and not all(nonblank(reference.get(key)) for key in ("prior_generation_id", "brief")):
        raise ValueError("A verified image reference requires prior_generation_id and brief")
    metadata = {
        "referenced_image_generation": {"brief": reference["brief"]} if reference else None,
        "verified_action_text": action_text,
    }
    return {"interaction_result": interaction, "runtime_metadata": metadata}, base, reference


def request_row(routes, route, value, confidence):
    entry = routes[tuple(route)]
    return {
        "capability_id": entry["capability_id"],
        "description": entry["description"],
        "extracted_value": {
            "operation_id": entry["operation_id"],
            "arguments": {entry["request_text"]["argument_key"]: value},
        },
        "confidence": confidence,
    }


def mock_response(case, base, routes):
    response = deepcopy(base)
    if "mock_text" in case:
        route = case.get("mock_route") or case["expect"]["route"]
        response["capability_requests"] = [
            request_row(routes, route, case["mock_text"], case.get("mock_confidence", 0.95)),
        ]
    response.update(case.get("mock_patch", {}))
    return {
        "stop_reason": case.get("mock_stop", "end_turn"),
        "content": [{"type": "text", "text": case.get("mock_json", json.dumps(response))}],
    }


def normalize_result(raw, base, reference, routes, schema, contract):
    validate(raw, schema)
    for key, expected in base.items():
        if key != "capability_requests" and raw[key] != expected:
            raise ValueError(f"Unexpected {key} in ExtractedData")
    result = deepcopy(raw)
    rows = result["capability_requests"]
    if len(rows) > 1:
        raise ValueError("Expected at most one capability request")
    for row in rows:
        if not 0 <= row["confidence"] <= 1:
            raise ValueError("Capability confidence must be between 0.0 and 1.0")
        value = row["extracted_value"]
        route = (row["capability_id"], value["operation_id"])
        entry = routes[route]
        needs_reference = route == REGENERATE or "referenced_image_generation" in entry["required_context"]
        if needs_reference and reference is None:
            raise ValueError("Missing verified referenced_image_generation")
        key = entry["request_text"]["argument_key"]
        argument = value["arguments"][key]
        if argument is not None and not nonblank(argument):
            raise ValueError(f"Blank capability argument {key}; use null for a plain rerun")
        if route == REGENERATE:
            value["prior_generation_id"] = reference["prior_generation_id"]
    validate(result, contract)
    return result


def check_expected(result, expected, reference):
    rows = result["capability_requests"]
    route = expected.get("route")
    if route is None:
        if rows:
            row = rows[0]
            actual = f"{row['capability_id']}/{row['extracted_value']['operation_id']}"
            raise AssertionError(f"False positive: expected an empty capability_requests array, received {actual}")
        return
    if not rows:
        raise AssertionError(f"Expected route {route!r}, received no capability request")
    row = rows[0]
    value = row["extracted_value"]
    actual_route = [row["capability_id"], value["operation_id"]]
    if actual_route != route:
        raise AssertionError(f"Expected route {route!r}, received {actual_route!r}")
    if tuple(route) == REGENERATE and value.get("prior_generation_id") != reference["prior_generation_id"]:
        raise AssertionError("The prior generation ID did not come from the verified reference")
    text = next(iter(value["arguments"].values()))
    if "exact" in expected and text != expected["exact"]:
        raise AssertionError(f"Expected exact argument {expected['exact']!r}, received {text!r}")
    for pattern in expected.get("includes", []):
        if not re.search(pattern, text or "", re.IGNORECASE):
            raise AssertionError(f"Argument is missing expected content matching {pattern!r}")
    for pattern in expected.get("excludes", []):
        if re.search(pattern, text or "", re.IGNORECASE):
            raise AssertionError(f"Argument contains unexpected content matching {pattern!r}")


def case_kind(case):
    expected = case["expect"]
    if expected.get("reject"):
        return "rejection"
    if expected.get("route") is not None:
        return "request"
    return "no-request"


def run_case(case, args, system, schema, contract, routes, *, capability_list):
    row = {"id": case["id"], "kind": case_kind(case), "source": "claude" if args.live else "mock"}
    expected = case["expect"]
    rejection = expected.get("reject")
    phase = "interaction"
    try:
        payload, base, reference = prepare_case(case, capability_list)
        phase = "provider"
        body = request_body(args.model, system, payload, schema, args.max_tokens)
        response = claude_structured_output(body) if args.live else mock_response(case, base, routes)
        phase = "structured_response"
        raw = parse_response(response)
        row["candidate"] = raw
        if isinstance(raw, dict):
            row["identity_check"] = {
                key: {"expected": base[key], "actual": raw.get(key), "matches": raw.get(key) == base[key]}
                for key in ("session_id", "user_id")
            }
        phase = "extracted_data"
        result = normalize_result(raw, base, reference, routes, schema, contract)
        row["extracted_data"] = result
        if rejection:
            raise AssertionError(f"Expected rejection during {rejection['phase']}")
        phase = "expectation"
        check_expected(result, expected, reference)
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
    parser.add_argument("--catalog", type=Path, default=FIXTURES / "chat_capability_list.yaml")
    parser.add_argument("--prompt", type=Path, default=FIXTURES / "chat_extraction_prompt.txt")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--case", action="append", help="Run a named case. Repeat to select multiple.")
    scope.add_argument("--all-cases", action="store_true", help="Run the full suite and display each result")
    parser.add_argument(
        "--kind", choices=("request", "no-request", "rejection"),
        help="Select expected requests, expected empty results, or offline boundary rejections",
    )
    parser.add_argument("--report", type=Path, help="Write per-case results as JSON")
    parser.add_argument("--show-extracted-data", action="store_true", help="Print the full validated ExtractedData envelope")
    parser.add_argument("--model", default=os.environ.get("ANTHROPIC_MODEL"))
    parser.add_argument("--max-tokens", type=int, default=1024)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Run semantic cases through Anthropic")
    mode.add_argument("--show-request", action="store_true", help="Print a selected case's Claude API request")
    args = parser.parse_args()
    if args.all_cases and (args.kind or args.show_request):
        parser.error("--all-cases cannot be combined with --kind or --show-request")
    if args.max_tokens < 1:
        parser.error("--max-tokens must be positive")
    if args.live and args.kind == "rejection":
        parser.error("--kind rejection exercises offline boundary rejections")
    if args.live and not (args.model and nonblank(os.environ.get("ANTHROPIC_API_KEY"))):
        parser.error("--live requires ANTHROPIC_API_KEY and --model or ANTHROPIC_MODEL")

    try:
        catalog, routes = load_catalog(args.catalog)
        contract = load_chat_contract()
        capability_list = {key: catalog["identity"][key] for key in ("id", "version")}
        validate(capability_list, contract["properties"]["capability_list"])
        schema = response_schema(contract, routes)
        prompt = args.prompt.read_text(encoding="utf-8").strip()
        if not prompt:
            raise ValueError("The extraction prompt is empty")
        system = prompt + "\n\nTRUSTED CHAT CAPABILITY LIST\n" + json.dumps(catalog, ensure_ascii=False)
        cases = yaml.safe_load(args.suite.read_text(encoding="utf-8"))["cases"]
        ids = [case["id"] for case in cases]
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("Suite must have nonempty, unique case IDs")
        if args.case:
            unknown = set(args.case) - set(ids)
            if unknown:
                raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
            cases = [case for case in cases if case["id"] in args.case]
        if args.kind:
            cases = [case for case in cases if case_kind(case) == args.kind]
            if not cases:
                raise ValueError(f"No selected cases have kind {args.kind}")
        if args.show_request:
            if len(cases) != 1 or not args.model:
                raise ValueError("--show-request requires one --case and --model or ANTHROPIC_MODEL")
            payload, _, _ = prepare_case(cases[0], capability_list)
            print(json.dumps(request_body(args.model, system, payload, schema, args.max_tokens), ensure_ascii=False, indent=2))
            return 0
        if args.live:
            cases = [case for case in cases if case_kind(case) != "rejection"]
            if not cases:
                raise ValueError("Selected cases exercise offline rejections")
        show_results = args.show_extracted_data or args.all_cases
        print(f"Selected {len(cases)}/{len(ids)} cases")
        rows = []
        by_kind = {}
        for case in cases:
            row = run_case(case, args, system, schema, contract, routes, capability_list=capability_list)
            rows.append(row)
            by_kind.setdefault(row["kind"], Counter())[row["status"]] += 1
            prefix = f"[{len(rows)}/{len(cases)}] " if show_results else ""
            print(f"{prefix}{row['status'].upper():5} {row['id']} [{row['kind']}, {row['source']}]", flush=True)
            if "detail" in row:
                print(f"      {row['phase']}: {row['detail']}")
            if show_results:
                if "extracted_data" in row:
                    print(json.dumps(row["extracted_data"], ensure_ascii=False, indent=2))
                if "rejected" in row:
                    print(f"      {row['phase']}: rejected as expected · {row['rejected']}")
        counts = Counter(row["status"] for row in rows)
        print(f"\n{len(rows)} cases · {counts['pass']} passed · {counts['fail']} failed · {counts['error']} errors")
        for kind, outcomes in by_kind.items():
            print(f"  {kind}: {outcomes['pass']}/{sum(outcomes.values())} passed")
        if args.report:
            report = {
                "mode": "live" if args.live else "offline",
                "model": args.model,
                "counts": counts,
                "by_kind": by_kind,
                "cases": rows,
            }
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        return int(bool(counts["fail"] or counts["error"]))
    except (KeyError, OSError, TypeError, ValueError, ValidationError, yaml.YAMLError) as error:
        parser.error(error.message if isinstance(error, ValidationError) else str(error))


if __name__ == "__main__":
    sys.exit(main())
