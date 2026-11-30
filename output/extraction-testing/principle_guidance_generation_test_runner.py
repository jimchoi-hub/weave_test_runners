"""Test PrincipleGuidance from Claude Structured Outputs."""

import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

from claude import claude_structured_output, parse_response, request_body
from extraction import nonblank, validate


ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "principle-guidance-generation"
REQUEST_IDS = ("user_id", "session_id", "message_id", "conversation_id")
EXCHANGE_ROLES = ["user", "weave", "user"]


def load_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_config(instruction_path, principles_path):
    instruction = load_yaml(instruction_path)["principle_guidance_instruction"]
    catalog = load_yaml(principles_path)["weave_interaction_principles"]
    guidance = {key: row["guidance"] for key, row in catalog.items() if key != "identity"}
    if not nonblank(catalog["identity"]["version"]) or not guidance:
        raise ValueError("The principle catalog needs a version and at least one principle")
    for key, lines in guidance.items():
        if not isinstance(lines, list) or not lines or any(not nonblank(line) for line in lines):
            raise ValueError(f"Invalid catalog guidance for {key}")
    schema = instruction["output_format"]
    Draft202012Validator.check_schema(schema)
    if schema != instruction["result_mapping"]["schema"]:
        raise ValueError("The output and PrincipleGuidance schemas must match")
    fields = schema["properties"]["interaction_guidance"]["properties"]
    minimum = fields["principle_priorities"]["minItems"]
    if len(guidance) < minimum:
        raise ValueError(f"The catalog must supply at least {minimum} distinct principles")
    # Local validation enforces the length and uniqueness constraints.
    wire_schema = deepcopy(schema)
    for key in REQUEST_IDS:
        wire_schema["properties"][key].pop("minLength", None)
    fields = wire_schema["properties"]["interaction_guidance"]["properties"]
    for key in ("principle_priorities", "guidance"):
        fields[key].pop("maxItems", None)
        fields[key].pop("uniqueItems", None)
    principle_id = {"type": "string", "enum": list(guidance)}
    fields["principle_priorities"]["items"] = principle_id
    fields["guidance"]["items"].pop("minLength", None)
    return instruction, catalog, guidance, wire_schema


def score_map(score, status="scored"):
    return {"principle_evaluation": {"support_heart": {"status": status, "score": score}}}


def exchange(conversation_id, record):
    return {
        "conversation_id": conversation_id,
        "messages": [
            {"message_id": f"{conversation_id}_{i}", "role": role, "content": {"message": text}}
            for i, (role, text) in enumerate(zip(EXCHANGE_ROLES, record["messages"]), 1)
        ],
        "weave_evaluation": score_map(record["weave_score"]),
        "conversation_evaluation": score_map(record["conversation_score"], record.get("score_status", "scored")),
    }


def fixture_inputs(case, history):
    relevant_ids = case.get("relevant_history", case.get("history", []))
    request = {
        "user_id": "creator_fixture",
        "session_id": "session_fixture",
        "conversation_id": "current_fixture",
        "message_id": case["id"],
        "current_conversation": [],
        "relevant_conversations": [
            {**message, "conversation_id": key, "session_id": None, "timestamp": None}
            for key in relevant_ids
            for message in exchange(key, history[key])["messages"]
        ],
    }
    for message_id, text in [(case["id"], case.get("message")), ("future", case.get("future_message"))]:
        if text is not None:
            request["current_conversation"].append({
                "conversation_id": request["conversation_id"], "session_id": request["session_id"],
                "message_id": message_id, "role": "user", "content": {"message": text}, "timestamp": None,
            })
    request = deepcopy(case.get("principle_guidance_request", request))

    query = None
    if "history" in case or "query_status" in case:
        rows = [exchange(key, history[key]) for key in case.get("history", [])]
        status = case.get("query_status", "success")
        query = {
            "query_id": f"query_{case['id']}", "session_id": request["session_id"], "user_id": request["user_id"],
            "status": status, "query_result": rows, "total_count": len(rows),
            "match_status": ("found" if rows else "not_found") if status in ("success", "partial") else "failed",
            "error": dict.fromkeys(("code", "message", "retryable", "details")),
        }
        query.update(case.get("query_patch", {}))
    return request, deepcopy(case.get("principle_evaluation_query_result", query))


def serialize_message(message):
    timestamp = message.get("timestamp")
    return {**message, "timestamp": timestamp.isoformat()} if isinstance(timestamp, datetime) else message


def prepare_inputs(request, query, verified_history):
    if any(not nonblank(request.get(key)) for key in REQUEST_IDS):
        raise ValueError("The guidance request requires nonblank correlation IDs")
    current = request["current_conversation"]
    matches = [
        index for index, message in enumerate(current)
        if all(message.get(key) == request[key] for key in ("session_id", "conversation_id", "message_id"))
    ]
    if len(matches) != 1:
        raise ValueError("The target message must resolve exactly once in current_conversation")
    request = {
        **request,
        "current_conversation": [serialize_message(message) for message in current[:matches[0] + 1]],
        "relevant_conversations": [serialize_message(message) for message in request["relevant_conversations"]],
    }
    if query is None:
        return request, None
    if any(query.get(key) != request[key] for key in ("user_id", "session_id")):
        raise ValueError("Query user_id and session_id must match the guidance request")
    status = query["status"]
    if status not in ("success", "partial", "failed", "error"):
        raise ValueError("Invalid query execution status")

    relevant = {message.get("conversation_id") for message in request["relevant_conversations"]}
    eligible = relevant.intersection(verified_history)
    rows = []
    if status in ("success", "partial"):
        rows = [
            row for row in query["query_result"] if row["conversation_id"] in eligible
            and [message["role"] for message in row["messages"]] == EXCHANGE_ROLES
            and len({message["message_id"] for message in row["messages"]}) == len(EXCHANGE_ROLES)
        ]
    filtered = {**query, "query_result": rows, "total_count": len(rows)}
    if "match_status" in filtered and status in ("success", "partial"):
        filtered["match_status"] = "found" if rows else "not_found"
    return request, filtered


def support_heart_benchmark(query):
    scores = []
    for row in query["query_result"] if query else []:
        evaluation = row["conversation_evaluation"]["principle_evaluation"] or {}
        outcome = evaluation.get("support_heart")
        if not isinstance(outcome, dict):
            continue
        score = outcome.get("score")
        if outcome.get("status") == "scored" and type(score) in (int, float) and 0 <= score <= 1:
            scores.append(score)
    return max(scores, default=None)


def guidance_payload(request, query):
    return {
        "principle_guidance_request": request,
        "principle_evaluation_query_result": query,
        "runtime_metadata": {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
    }


def mock_candidate(case, request, metadata):
    if "mock_response" in case:
        return case["mock_response"]
    selection = case.get("mock_selection")
    if selection is None:
        return None
    priorities = selection["principle_priorities"]
    return {
        **{key: request[key] for key in REQUEST_IDS},
        "interaction_guidance": {
            "principle_priorities": priorities,
            "guidance": list(selection["guidances"]),
        },
        **metadata,
        **case.get("mock_patch", {}),
    }


def normalized_words(text):
    return " ".join(re.findall(r"\w+", text.casefold()))


def validate_guidance(candidate, request, metadata, catalog_guidance):
    expected = {**{key: request[key] for key in REQUEST_IDS}, **metadata}
    mismatches = [key for key, value in expected.items() if candidate[key] != value]
    if mismatches:
        raise ValueError(f"PrincipleGuidance differs from the supplied values for {', '.join(mismatches)}")
    interaction = candidate["interaction_guidance"]
    priorities = interaction["principle_priorities"]
    for key in priorities:
        if key not in catalog_guidance:
            raise ValueError(f"Unknown principle ID: {key}")
    statements = interaction["guidance"]
    if len(statements) != len(priorities):
        raise ValueError("Guidance must represent each priority in priority order with exactly one statement each")
    normalized_statements = [normalized_words(statement) for statement in statements]
    if not all(normalized_statements):
        raise ValueError("Guidance statements must be nonblank and contain words")
    if len(set(normalized_statements)) != len(statements):
        raise ValueError("Guidance has non-unique elements")
    catalog_lines = {normalized_words(line) for lines in catalog_guidance.values() for line in lines}
    for key, statement in zip(priorities, normalized_statements, strict=True):
        if statement in catalog_lines:
            raise ValueError(f"Guidance for {key} copies a catalog statement")


def check_expectation(expectation, candidate, request, query, benchmark):
    if "benchmark" in expectation and benchmark != expectation["benchmark"]:
        raise AssertionError(f"Expected benchmark {expectation['benchmark']!r}, received {benchmark!r}")
    if "history" in expectation:
        actual = [row["conversation_id"] for row in query["query_result"]] if query else []
        if actual != expectation["history"]:
            raise AssertionError(f"Unexpected historical rows: {actual}")
    if "current_messages" in expectation:
        actual = [message["message_id"] for message in request["current_conversation"]]
        if actual != expectation["current_messages"]:
            raise AssertionError(f"Unexpected messages in the current conversation: {actual}")
    interaction = candidate["interaction_guidance"]
    priorities = interaction["principle_priorities"]
    if "priority_count" in expectation and len(priorities) != expectation["priority_count"]:
        raise AssertionError(f"Expected {expectation['priority_count']} priorities, received {len(priorities)}")
    if "first_priority" in expectation and priorities[:1] != [expectation["first_priority"]]:
        raise AssertionError(f"Expected {expectation['first_priority']} first, received {priorities}")
    for key in expectation.get("principles", []):
        if key not in priorities:
            raise AssertionError(f"Expected priority {key}, received {priorities}")
    if "any_guidance" in expectation and not set(expectation["any_guidance"]).intersection(interaction["guidance"]):
        raise AssertionError("Expected a guidance statement suited to the creator's turn")
    statements_by_principle = dict(zip(priorities, interaction["guidance"], strict=True))
    for key, phrases in expectation.get("guidance_contains_any", {}).items():
        if key not in statements_by_principle:
            raise AssertionError(f"Expected guidance for {key}, received {priorities}")
        statement = f" {normalized_words(statements_by_principle[key])} "
        if not any(f" {normalized_words(phrase)} " in statement for phrase in phrases):
            raise AssertionError(f"Guidance for {key} must mention a current-turn detail from {phrases!r}")


def run_case(case, history, args, instruction, catalog, guidance, wire_schema):
    expectation = case["expect"]
    rejection = expectation.get("reject")
    row = {"id": case["id"], "source": "claude" if args.live else "mock"}
    phase = "input"
    try:
        request, query = fixture_inputs(case, history)
        request, query = prepare_inputs(request, query, case.get("verified_history", []))
        row["target_message"] = request["current_conversation"][-1]
        benchmark = support_heart_benchmark(query)
        row["benchmark"] = benchmark
        row["history"] = [item["conversation_id"] for item in query["query_result"]] if query else []
        payload = guidance_payload(request, query)
        system = compile_prompt(instruction, catalog)
        phase = "provider"
        if args.live:
            response = claude_structured_output(request_body(args.model, system, payload, wire_schema, args.max_tokens))
        else:
            response = {
                "stop_reason": case.get("mock_stop", "end_turn"),
                "content": [{"type": "text", "text": json.dumps(mock_candidate(case, request, payload["runtime_metadata"]))}],
            }
        phase = "structured_response"
        candidate = parse_response(response)
        row["candidate"] = candidate
        phase = "principle_guidance"
        if isinstance(candidate, dict):
            row["identity_check"] = {
                key: {"expected": request[key], "actual": candidate.get(key), "matches": candidate.get(key) == request[key]}
                for key in REQUEST_IDS
            }
        row["schema_check"] = "failed"
        validate(candidate, instruction["output_format"])
        row["schema_check"] = "passed"
        validate_guidance(candidate, request, payload["runtime_metadata"], guidance)
        row["principle_guidance"] = candidate
        phase = "expectation"
        if rejection:
            raise AssertionError(f"Expected rejection during {rejection['phase']}")
        check_expectation(expectation, candidate, request, query, benchmark)
    except AssertionError as error:
        return {**row, "status": "fail", "phase": phase, "detail": str(error)}
    except (KeyError, TypeError, ValueError, OSError, ValidationError) as error:
        detail = error.message if isinstance(error, ValidationError) else str(error)
        if rejection and phase == rejection["phase"] and rejection["contains"] in detail:
            return {**row, "status": "pass", "phase": phase, "rejected": detail}
        status = "error" if phase == "provider" else "fail"
        return {**row, "status": status, "phase": phase, "detail": detail}
    return {**row, "status": "pass"}


def compile_prompt(instruction, catalog):
    rules = "\n".join(f"- {rule}" for rule in instruction["execution"]["instructions"])
    return f"{instruction['purpose']}\n\n{rules}\n\nTRUSTED WEAVE INTERACTION PRINCIPLES\n" + json.dumps(
        catalog, ensure_ascii=False,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instruction", type=Path, default=ROOT.parent / "principle_guidance_instruction.yaml")
    parser.add_argument("--principles", type=Path, default=FIXTURES / "weave_interaction_principles.yaml")
    parser.add_argument("--suite", type=Path, default=FIXTURES / "suite.yaml")
    parser.add_argument("--case", action="append", help="Select a named case. May be repeated.")
    parser.add_argument("--report", type=Path, help="Write benchmark, candidate, and validation results as JSON")
    parser.add_argument("--show-guidance", action="store_true", help="Print accepted PrincipleGuidance JSON")
    parser.add_argument("--model", default=os.environ.get("ANTHROPIC_MODEL"))
    parser.add_argument("--max-tokens", type=int, default=1024)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Evaluate guidance selection through Claude")
    mode.add_argument("--show-request", action="store_true", help="Preview one Claude request locally")
    args = parser.parse_args()
    if args.max_tokens < 1:
        parser.error("--max-tokens must be positive")
    if args.live and not (args.model and nonblank(os.environ.get("ANTHROPIC_API_KEY"))):
        parser.error("--live requires ANTHROPIC_API_KEY and --model or ANTHROPIC_MODEL")

    try:
        instruction, catalog, guidance, wire_schema = load_config(args.instruction, args.principles)
        suite = load_yaml(args.suite)
        cases = suite["cases"]
        history = suite.get("history", {})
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
            case = cases[0]
            request, query = fixture_inputs(case, history)
            request, query = prepare_inputs(request, query, case.get("verified_history", []))
            payload = guidance_payload(request, query)
            body = request_body(args.model, compile_prompt(instruction, catalog), payload, wire_schema, args.max_tokens)
            print(json.dumps(body, ensure_ascii=False, indent=2))
            return 0
        if args.live:
            cases = [case for case in cases if not case["expect"].get("reject")]
            if not cases:
                raise ValueError("Selected cases exercise offline rejections")
        rows = []
        for case in cases:
            row = run_case(case, history, args, instruction, catalog, guidance, wire_schema)
            rows.append(row)
            print(f"{row['status'].upper():5} {row['id']} [{row['source']}]", flush=True)
            if args.show_guidance and row["status"] == "pass" and "principle_guidance" in row:
                print(json.dumps({
                    "target_message": row["target_message"],
                    "principle_guidance": row["principle_guidance"],
                    "schema_check": row["schema_check"],
                    "identity_check": row["identity_check"],
                }, ensure_ascii=False, indent=2))
            if "detail" in row:
                print(f"      {row['phase']}: {row['detail']}")
        counts = Counter(row["status"] for row in rows)
        print(f"\n{len(rows)} cases · {counts['pass']} passed · {counts['fail']} failed · {counts['error']} errors")
        if args.report:
            report = {"mode": "live" if args.live else "offline", "model": args.model, "counts": counts, "cases": rows}
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        return int(bool(counts["fail"] or counts["error"]))
    except (KeyError, TypeError, ValueError, OSError, SchemaError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
