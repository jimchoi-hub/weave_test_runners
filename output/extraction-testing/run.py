import argparse
import json
import os
import sys
from pathlib import Path

import yaml
from jsonschema.exceptions import SchemaError, ValidationError

from claude import claude_structured_output, parse_json, parse_response, request_body
from extraction import nonblank, prepare_chat, prepare_stage, validate


ROOT = Path(__file__).resolve().parent
PROMPTS = {
    "stage": ROOT.parent / "stage-extraction" / "stage_extraction_prompt.yaml",
    "chat": ROOT.parent / "chat-extraction" / "chat_extraction_prompt.txt",
}


def load_json(path):
    return parse_json(path.read_text(encoding="utf-8"))


def load_stage_prompt(path):
    if path.suffix.lower() not in {".yaml", ".yml"}:
        return path.read_text(encoding="utf-8"), None

    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    operation = document.get("stage_extraction_prompt") if isinstance(document, dict) else None
    if not isinstance(operation, dict) or not nonblank(operation.get("prompt_file")):
        raise ValueError("Expected stage_extraction_prompt with a nonblank prompt_file")
    identity = operation.get("identity")
    if not isinstance(identity, dict) or not all(
        nonblank(identity.get(key)) for key in ("id", "version", "category")
    ):
        raise ValueError("Stage prompt identity requires a text id, version, and category")
    return (path.parent / operation["prompt_file"]).read_text(encoding="utf-8"), identity


def prepare(mode, case, prompt_path=None):
    if mode == "stage" and prompt_path is None and "stage_extraction_prompt" in case:
        prompt = case["stage_extraction_prompt"]
    elif mode == "stage":
        prompt, _ = load_stage_prompt(prompt_path or PROMPTS[mode])
    else:
        prompt = (prompt_path or PROMPTS[mode]).read_text(encoding="utf-8")
    if not nonblank(prompt):
        raise ValueError("The extraction prompt must be nonblank text")
    prompt = prompt.strip()
    if mode == "stage":
        return prepare_stage(case, prompt)
    folder = ROOT.parent / "chat-extraction"
    catalog = yaml.safe_load((folder / "chat_capability_list.yaml").read_text(encoding="utf-8"))
    schema = load_json(folder / "claude_output_schema.json")
    return prepare_chat(case, prompt, catalog["chat_capability_list"], schema)


def receive_candidate(case, body, no_call, live):
    if live and no_call is None:
        return parse_response(claude_structured_output(body)), "claude"
    if not live and "mock_response" in case:
        return parse_response({
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": json.dumps(case["mock_response"])}],
        }), "mock"
    if no_call is not None:
        return no_call, "local"
    raise ValueError("Add mock_response to the case or run with --live")


def finish_result(raw, finish):
    result = finish(raw)
    validate(result, load_json(ROOT / "extracted_data.schema.json"))
    return result


def finish_stage_result(raw, finish, schema_path, *, report_all_missing=False, include_descriptions=True,
                        version_as_text=False):
    result = finish(raw, version_as_text=True) if version_as_text else finish(raw)
    if result.get("capability_list") != {"version": None} or result.get("capability_requests") != []:
        raise ValueError("Stage extraction requires an empty capability result before the StageUpdater handoff")
    result.pop("extraction_id", None)
    result["capability_list"] = {"id": None, "version": None}
    result["capability_requests"] = [{
        "capability_id": None,
        "description": None,
        "extracted_value": None,
        "confidence": None,
    }]
    if not include_descriptions:
        for row in (*result["extraction_results"], *result["capability_requests"]):
            row.pop("description", None)
    if report_all_missing:
        result["missing_targets"] = [
            row["target_id"] for row in result["extraction_results"] if row["target_satisfied"] is False
        ]
    validate(result, load_json(schema_path))
    return result


def interaction_identity_check(result, interaction):
    return {key: result[key] == interaction[key] for key in ("session_id", "user_id")}


def run_case(mode, case, args, *, finalize=finish_result, show_request=False):
    prompt, payload, schema, finish, no_call = prepare(mode, case, args.prompt)
    body = request_body(args.model, prompt, payload, schema, args.max_tokens)
    if show_request:
        return body

    raw, _ = receive_candidate(case, body, no_call, args.live)
    validate(raw, schema)
    result = finalize(raw, finish)
    identity = interaction_identity_check(result, case["interaction_result"])
    mismatches = [key for key, matches in identity.items() if not matches]
    if mismatches:
        raise ValueError(f"ExtractedData identity differs from InteractionResult: {', '.join(mismatches)}")
    return result


def run(args):
    return run_case(args.mode, load_json(args.case), args, show_request=args.show_request)


def main():
    parser = argparse.ArgumentParser(description="Test Weave extraction and print validated ExtractedData JSON.")
    parser.add_argument("mode", choices=tuple(PROMPTS))
    parser.add_argument("case", type=Path, help="JSON case containing a mock InteractionResult")
    parser.add_argument("--prompt", type=Path, help="Override the stage or chat system prompt")
    parser.add_argument("--model", default=os.environ.get("ANTHROPIC_MODEL"), help="Claude model ID")
    parser.add_argument("--max-tokens", type=int, default=1024)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Send the fixture to Anthropic")
    mode.add_argument("--show-request", action="store_true", help="Print the API body without sending it")
    args = parser.parse_args()
    if (args.live or args.show_request) and not args.model:
        parser.error("--live and --show-request require --model or ANTHROPIC_MODEL")
    if args.max_tokens < 1:
        parser.error("--max-tokens must be positive")
    try:
        result = run(args)
    except (OSError, ValueError, KeyError, TypeError, SchemaError, ValidationError, yaml.YAMLError) as error:
        message = error.message if isinstance(error, (SchemaError, ValidationError)) else str(error)
        print(f"Extraction failed: {message}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
