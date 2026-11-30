import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def parse_json(text):
    return json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)


def request_body(model, system, payload, schema, max_tokens):
    return {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        "output_config": {"format": {"type": "json_schema", "schema": schema}},
    }


def parse_response(response):
    stop = response.get("stop_reason")
    if stop != "end_turn":
        raise ValueError(f"Claude did not complete extraction (stop_reason={stop!r})")
    blocks = [block for block in response["content"] if block["type"] == "text"]
    if len(blocks) != 1 or not isinstance(blocks[0].get("text"), str):
        raise ValueError("Expected one Claude structured-output text block")
    return parse_json(blocks[0]["text"])


def claude_structured_output(body):
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise ValueError("Set ANTHROPIC_API_KEY before using --live")
    request = Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=90) as response:
            return parse_json(response.read())
    except HTTPError as error:
        details = parse_json(error.read())
        error_type = details.get("error", {}).get("type", "unknown_error")
        raise ValueError(f"Claude HTTP {error.code} ({error_type})") from error
    except (URLError, TimeoutError) as error:
        raise ValueError(f"Claude connection failed: {error}") from error
