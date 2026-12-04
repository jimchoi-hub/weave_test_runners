"""Exercise WeavePresence generation with mock or live Structured Outputs."""

import argparse
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from itertools import permutations
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError, ValidationError
import yaml

from claude import claude_structured_output, parse_json, parse_response, request_body
from extraction import nonblank
from principle_guidance_generation_test_runner import load_yaml, normalized_words


ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "weave-presence-generation"
INSTRUCTION = ROOT.parent / "weave_presence_instruction.yaml"
PRINCIPLES = ROOT / "principle-guidance-generation" / "weave_interaction_principles.yaml"
FIXTURE_TIMESTAMP = "2026-12-03T18:00:00Z"
FABLE_MODEL = "claude-fable-5-2"
DEFAULT_MODEL = FABLE_MODEL


@dataclass(frozen=True)
class Config:
    principles: tuple
    actions: dict
    system: str
    input_validator: Draft202012Validator
    output_validator: Draft202012Validator
    wire_schema: dict
    guidance_max_words: int | None


def load_config(instruction_path=INSTRUCTION, catalog_path=FIXTURES / "weave_presence.yaml", principles_path=PRINCIPLES):
    instruction = load_yaml(instruction_path)["weave_presence_instruction"]
    catalog = load_yaml(catalog_path)["weave_presence"]
    principles = tuple(key for key in load_yaml(principles_path)["weave_interaction_principles"] if key != "identity")
    actions = {}
    for rules in catalog["commitments"].values():
        for rule in rules:
            keys = set(rule) & {"presence", "action", "actions"}
            if len(keys) != 1:
                raise ValueError("Each commitment rule must supply exactly one action list")
            when = rule["when"]
            if when != "always" and (not isinstance(when, dict) or any(not isinstance(values, list) or not values for values in when.values())):
                raise ValueError("Each rule requires 'always' or a map of signals to allowed values")
            entries = rule[keys.pop()]
            if not isinstance(entries, list) or not entries:
                raise ValueError("Commitment action lists must be nonempty")
            for action in entries:
                action_id = action["id"]
                aligned = action["aligned_principles"]
                if not nonblank(action_id) or action_id in actions or not nonblank(action["instruction"]):
                    raise ValueError(f"Invalid or duplicate action ID: {action_id!r}")
                if not isinstance(aligned, list) or not set(aligned) <= set(principles) or len(set(aligned)) != len(aligned):
                    raise ValueError(f"Invalid aligned principles for {action_id}")
                actions[action_id] = (when, aligned)
    if not actions or set(principles) - {principle for _, aligned in actions.values() for principle in aligned}:
        raise ValueError("The presence catalog must cover every interaction principle")

    output_schema = instruction["output_format"]
    Draft202012Validator.check_schema(output_schema)
    if output_schema != instruction["result_mapping"]["schema"]:
        raise ValueError("The output and result-mapping schemas must match")
    wire_schema = deepcopy(output_schema)
    for key in ("request_id", "user_id", "session_id"):
        wire_schema["properties"][key].pop("minLength", None)
    wire_properties = wire_schema["properties"]["presence"]["properties"]
    for key in ("maxItems", "uniqueItems"):
        wire_properties["presence_id"].pop(key, None)
    wire_properties["presence_id"]["items"] = {"type": "string", "enum": list(actions)}
    wire_properties["guidance"].pop("minLength", None)

    input_schema = load_yaml(ROOT.parent / "principle_guidance_instruction.yaml")["principle_guidance_instruction"]["output_format"]
    nullable_text = {"type": ["string", "null"]}
    message_fields = {
        "conversation_id": nullable_text,
        "message_id": nullable_text,
        "session_id": nullable_text,
        "timestamp": {**nullable_text, "format": "date-time"},
        "role": {"enum": ["user", "weave", None]},
        "content": {"type": ["object", "null"]},
    }
    input_schema["properties"]["current_conversation"] = {
        "type": "array", "minItems": 1,
        "items": {"type": "object", "required": list(message_fields), "properties": message_fields},
    }
    input_schema["required"].append("current_conversation")
    input_schema["properties"]["interaction_guidance"]["properties"]["principle_priorities"]["items"]["enum"] = list(principles)
    Draft202012Validator.check_schema(input_schema)

    execution = instruction["execution"]
    guidance_max_words = execution.get("guidance_max_words")
    if guidance_max_words is not None and (type(guidance_max_words) is not int or guidance_max_words < 1):
        raise ValueError("guidance_max_words must be a positive integer")
    rules = "\n".join(f"- {rule}" for rule in execution["instructions"])
    if guidance_max_words is not None:
        rules += f"\n- guidance_max_words is {guidance_max_words}, counted by whitespace."
    system = f"{instruction['purpose']}\n\n{rules}\n\nTRUSTED WEAVE PRESENCE CATALOG\n" + json.dumps(catalog, ensure_ascii=False)
    return Config(principles, actions, system, Draft202012Validator(input_schema, format_checker=FormatChecker()),
                  Draft202012Validator(output_schema), wire_schema, guidance_max_words)


def suite_cases(config, suite, group="all"):
    if group in ("all", "matrix"):
        matrix = suite["matrix"]
        guidance = matrix["guidance_by_principle"]
        if set(guidance) != set(config.principles):
            raise ValueError("The matrix fixture must provide guidance for every principle")
        limits = config.input_validator.schema["properties"]["interaction_guidance"]["properties"]["principle_priorities"]
        for size in range(limits["minItems"], limits["maxItems"] + 1):
            for priorities in permutations(config.principles, size):
                yield {
                    **matrix,
                    "id": "matrix-" + "-".join(principle.removeprefix("support_") for principle in priorities),
                    "principle_priorities": list(priorities),
                    "guidance": [guidance[principle] for principle in priorities],
                    "group": "matrix",
                }
    if group in ("all", "scenarios"):
        for case in suite["scenarios"]:
            yield {**case, "group": "scenarios"}


def fixture_inputs(case):
    case_id = case["id"]
    session_id = f"session-{case_id}"
    conversation_id = f"conversation-{case_id}"
    target = {"role": "user", "message": case["message"]}
    before = case.get("before", [])
    messages = [*before, target]
    if "future_message" in case:
        messages.append({"role": "user", "message": case["future_message"]})
    guidance = {
        "user_id": f"creator-{case_id}",
        "session_id": session_id,
        "message_id": f"message-{len(before)}",
        "conversation_id": conversation_id,
        "timestamp": FIXTURE_TIMESTAMP,
        "current_conversation": [
            {"message_id": f"message-{index}", "conversation_id": conversation_id,
             "session_id": session_id, "timestamp": None, "role": message["role"],
             "content": {"message": message["message"]}}
            for index, message in enumerate(messages)
        ],
        "interaction_guidance": {
            "principle_priorities": list(case["principle_priorities"]),
            "guidance": list(case["guidance"]),
        },
    }
    return guidance, {"request_id": f"presence-{case_id}", "search_available": case.get("search_available", False)}


def prepare_payload(config, guidance, metadata):
    config.input_validator.validate(guidance)
    if not nonblank(metadata.get("request_id")) or type(metadata.get("search_available")) is not bool:
        raise ValueError("Runtime metadata requires a request_id and boolean search_available")
    interaction = guidance["interaction_guidance"]
    if len(interaction["principle_priorities"]) != len(interaction["guidance"]) or not all(map(nonblank, interaction["guidance"])):
        raise ValueError("Supply one nonblank guidance statement per priority in order")
    current = guidance["current_conversation"]
    targets = [index for index, message in enumerate(current) if message["message_id"] == guidance["message_id"]]
    if len(targets) != 1 or current[targets[0]]["role"] != "user":
        raise ValueError("Resolve exactly one creator target message in current_conversation")
    through_target = current[:targets[0] + 1]
    for message in through_target:
        if any(message[key] not in (None, guidance[key]) for key in ("session_id", "conversation_id")):
            raise ValueError("Conversation evidence must match the PrincipleGuidance session and conversation")
    return {
        "principle_guidance": {
            **{key: guidance[key] for key in ("user_id", "session_id", "message_id")},
            **interaction,
            "current_conversation": through_target,
        },
        "runtime_metadata": metadata,
    }


def eligible_actions(config, case, payload):
    priorities = set(payload["principle_guidance"]["principle_priorities"])
    signals = {**case.get("signals", {}), "search_available": payload["runtime_metadata"]["search_available"]}
    return {
        action_id: aligned for action_id, (when, aligned) in config.actions.items()
        if (not aligned or priorities.intersection(aligned))
        and (when == "always" or all(signal in signals and signals[signal] in values for signal, values in when.items()))
    }


def mock_result(config, case, payload, eligible):
    priorities = payload["principle_guidance"]["principle_priorities"]
    shared = [action_id for action_id, aligned in eligible.items() if not aligned]
    aligned_ids = [action_id for action_id, aligned in eligible.items() if aligned]
    capacity = config.output_validator.schema["properties"]["presence"]["properties"]["presence_id"]["maxItems"] - len(shared)
    selected = []
    for principle in priorities:
        if len(selected) < capacity and not any(principle in eligible[action_id] for action_id in selected):
            choice = next((action_id for action_id in aligned_ids if principle in eligible[action_id]), None)
            if choice is not None:
                selected.append(choice)
    aligned_ids.sort(key=lambda action_id: min(priorities.index(principle) for principle in eligible[action_id] if principle in priorities))
    selected.extend([action_id for action_id in aligned_ids if action_id not in selected][:capacity - len(selected)])
    mock_guidance = case.get("mock_guidance")
    if mock_guidance is None:
        if config.guidance_max_words is None:
            mock_guidance = " ".join(payload["principle_guidance"]["guidance"])
        else:
            mock_guidance = "Keep the reply calm and easy to follow."
    return {
        "request_id": payload["runtime_metadata"]["request_id"],
        **{key: payload["principle_guidance"][key] for key in ("user_id", "session_id")},
        "presence": {"presence_id": case.get("mock_presence_ids", [*selected, *shared]),
                     "guidance": mock_guidance},
    }


def validate_result(config, case, payload, candidate, eligible):
    config.output_validator.validate(candidate)
    for key, expected in (("request_id", payload["runtime_metadata"]["request_id"]),
                          ("user_id", payload["principle_guidance"]["user_id"]),
                          ("session_id", payload["principle_guidance"]["session_id"])):
        if candidate[key] != expected:
            raise ValueError(f"WeavePresence {key} differs from its input")
    result = candidate["presence"]
    selected = result["presence_id"]
    invalid = set(selected) - set(eligible)
    if invalid:
        raise ValueError(f"Action IDs are unknown, unaligned, or ineligible: {', '.join(sorted(invalid))}")
    shared = [action_id for action_id, aligned in eligible.items() if not aligned]
    if shared and selected[-len(shared):] != shared:
        raise ValueError(f"Append eligible shared action IDs in catalog order: {', '.join(shared)}")
    priorities = payload["principle_guidance"]["principle_priorities"]
    aligned_priorities = [principle for principle in priorities if any(principle in aligned for aligned in eligible.values())]
    capacity = config.output_validator.schema["properties"]["presence"]["properties"]["presence_id"]["maxItems"] - len(shared)
    if capacity > 0 and aligned_priorities and aligned_priorities[0] not in eligible[selected[0]]:
        raise ValueError(f"The first action must support the highest eligible priority: {aligned_priorities[0]}")
    covered = {principle for action_id in selected for principle in eligible[action_id]}
    uncovered = set(aligned_priorities[:capacity]) - covered
    if uncovered:
        raise ValueError(f"Eligible ranked principles were skipped: {', '.join(sorted(uncovered))}")

    text = result["guidance"]
    if not nonblank(text) or re.search(r"\n\s*\n|(?m:^[ \t]*(?:[-*+] |\d+[.)] |```))", text):
        raise ValueError("WeavePresence guidance must be one nonblank prose paragraph")
    words = f" {normalized_words(text)} "
    if config.guidance_max_words is not None:
        if len(text.split()) > config.guidance_max_words:
            raise ValueError(f"WeavePresence guidance exceeds {config.guidance_max_words} words")
        for statement in payload["principle_guidance"]["guidance"]:
            upstream_words = normalized_words(statement)
            if upstream_words and f" {upstream_words} " in words:
                raise ValueError("WeavePresence guidance repeats a complete PrincipleGuidance instruction")
    expectation = case.get("expect", {})
    missing = set(expectation.get("required_ids", [])) - set(selected)
    if missing:
        raise ValueError(f"Missing expected action IDs: {', '.join(sorted(missing))}")
    for requirement in expectation.get("guidance_mentions", []):
        alternatives = [requirement] if isinstance(requirement, str) else requirement
        if not any(f" {normalized_words(phrase)} " in words for phrase in alternatives):
            raise ValueError(f"Guidance must reference one of: {', '.join(alternatives)}")
    for phrase in expectation.get("guidance_excludes", []):
        if f" {normalized_words(phrase)} " in words:
            raise ValueError(f"Guidance contains excluded evidence: {phrase}")


def build_request(config, payload, model, max_tokens):
    if not model.startswith("claude-"):
        return {
            "model": model,
            "instructions": config.system,
            "input": json.dumps(payload, ensure_ascii=False),
            "max_output_tokens": 2048 if max_tokens is None else max_tokens,
            "reasoning": {"effort": "low"},
            "store": False,
            "text": {"format": {"type": "json_schema", "name": "weave_presence",
                                "strict": True, "schema": config.wire_schema}},
        }
    short_output_models = {"claude-haiku-5-5", FABLE_MODEL}
    if max_tokens is None:
        max_tokens = 2048 if model in short_output_models else 600
    body = request_body(model, config.system, payload, config.wire_schema, max_tokens)
    if model in short_output_models:
        body["output_config"]["effort"] = "low"
    return body


def openai_structured_output(body):
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ValueError("Set OPENAI_API_KEY before using --live")
    request = Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=90) as response:
            return parse_json(response.read())
    except HTTPError as error:
        raise ValueError(f"OpenAI HTTP {error.code} ({error.reason})") from error


def parse_openai_response(response):
    if response.get("status") != "completed":
        reason = (response.get("incomplete_details") or {}).get("reason") or response.get("status")
        raise ValueError(f"OpenAI did not complete extraction ({reason})")
    blocks = [block for item in response["output"] if item["type"] == "message" for block in item["content"]]
    if any(block["type"] == "refusal" for block in blocks):
        raise ValueError("OpenAI refused the request")
    texts = [block["text"] for block in blocks if block["type"] == "output_text"]
    if not texts:
        raise ValueError("Expected OpenAI structured-output text")
    return parse_json("".join(texts))


def run_case(config, case, *, live=False, model=DEFAULT_MODEL, max_tokens=None):
    source = ("claude" if model.startswith("claude-") else "openai") if live else "mock"
    row = {"id": case["id"], "group": case["group"], "source": source, "principle_priorities": case["principle_priorities"]}
    phase = "input"
    try:
        payload = prepare_payload(config, *fixture_inputs(case))
        eligible = eligible_actions(config, case, payload)
        if live:
            phase = "provider"
            body = build_request(config, payload, model, max_tokens)
            response = claude_structured_output(body) if source == "claude" else openai_structured_output(body)
            phase = "structured_output"
            candidate = parse_response(response) if source == "claude" else parse_openai_response(response)
        else:
            candidate = mock_result(config, case, payload, eligible)
        phase = "structured_output"
        row["weave_presence"] = candidate
        validate_result(config, case, payload, candidate, eligible)
    except (KeyError, TypeError, ValueError, OSError, ValidationError) as error:
        detail = error.message if isinstance(error, ValidationError) else str(error)
        return {**row, "status": "error" if phase == "provider" else "fail", "phase": phase, "detail": detail}
    return {**row, "status": "pass"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instruction", type=Path, default=INSTRUCTION)
    parser.add_argument("--catalog", type=Path, default=FIXTURES / "weave_presence.yaml")
    parser.add_argument("--principles", type=Path, default=PRINCIPLES)
    parser.add_argument("--suite", type=Path, default=FIXTURES / "suite.yaml")
    parser.add_argument("--group", choices=("all", "matrix", "scenarios"), default="all")
    parser.add_argument("--case", action="append", help="Run a named case. May be repeated.")
    parser.add_argument("--report", type=Path, help="Write per-case results to JSON")
    parser.add_argument("--model", default=os.environ.get("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL,
                        help=f"Model ID (defaults to ANTHROPIC_MODEL or {DEFAULT_MODEL})")
    parser.add_argument("--max-tokens", type=int, help="Override the model's default output token limit")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Use the model provider's Structured Outputs API")
    mode.add_argument("--show-request", action="store_true", help="Print the request for a single case without calling the API")
    args = parser.parse_args()
    if args.max_tokens is not None and args.max_tokens < 1:
        parser.error("--max-tokens must be positive")
    if not nonblank(args.model):
        parser.error("--model must be nonblank")
    api_key = "ANTHROPIC_API_KEY" if args.model.startswith("claude-") else "OPENAI_API_KEY"
    if args.live and not nonblank(os.environ.get(api_key)):
        parser.error(f"--live requires {api_key}")

    try:
        config = load_config(args.instruction, args.catalog, args.principles)
        cases = list(suite_cases(config, load_yaml(args.suite), args.group))
        ids = {case["id"] for case in cases}
        if not ids or len(ids) != len(cases):
            raise ValueError("The selected suite group must contain unique cases")
        if args.case:
            unknown = set(args.case) - ids
            if unknown:
                raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
            cases = [case for case in cases if case["id"] in args.case]
        if args.show_request:
            if len(cases) != 1:
                raise ValueError("--show-request requires a single case")
            payload = prepare_payload(config, *fixture_inputs(cases[0]))
            body = build_request(config, payload, args.model, args.max_tokens)
            print(json.dumps(body, ensure_ascii=False, indent=2))
            return 0

        rows = []
        for case in cases:
            row = run_case(config, case, live=args.live, model=args.model, max_tokens=args.max_tokens)
            rows.append(row)
            if args.live or case["group"] == "scenarios" or row["status"] != "pass":
                print(f"{row['status'].upper():5} {row['id']} [{row['source']}]", flush=True)
                if "detail" in row:
                    print(f"      {row['phase']}: {row['detail']}")
        counts = Counter(row["status"] for row in rows)
        size_counts = Counter(len(row["principle_priorities"]) for row in rows if row["group"] == "matrix")
        if size_counts:
            print("Matrix cases by priority-list length:", ", ".join(f"{size}={count}" for size, count in sorted(size_counts.items())))
        print(f"{len(rows)} {'live' if args.live else 'mock'} cases · {counts['pass']} passed · {counts['fail']} failed · {counts['error']} errors")
        if args.report:
            report = {"mode": "live" if args.live else "offline", "model": args.model, "counts": counts,
                      "matrix_cases_by_length": size_counts, "cases": rows}
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        return int(bool(counts["fail"] or counts["error"]))
    except (KeyError, TypeError, ValueError, OSError, SchemaError, ValidationError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
