"""Test Weave reply and three-turn conversation principle evaluations."""

import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
import re
import sys

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError, ValidationError

from claude import claude_structured_output, parse_response, request_body
from extraction import json_value_schema, nonblank


ROOT = Path(__file__).resolve().parent
SUITE = ROOT / "principle-evaluation" / "suite.yaml"
INSTRUCTION = ROOT.parent / "weave_principle_evaluation_instruction.yaml"
PRINCIPLES = ROOT / "principle-guidance-generation" / "weave_interaction_principles.yaml"
MODES = ("weave_evaluation", "conversation_evaluation")
IDS = ("request_id", "user_id", "session_id")
MARKS = {
    "strong": (0.85, 0.65, 1.0),
    "mixed": (0.50, 0.25, 0.75),
    "weak": (0.20, 0.0, 0.40),
}
FALLBACK_STATUSES = ("not_applicable", "insufficient_evidence")
STABLE_SCORE_TOLERANCE = 0.10
RESULT_FORMATS = FormatChecker()
DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)")


class EvaluationDeferred(ValueError):
    """The exchange has no creator response to the reply yet."""


def load_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_config(instruction_path, principles_path):
    instruction = load_yaml(instruction_path)["weave_principle_evaluation_instruction"]
    catalog = load_yaml(principles_path)["weave_interaction_principles"]
    principle_ids = [key for key in catalog if key != "identity"]
    for mode in MODES:
        schema = evaluation_result_schema(mode, instruction)
        Draft202012Validator.check_schema(schema)
        scores = schema["properties"]["principle_evaluation"]
        if set(principle_ids) != set(scores["required"]) or set(principle_ids) != set(scores["properties"]):
            raise ValueError(f"The principle catalog and {mode} score schema must have the same principle IDs")
    if not nonblank(catalog["identity"]["version"]):
        raise ValueError("The principle catalog must specify a version")
    return instruction, catalog, principle_ids


def provider_schema(mode, instruction, targets):
    schema = deepcopy(evaluation_result_schema(mode, instruction))
    del schema["$schema"]
    fields = schema["properties"]
    for key in IDS:
        fields[key].pop("minLength", None)
    for score in fields["principle_evaluation"]["properties"].values():
        score.pop("minimum", None)
        score.pop("maximum", None)

    target_field = instruction["evaluation_modes"][mode]["target_result_field"]
    message = fields[target_field] if mode == "weave_evaluation" else fields[target_field]["items"]
    message_fields = message["properties"]
    message_fields["message_id"].pop("minLength", None)
    message_fields["conversation_id"] = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    # Use closed object shapes for Claude and compare the returned content locally.
    shapes = [{"type": "null"}]
    for target in targets:
        shape = json_value_schema(target["content"], field="evaluated message content")
        if shape not in shapes:
            shapes.append(shape)
    message_fields["content"] = {"anyOf": shapes} if len(shapes) > 1 else shapes[0]
    return schema


def fixture_request(case, mode):
    # The fixture label can reveal what the follow-up is expected to show.
    conversation = sha256(case["id"].encode("utf-8")).hexdigest()[:16]
    fields = ("creator", "weave", "follow_up")
    roles = ("user", "weave", "user")
    messages = [
        {
            "conversation_id": conversation,
            "message_id": f"{conversation}-{index + 1}",
            "role": role,
            "content": {"message": case[field]} if case[field] is not None else None,
            "timestamp": f"2026-01-01T12:0{index}:00Z",
        }
        for index, (field, role) in enumerate(zip(fields, roles))
        if field in case
    ]
    target = [message for message in messages if message["role"] == "weave"] if mode == "weave_evaluation" else messages
    return {
        "request_id": f"{conversation}-{mode}",
        "user_id": f"creator-{conversation}",
        "session_id": f"session-{conversation}",
        "messages": messages,
        "evaluation_target": {"type": mode, "target_message_ids": [message["message_id"] for message in target]},
    }


@RESULT_FORMATS.checks("date-time", raises=ValueError)
def valid_timestamp(value):
    return isinstance(value, str) and DATE_TIME.fullmatch(value) is not None and (
        datetime.fromisoformat(value.upper().replace("Z", "+00:00")).utcoffset() is not None
    )


def prepare_request(request, instruction):
    mode = request["evaluation_target"]["type"]
    if mode not in MODES or any(not nonblank(request.get(key)) for key in IDS):
        raise ValueError("Expected a supported mode and nonblank request correlation IDs")
    messages = request["messages"]
    ids = [message["message_id"] for message in messages]
    if any(not nonblank(value) for value in ids) or len(set(ids)) != len(ids):
        raise ValueError("Message IDs must be nonblank and unique")
    target_ids = request["evaluation_target"]["target_message_ids"]
    if not target_ids or any(value not in ids for value in target_ids):
        raise ValueError("Every target message ID must resolve in the request")
    positions = [ids.index(value) for value in target_ids]
    if positions != list(range(positions[0], positions[0] + len(positions))):
        raise ValueError("Target messages must be consecutive and in turn order")
    targets = [messages[index] for index in positions]
    roles = [message["role"] for message in targets]
    if len({message["conversation_id"] for message in targets}) != 1:
        raise ValueError("All targets must belong to the same conversation")
    if mode == "conversation_evaluation" and roles == ["user", "weave"] and positions[-1] == len(messages) - 1:
        raise EvaluationDeferred("Waiting for the next creator response")
    if roles != instruction["evaluation_modes"][mode]["target_roles"]:
        raise ValueError(f"Unexpected target role sequence for {mode}")
    for message in targets:
        if not valid_timestamp(message["timestamp"]):
            raise ValueError("Each evaluated message requires a timestamp with a timezone")
        if message["content"] is not None and not isinstance(message["content"], dict):
            raise ValueError("Evaluated message content must be an object or null")
    context = targets
    if mode == "weave_evaluation" and positions[0]:
        prior = messages[positions[0] - 1]
        if prior["role"] == "user" and prior["conversation_id"] == targets[0]["conversation_id"]:
            context = [prior, *targets]
    return {**request, "messages": context}, targets


def compile_prompt(instruction, catalog, mode):
    instructions = instruction["execution"]["instructions"]
    mode_spec = instruction["evaluation_modes"][mode]
    return "\n\n".join([
        instruction["purpose"],
        f"Evaluation mode: {mode}\n{mode_spec['instruction']}",
        "\n".join(f"- {rule}" for rule in instructions),
        "Trusted scoring rubric\n" + json.dumps(instruction["scoring"], ensure_ascii=False),
        "Trusted principle catalog\n" + json.dumps(catalog, ensure_ascii=False),
    ])


def mock_response(case, mode, principle_ids, fallback_score, metadata):
    marks = {**case.get("mock_score_bands", {}), case["focus"]: case["expect"][mode]}
    scores = {}
    statuses = {}
    for key in principle_ids:
        mark = marks.get(key, "not_applicable")
        scores[key] = MARKS[mark][0] if mark in MARKS else fallback_score
        statuses[key] = "scored" if mark in MARKS else mark
    response = {"stop_reason": "end_turn", "content": [
        {"type": "text", "text": json.dumps({**metadata, "principle_evaluation": scores})},
    ]}
    return response, statuses


def evaluation_metadata(request, targets, instruction):
    mode = request["evaluation_target"]["type"]
    field = instruction["evaluation_modes"][mode]["target_result_field"]
    return {
        **{key: request[key] for key in IDS},
        field: targets[0] if mode == "weave_evaluation" else targets,
    }


def evaluation_request_body(args, request, targets, instruction, catalog, timestamp):
    mode = request["evaluation_target"]["type"]
    payload = {"principle_evaluation_request": request, "runtime_metadata": {"timestamp": timestamp}}
    return request_body(args.model, compile_prompt(instruction, catalog, mode), payload,
                        provider_schema(mode, instruction, targets), args.max_tokens)


def evaluation_result_schema(mode, instruction):
    schema = instruction["output_format"][mode]
    properties = schema["properties"]
    ordered_keys = dict.fromkeys((*schema["required"], *properties))
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        **schema,
        "properties": {key: properties[key] for key in ordered_keys},
    }


def validate_result_contract(result, mode, instruction):
    schema = evaluation_result_schema(mode, instruction)
    Draft202012Validator(schema, format_checker=RESULT_FORMATS).validate(result)
    for key, score in result["principle_evaluation"].items():
        if not 0 <= score <= 1:
            raise ValidationError("Score must be a finite number between 0 and 1", path=["principle_evaluation", key])


def ranked_scores(scores, catalog, statuses):
    ranked = sorted(scores, key=lambda key: (-scores[key], statuses.get(key, "scored") != "scored", key))
    return [
        {"principle_id": key, "name": catalog[key]["name"], "score": scores[key],
         **({"status": statuses[key]} if key in statuses else {})}
        for key in ranked
    ]


def check_expected(case, mode, scores, statuses, fallback_score):
    mark = case["expect"][mode]
    actual = scores[case["focus"]]
    status = statuses.get(case["focus"])
    if mark in FALLBACK_STATUSES:
        if actual != fallback_score or status not in (None, mark):
            raise AssertionError(f"Expected {case['focus']} to have fallback score {fallback_score} ({mark}), received {actual}")
        return
    _, low, high = MARKS[mark]
    if status not in (None, "scored") or not low <= actual <= high:
        raise AssertionError(f"Expected {case['focus']} in [{low}, {high}], received {actual}")


def run_case(case, mode, instruction, catalog, principles, args, jevai):
    source = "jevai" if jevai else "claude" if args.live else "mock"
    mode_spec = instruction["evaluation_modes"][mode]
    contract = {
        "name": mode_spec["result_contract"], "status": "not_checked",
        "schema_status": "not_checked", "request_match": "not_checked",
    }
    row = {"id": case["id"], "creator_type": case["creator_type"], "mode": mode, "source": source,
           "focus": case["focus"], "expected": case["expect"][mode], "contract_validation": contract}
    try:
        request, targets = prepare_request(fixture_request(case, mode), instruction)
        row["input_messages"] = request["messages"]
        row["target_message_ids"] = request["evaluation_target"]["target_message_ids"]
        fallback_score = instruction["scoring"]["fallback_score"]
        score_statuses = {}
        metadata = evaluation_metadata(request, targets, instruction)
        if jevai:
            result = jevai(
                deepcopy(request), deepcopy(catalog),
                deepcopy({**instruction, "selected_instruction_id": mode_spec["instruction_id"]}),
            )
        else:
            metadata["timestamp"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if args.live:
                body = evaluation_request_body(args, request, targets, instruction, catalog, metadata["timestamp"])
                response = claude_structured_output(body)
            else:
                response, score_statuses = mock_response(case, mode, principles, fallback_score, metadata)
            result = parse_response(response)
        contract["status"] = "failed"
        contract["schema_status"] = "failed"
        validate_result_contract(result, mode, instruction)
        contract["schema_status"] = "passed"
        contract["request_match"] = "failed"
        mismatches = [key for key, expected in metadata.items() if result[key] != expected]
        if mismatches:
            raise ValueError(f"Evaluation differs from the verified request in {', '.join(mismatches)}")
        contract["request_match"] = "passed"
        contract["status"] = "passed"
        ordered_keys = dict.fromkeys((*instruction["output_format"][mode]["required"], *result))
        row[mode] = {key: result[key] for key in ordered_keys}
        row["score_statuses"] = score_statuses
        scores = result["principle_evaluation"]
        row[mode]["principle_evaluation"] = {key: scores[key] for key in sorted(principles, key=scores.get, reverse=True)}
        row["ranked_scores"] = ranked_scores(scores, catalog, score_statuses)
        check_expected(case, mode, scores, score_statuses, fallback_score)
    except AssertionError as error:
        return {**row, "status": "fail", "detail": str(error)}
    except EvaluationDeferred as error:
        return {**row, "status": "deferred", "detail": str(error)}
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, ValidationError) as error:
        if isinstance(error, ValidationError):
            path = ".".join(str(part) for part in error.absolute_path)
            detail = f"{path or 'result'}: {error.message}"
        else:
            detail = str(error)
        if contract["status"] == "failed":
            contract["detail"] = detail
        return {**row, "status": "error", "detail": detail}
    return {**row, "status": "pass"}


def compare_modes(case, rows):
    completed = {row["mode"]: row for row in rows if row["mode"] in row}
    if any(mode not in completed for mode in MODES):
        return None
    weave, conversation = (completed[mode][mode]["principle_evaluation"] for mode in MODES)
    comparison = {"id": case["id"], "same_score_map": weave == conversation}
    change = case.get("expected_change")
    if change:
        focus = case["focus"]
        before, after = weave[focus], conversation[focus]
        scored = all(row.get("score_statuses", {}).get(focus, "scored") == "scored" for row in completed.values())
        delta = round(after - before, 12)
        if change == "stable":
            expected = abs(delta) <= STABLE_SCORE_TOLERANCE
            comparison["score_tolerance"] = STABLE_SCORE_TOLERANCE
        else:
            directional_delta = -delta if change == "lower" else delta
            minimum_delta = case.get("min_score_delta", 0)
            expected = directional_delta > 0 and directional_delta >= minimum_delta
            if minimum_delta:
                comparison["min_score_delta"] = minimum_delta
        comparison.update({
            "principle_id": case["focus"], "weave_score": before, "conversation_score": after,
            "score_delta": delta, "expected_change": change, "status": "pass" if scored and expected else "fail",
        })
    return comparison


def print_details(row):
    targets = set(row.get("target_message_ids", []))
    for message in row.get("input_messages", []):
        marker = "evaluated" if message["message_id"] in targets else "context only"
        content = message["content"]
        text = content.get("message", content) if isinstance(content, dict) else content
        print(f"  {message['role']} [{marker}] {text if text is not None else '(no content)'}")
    for score in row.get("ranked_scores", []):
        labels = [score["principle_id"]]
        if "status" in score:
            labels.append(score["status"])
            if score["status"] in FALLBACK_STATUSES:
                labels.append("neutral fallback")
        print(f"  {score['score']:.2f}  {score['name']} ({', '.join(labels)})")


def load_jevai(spec):
    module, separator, name = spec.partition(":")
    if not (module and separator and name):
        raise ValueError("--jevai expects module:callable")
    adapter = getattr(import_module(module), name)
    if not callable(adapter):
        raise ValueError("The JevAI adapter must be callable")
    return adapter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instruction", type=Path, default=INSTRUCTION)
    parser.add_argument("--principles", type=Path, default=PRINCIPLES)
    parser.add_argument("--suite", type=Path, default=SUITE)
    parser.add_argument("--mode", choices=("both", *MODES), default="both")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--case", action="append", help="Select a named creator context. May be repeated.")
    scope.add_argument("--all-cases", action="store_true", help="Run the full suite and print detailed evaluations")
    parser.add_argument("--report", type=Path, help="Write scores and result contracts to JSON")
    parser.add_argument("--show-evaluation", action="store_true", help="Print validated evaluation objects")
    parser.add_argument("--show-details", action="store_true", help="Print the input turns and all six ranked scores")
    parser.add_argument("--model", default=os.environ.get("ANTHROPIC_MODEL"))
    parser.add_argument("--max-tokens", type=int, default=1024)
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument("--live", action="store_true", help="Call Claude directly")
    backend.add_argument("--jevai", help="Call a local JevAI adapter in module:callable form")
    backend.add_argument("--show-request", action="store_true", help="Print one Claude request")
    backend.add_argument("--show-contract", choices=MODES, help="Print the expected result JSON Schema")
    args = parser.parse_args()
    if args.max_tokens < 1:
        parser.error("--max-tokens must be positive")
    if args.live and not (args.model and nonblank(os.environ.get("ANTHROPIC_API_KEY"))):
        parser.error("--live requires ANTHROPIC_API_KEY and --model or ANTHROPIC_MODEL")
    try:
        instruction, catalog, principles = load_config(args.instruction, args.principles)
        if args.show_contract:
            print(json.dumps(evaluation_result_schema(args.show_contract, instruction), ensure_ascii=False, indent=2))
            return 0
        cases = load_yaml(args.suite)["cases"]
        ids = [case["id"] for case in cases]
        creator_types = [case["creator_type"] for case in cases]
        if not ids or len(ids) != len(set(ids)) or not all(nonblank(value) for value in creator_types):
            raise ValueError("The suite needs unique case IDs and nonblank creator types")
        for case in cases:
            if case["focus"] not in principles or any(
                case["expect"][mode] not in (*MARKS, *FALLBACK_STATUSES) for mode in MODES
            ):
                raise ValueError(f"Unknown principle or expectation in {case['id']}")
            if any(key not in principles or mark not in (*MARKS, *FALLBACK_STATUSES)
                   for key, mark in case.get("mock_score_bands", {}).items()):
                raise ValueError(f"Unknown mock score band in {case['id']}")
            if case.get("expected_change") not in (None, "lower", "higher", "stable"):
                raise ValueError(f"Unknown expected score change in {case['id']}")
            if "min_score_delta" in case:
                delta = case["min_score_delta"]
                if case.get("expected_change") not in ("lower", "higher") or type(delta) not in (int, float) or not 0 < delta <= 1:
                    raise ValueError(f"min_score_delta requires a directional check and a number in (0, 1] in {case['id']}")
        if args.case:
            unknown = set(args.case) - set(ids)
            if unknown:
                raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
            cases = [case for case in cases if case["id"] in args.case]
        modes = MODES if args.mode == "both" else (args.mode,)
        if args.show_request:
            if len(cases) != 1 or len(modes) != 1 or not args.model:
                raise ValueError("--show-request needs one --case, one --mode, and --model or ANTHROPIC_MODEL")
            mode = modes[0]
            request, targets = prepare_request(fixture_request(cases[0], mode), instruction)
            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            body = evaluation_request_body(args, request, targets, instruction, catalog, timestamp)
            print(json.dumps(body, ensure_ascii=False, indent=2))
            return 0
        jevai = load_jevai(args.jevai) if args.jevai else None
        show_details = args.show_details or args.all_cases
        planned = len(cases) * len(modes)
        print(f"Backend · {'JevAI' if jevai else 'Claude' if args.live else 'offline fixture scores'}")
        print(f"Selected {len(cases)}/{len(ids)} creator contexts · {planned} evaluations planned")
        rows = []
        comparisons = []
        for case in cases:
            case_rows = []
            for mode in modes:
                row = run_case(case, mode, instruction, catalog, principles, args, jevai)
                rows.append(row)
                case_rows.append(row)
                prefix = f"[{len(rows)}/{planned}] " if show_details else ""
                print(f"{prefix}{row['status'].upper():8} {row['id']} [{mode}, {row['source']}]", flush=True)
                contract = row["contract_validation"]
                print(f"         {contract['name']} contract: {contract['status']} "
                      f"(schema: {contract['schema_status']}, request match: {contract['request_match']})")
                if "detail" in row:
                    print(f"         {row['detail']}")
                if show_details:
                    print(f"  Creator type: {row['creator_type']}")
                    print_details(row)
                if args.show_evaluation and mode in row:
                    print(json.dumps(row[mode], ensure_ascii=False, indent=2))
            comparison = compare_modes(case, case_rows)
            if comparison is not None:
                comparisons.append(comparison)
                if "status" in comparison:
                    print(f"{comparison['status'].upper():8} {case['id']} {comparison['principle_id']} "
                          f"{comparison['weave_score']} → {comparison['conversation_score']} "
                          f"(expected {comparison['expected_change']}, delta {comparison['score_delta']:+g})")
        counts = Counter(row["status"] for row in rows)
        contract_counts = Counter(row["contract_validation"]["status"] for row in rows)
        print(f"\n{len(cases)} creator contexts · {len(rows)} evaluations · {counts['pass']} passed · "
              f"{counts['fail']} failed · {counts['error']} errors · {counts['deferred']} deferred")
        print(f"Contract checks [{rows[0]['source']}] · {contract_counts['passed']} passed · "
              f"{contract_counts['failed']} failed · {contract_counts['not_checked']} not checked")
        comparison_checks = Counter(item["status"] for item in comparisons if "status" in item)
        comparison_failures = comparison_checks["fail"]
        if comparisons:
            same = sum(item["same_score_map"] for item in comparisons)
            print(f"{same}/{len(comparisons)} paired score maps identical · "
                  f"{comparison_checks['pass']} follow-up checks passed · {comparison_failures} failed")
        if args.report:
            report = {"principle_version": catalog["identity"]["version"],
                      "instruction_version": instruction["identity"]["version"], "counts": counts,
                      "contract_counts": contract_counts, "comparison_checks": comparison_checks,
                      "comparisons": comparisons, "cases": rows}
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        return int(bool(counts["fail"] or counts["error"] or counts["deferred"] or comparison_failures))
    except (KeyError, TypeError, ValueError, OSError, ImportError, AttributeError, SchemaError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
