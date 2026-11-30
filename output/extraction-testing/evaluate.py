import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys

import yaml
from jsonschema.exceptions import SchemaError, ValidationError

from claude import request_body
from extraction import StageInputError, definition_identity, validate
from run import (
    PROMPTS, ROOT, finish_result, interaction_identity_check, load_json, load_stage_prompt,
    prepare, receive_candidate, run_case,
)


SUITE = ROOT / "cases" / "creator-profile-suite.yaml"
IMPROVEMENTS = {
    "unsupported_fulfillment": "Tighten what counts as sufficient evidence in the stage's target or instructions.",
    "missed_valid_answer": "Add a concise stage example showing why this answer qualifies.",
    "changed_value": "Check evidence normalization and preserve direct values exactly in the prompt.",
    "changed_meaning": "Strengthen the instruction to preserve the flagged facts and avoid unsupported details.",
    "input": "Check the fixture's action or rendered options and fix the input resolver if the fixture is correct.",
    "provider": "Check the Claude model, credentials, connection, or stop reason before grading the prompt.",
    "response_schema": "Check the Claude response and the generated schema for the stage's target keys and value types.",
    "extracted_data": "Check the adapter's result projection, target satisfaction, and missing target calculation.",
}


def stage_case(suite, entry):
    stage_id = entry["stage"]
    stage = suite["stages"][stage_id]
    case_id = entry["id"]
    conversation_id = f"conversation-{case_id}"
    message_id = f"message-{case_id}"
    user_input = {
        "conversation_id": conversation_id, "message_id": message_id,
        "message": None, "text_input": None, "options": None,
        "action": "continue", "custom_input": None,
        **entry["user_input"],
    }
    target_id = stage.get("target_id", stage_id)
    targets = []
    if "description" in stage:
        extraction = {"mode": stage.get("mode", "semantic")}
        if "selection" in stage:
            extraction["selection"] = stage["selection"]
        targets.append({
            "target_id": target_id, "description": stage["description"],
            "required": stage.get("required", False), "skippable": stage.get("skippable", False),
            "schema": {"enum": None, "value_schema": stage.get("value_schema", {"type": "string"})},
            "extraction": extraction,
        })
    case = {
        "interaction_result": {
            "user_id": f"user-{case_id}", "session_id": f"session-{case_id}",
            "conversation_id": conversation_id, "message_id": message_id, "user_input": user_input,
            "timestamp": "2026-01-01T12:00:00Z",
        },
        "target_data": {"stage_id": stage_id, "definition": suite["definition"], "targets": targets},
        "stage_actions": {
            "collect_actions": stage.get("collect_actions", ["continue"]),
            "skip_targets_by_action": {"skip": [target_id]} if stage.get("skippable") else {},
        },
        "stage_instructions": stage.get("instructions", []),
        "rendered_options": stage.get("rendered_options", {}),
    }
    if "mock_value" in entry:
        case["mock_response"] = {"values": {target_id: entry["mock_value"]}}
    return case, target_id


def issue(code, detail, entry):
    guidance = IMPROVEMENTS[code]
    if code in {"unsupported_fulfillment", "missed_valid_answer", "changed_meaning"}:
        guidance = entry.get("improvement", guidance)
    return {"category": code, "detail": detail, "improvement": guidance}


def value_issues(value, expected, entry):
    if "exact" in expected:
        exact = expected["exact"]
        if value == exact:
            return []
        if exact is None:
            return [issue("unsupported_fulfillment", "Expected null for insufficient evidence.", entry)]
        if value is None:
            return [issue("missed_valid_answer", "Expected a valid value and received null.", entry)]
        return [issue("changed_value", "The candidate differs from the expected exact value.", entry)]
    if value is None:
        return [issue("missed_valid_answer", "Expected a grounded answer and received null.", entry)]
    if not isinstance(value, str):
        return [issue("changed_meaning", "Expected text for semantic checks.", entry)]
    missing = [name for name, pattern in expected["facts"].items() if not re.search(pattern, value)]
    forbidden = [name for name, pattern in expected.get("forbidden", {}).items() if re.search(pattern, value)]
    details = [f"Missing fact: {name}" for name in missing] + [f"Unsupported claim: {name}" for name in forbidden]
    return [issue("changed_meaning", detail, entry) for detail in details]


def evaluate_case(suite, entry, args, attempt, *, finalize=None, report_all_missing=False,
                  include_descriptions=True, version_as_text=False):
    expected = entry["expected"]
    row = {
        "case_id": entry["id"], "stage_id": entry["stage"], "attempt": attempt,
        "user_input": entry["user_input"], "expected": expected, "source": "local",
        "checks": {}, "issues": [],
    }
    if "scenario" in entry:
        row["scenario"] = entry["scenario"]

    def fail(check, code, detail, status="fail"):
        row["checks"][check] = "fail"
        row["issues"].append(issue(code, detail, entry))
        return {**row, "status": status}

    try:
        case, target_id = stage_case(suite, entry)
        interaction = case["interaction_result"]
        row["interaction_result"] = interaction
        row["target_data"] = case["target_data"]
        prompt, payload, schema, finish, no_call = prepare("stage", case, args.prompt)
    except StageInputError as error:
        row["input_rejection"] = error.code
        if error.code == expected.get("rejection"):
            row["checks"]["input"] = "pass"
            return {**row, "status": "pass"}
        return fail("input", "input", str(error))
    except (KeyError, OSError, SchemaError, TypeError, ValueError, yaml.YAMLError) as error:
        return fail("input", "input", str(error), "error")

    if "rejection" in expected:
        return fail("input", "input", f"Expected {expected['rejection']} before extraction.")
    row["checks"]["input"] = "pass"
    body = request_body(args.model, prompt, payload, schema, args.max_tokens)
    if args.live and no_call is None:
        row["source"] = "claude"
    try:
        raw, row["source"] = receive_candidate(case, body, no_call, args.live)
    except (KeyError, OSError, TypeError, ValueError) as error:
        category = "provider" if row["source"] == "claude" else "input"
        return fail("response", category, str(error), "error")

    row["candidate"] = raw
    try:
        validate(raw, schema)
    except ValidationError as error:
        return fail("response_schema", "response_schema", error.message)
    row["checks"]["response_schema"] = "pass"
    value = raw["values"].get(target_id)
    row["issues"] = value_issues(value, expected, entry)
    row["checks"]["value"] = "fail" if row["issues"] else "pass"

    try:
        result = (finalize or finish_result)(raw, finish)
    except (ValidationError, ValueError) as error:
        if isinstance(error, ValidationError):
            row["checks"]["extracted_data_schema"] = "fail"
        if row["issues"]:
            row["checks"]["extracted_data"] = "blocked_by_candidate"
            return {**row, "status": "fail"}
        return fail("extracted_data", "extracted_data", str(error))
    row["extracted_data"] = result
    row["checks"]["extracted_data_schema"] = "pass"
    row["identity_check"] = interaction_identity_check(result, interaction)
    mismatches = [key for key, matches in row["identity_check"].items() if not matches]
    row["checks"]["identity"] = "fail" if mismatches else "pass"
    if mismatches:
        return fail("extracted_data", "extracted_data",
                    f"ExtractedData identity differs from InteractionResult: {', '.join(mismatches)}")
    if row["issues"]:
        row["checks"]["extracted_data"] = "schema_pass_value_failed"
        return {**row, "status": "fail"}

    expected_rows = [{
        "target_id": target_id,
        "extracted_value": value, "target_satisfied": expected.get("exact", True) is not None,
    }]
    if include_descriptions:
        expected_rows[0]["description"] = case["target_data"]["targets"][0]["description"]
    expected_fields = {
        "stage_id": entry["stage"],
        "definition": definition_identity(suite["definition"], version_as_text=version_as_text),
        "extraction_results": expected_rows, "missing_targets": expected.get("missing_targets", []),
    }
    if report_all_missing:
        expected_fields["missing_targets"] = [
            row["target_id"] for row in expected_rows if row["target_satisfied"] is False
        ]
    if finalize is None:
        expected_fields.update(capability_list={"version": None}, capability_requests=[])
    mismatches = [key for key, expected_value in expected_fields.items() if result[key] != expected_value]
    if mismatches:
        return fail("extracted_data", "extracted_data", f"Fields differ from expectations: {', '.join(mismatches)}")
    row["checks"]["extracted_data"] = "pass"
    return {**row, "status": "pass"}


def build_report(args, rows, suite_hash, prompt_hash, *, prompt_identity=None):
    counts = Counter(row["status"] for row in rows)
    unique_cases = {(row["stage_id"], row["case_id"]) for row in rows}
    suggestions = {}
    for row in rows:
        for item in row["issues"]:
            key = (item["category"], item["improvement"])
            suggestions.setdefault(key, set()).add(row["case_id"])
    return {
        "mode": "live" if args.live else "offline",
        "model": args.model if args.live else None,
        "max_tokens": args.max_tokens if args.live else None,
        "suite_sha256": suite_hash,
        "prompt_identity": prompt_identity,
        "prompt_sha256": prompt_hash,
        "summary": {
            "cases": len(unique_cases), "attempts": len(rows),
            "passed": counts["pass"], "failed": counts["fail"], "errors": counts["error"],
            "sources": dict(Counter(row["source"] for row in rows)),
            "cases_by_stage": dict(Counter(stage_id for stage_id, _ in sorted(unique_cases))),
        },
        "improvements": [
            {"category": category, "suggestion": guidance, "cases": sorted(cases)}
            for (category, guidance), cases in suggestions.items()
        ],
        "results": rows,
    }


def case_details(row):
    details = {
        "interaction_result": row.get("interaction_result"),
        "extracted_data": row.get("extracted_data"),
        "checks": {"extracted_data_schema": "not_run", **row["checks"]},
        "identity_check": row.get("identity_check"),
    }
    if "scenario" in row:
        details["scenario"] = row["scenario"]
    if "input_rejection" in row:
        details["input_rejection"] = row["input_rejection"]
    return details


def main(*, finalize=None, report_all_missing=False, default_cases=None, include_descriptions=True, version_as_text=False,
         description="Evaluate the creator profile interview extraction prompt."):
    parser = argparse.ArgumentParser(description=description)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--suite", type=Path, help="Override the creator profile definitions and cases with a full YAML suite")
    source.add_argument("--input", type=Path, help="Run one JSON fixture with InteractionResult and TargetData")
    parser.add_argument("--prompt", type=Path, help="Override the stage prompt with a text file or YAML operation")
    parser.add_argument("--case", action="append", help="Run just the named case ID. Repeat to select additional cases.")
    parser.add_argument("--stage", help="Run the suite cases for one stage")
    parser.add_argument("--report", type=Path, help="Save a detailed JSON report")
    display = parser.add_mutually_exclusive_group()
    display.add_argument("--show-details", action="store_true", help="Print InteractionResult, ExtractedData, and validation checks")
    display.add_argument("--show-extracted-data", action="store_true", help="Print only emitted ExtractedData as JSON")
    parser.add_argument("--live", action="store_true", help="Send model-evaluated fixtures to Claude")
    parser.add_argument("--model", default=os.environ.get("ANTHROPIC_MODEL"))
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--max-tokens", type=int, default=1024)
    args = parser.parse_args()
    if args.repeat < 1 or args.max_tokens < 1:
        parser.error("--repeat and --max-tokens must be positive")
    if args.live and (not args.model or not os.environ.get("ANTHROPIC_API_KEY", "").strip()):
        parser.error("--live requires ANTHROPIC_API_KEY and --model or ANTHROPIC_MODEL")
    if args.input:
        if args.case or args.stage or args.repeat != 1:
            parser.error("--case, --stage, and --repeat apply to suites")
        try:
            case = load_json(args.input)
            result = run_case("stage", case, args, finalize=finalize or finish_result)
            if args.show_details:
                interaction = case["interaction_result"]
                result = case_details({
                    "interaction_result": interaction,
                    "extracted_data": result,
                    "checks": {"response_schema": "pass", "extracted_data_schema": "pass", "identity": "pass"},
                    "identity_check": interaction_identity_check(result, interaction),
                })
            output = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
            if args.report:
                args.report.write_text(output + "\n", encoding="utf-8")
        except (KeyError, OSError, TypeError, ValueError, SchemaError, ValidationError, yaml.YAMLError) as error:
            detail = error.message if isinstance(error, (SchemaError, ValidationError)) else str(error)
            print(f"Extraction failed: {detail}", file=sys.stderr)
            return 1
        print(output)
        return 0

    args.prompt = args.prompt or PROMPTS["stage"]
    try:
        suite_bytes = (args.suite or SUITE).read_bytes()
        suite = yaml.safe_load(suite_bytes)
        if args.suite is None and default_cases is not None:
            suite["cases"] = yaml.safe_load(default_cases.read_bytes())["cases"]
            suite_bytes = yaml.safe_dump(suite).encode("utf-8")
        prompt_text, prompt_identity = load_stage_prompt(args.prompt)
        prompt_hash = sha256(prompt_text.encode("utf-8")).hexdigest()
        cases = suite["cases"]
        ids = [entry["id"] for entry in cases]
        if not ids or len(ids) != len(set(ids)):
            parser.error("Suite must contain unique case IDs")
    except (KeyError, OSError, TypeError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))
    if args.case:
        unknown = set(args.case).difference(ids)
        if unknown:
            parser.error(f"Unknown case IDs: {', '.join(sorted(unknown))}")
        cases = [entry for entry in cases if entry["id"] in args.case]
    if args.stage:
        if args.stage not in suite["stages"]:
            parser.error(f"Unknown stage: {args.stage}")
        cases = [entry for entry in cases if entry["stage"] == args.stage]
    if not cases:
        parser.error("No cases match the selected stage and case IDs")

    rows = []
    for attempt in range(1, args.repeat + 1):
        for entry in cases:
            row = evaluate_case(suite, entry, args, attempt, finalize=finalize, report_all_missing=report_all_missing,
                                include_descriptions=include_descriptions, version_as_text=version_as_text)
            rows.append(row)
            if not args.show_extracted_data:
                scenario = f" · {row['scenario']}" if "scenario" in row else ""
                print(f"{row['status'].upper():5} {row['case_id']} [{row['source']}, run {attempt}]{scenario}", flush=True)
            if args.show_details:
                print(json.dumps(case_details(row), ensure_ascii=False, indent=2, allow_nan=False), flush=True)
            for item in row["issues"]:
                if args.show_extracted_data:
                    print(f"{row['case_id']}: {item['category']} — {item['detail']}", file=sys.stderr)
                else:
                    print(f"      {item['category']} — {item['detail']}")
    report = build_report(args, rows, sha256(suite_bytes).hexdigest(), prompt_hash, prompt_identity=prompt_identity)
    summary = report["summary"]
    if not args.show_extracted_data:
        print(f"\n{report['mode'].capitalize()} · {summary['cases']} cases · {summary['attempts']} attempts · "
              f"{summary['passed']} passed · {summary['failed']} failed · {summary['errors']} errors")
    if args.show_details:
        schema_counts = Counter(row["checks"].get("extracted_data_schema", "not_run") for row in rows)
        print(f"ExtractedData schema · {schema_counts['pass']} passed · "
              f"{schema_counts['fail']} failed · {schema_counts['not_run']} not run")
    if not args.show_extracted_data:
        for item in report["improvements"]:
            print(f"- {item['suggestion']} ({', '.join(item['cases'])})")
    if args.report:
        try:
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        except (OSError, ValueError) as error:
            print(f"Report could not be written: {error}", file=sys.stderr)
            return 1
        if not args.show_extracted_data:
            print(f"JSON report saved to {args.report}")
    if args.show_extracted_data:
        results = [row["extracted_data"] for row in rows if "extracted_data" in row]
        print(json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False))
    return int(bool(summary["failed"] or summary["errors"]))


if __name__ == "__main__":
    sys.exit(main())
