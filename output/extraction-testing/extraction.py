import json
import math
from uuid import NAMESPACE_URL, uuid5

from jsonschema import Draft202012Validator


TEXT_SOURCES = ("message", "text_input", "custom_input")


class StageInputError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def object_schema(properties):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


def json_value_schema(value, *, field="value"):
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError(f"{field} object keys must be strings")
        return object_schema({key: json_value_schema(item, field=field) for key, item in value.items()})
    if isinstance(value, list):
        item_schemas = []
        for item in value:
            schema = json_value_schema(item, field=field)
            if schema not in item_schemas:
                item_schemas.append(schema)
        return {"type": "array", "items": {"anyOf": item_schemas} if item_schemas else {"type": "null"}}
    scalar_types = {str: "string", bool: "boolean", int: "number", float: "number", type(None): "null"}
    if type(value) not in scalar_types:
        raise ValueError(f"{field} must contain JSON values")
    return {"type": scalar_types[type(value)]}


def validate(instance, schema):
    Draft202012Validator(schema).validate(instance)


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def clean_text(value, field):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text or null")
    return value.strip() or None


def read_interaction(case):
    interaction = case["interaction_result"]
    if not isinstance(interaction, dict):
        raise ValueError("interaction_result must be an object")
    for key in ("user_id", "session_id", "message_id", "conversation_id"):
        if not nonblank(interaction.get(key)):
            raise ValueError(f"interaction_result.{key} must be nonblank")
    user_input = interaction["user_input"]
    if not isinstance(user_input, dict):
        raise ValueError("user_input must be an object")
    for key in ("message_id", "conversation_id"):
        if user_input.get(key) not in (None, interaction[key]):
            raise ValueError(f"user_input.{key} must match interaction_result.{key}")
    return interaction, user_input


def evidence(case, user_input, sources):
    records = []
    for source in sources:
        if source not in TEXT_SOURCES:
            raise ValueError(f"Unsupported text evidence source: {source!r}")
        if source == "message" and case.get("message_verified") is not True:
            continue
        value = clean_text(user_input.get(source), source)
        if value is not None:
            records.append({"source": source, "value": value})
    return records


def envelope(mode, interaction, stage_id=None, definition=None, catalog_version=None):
    identity_fields = ("user_id", "session_id", "conversation_id", "message_id")
    scope = [mode, stage_id, *(interaction[key] for key in identity_fields)]
    return {
        "extraction_id": str(uuid5(NAMESPACE_URL, json.dumps(scope))),
        "stage_id": stage_id,
        "session_id": interaction["session_id"],
        "user_id": interaction["user_id"],
        "definition": definition if definition is not None else {"id": None, "version": None},
        "capability_list": {"version": catalog_version},
        "extraction_results": [],
        "missing_targets": [],
        "capability_requests": [],
    }


def definition_identity(definition, *, version_as_text=False):
    version = definition["version"]
    if type(version) is float and not math.isfinite(version):
        raise ValueError("Definition version must be finite")
    if version is not None and type(version) not in (int, float) and not nonblank(version):
        raise ValueError("Definition version must be a number, a nonblank label, or null")
    if version_as_text:
        version = str(version) if version is not None else None
    elif type(version) is float:
        version = int(version) if version.is_integer() else None
    elif isinstance(version, str):
        # Authoring version labels carry no integer revision in TargetData.
        version = None
    return {"id": definition["id"], "version": version}


def value_schema(target):
    enum = target["schema"].get("enum")
    if enum is not None:
        if (not isinstance(enum, list) or not enum or not all(nonblank(value) for value in enum)
                or len(enum) != len(set(enum))):
            raise ValueError(f"Invalid enum for target {target['target_id']!r}")
        return {"type": ["string", "null"], "enum": [*enum, None]}
    shape = target["schema"].get("value_schema", {"type": "string"})
    return {"anyOf": [shape, {"type": "null"}]}


def stage_evidence(case, user_input, extraction):
    selection = extraction.get("selection")
    if selection is None:
        return evidence(case, user_input, extraction.get("sources", ["text_input"]))

    # The fixture supplies the options rendered for this turn. Use their labels, not submitted labels.
    selected = user_input.get("options")
    if selected is None:
        selected = []
    if not isinstance(selected, list) or not all(nonblank(option_id) for option_id in selected):
        raise StageInputError("invalid_selection", "Expected a list of selected option IDs")
    if len(selected) != len(set(selected)):
        raise StageInputError("invalid_selection", "Duplicate selected option ID")
    rendered = case.get("rendered_options", {})
    if any(not nonblank(rendered.get(option_id)) for option_id in selected):
        raise StageInputError("invalid_selection", "Selected option is absent from the current rendered options")

    custom_input = None
    value = {"selected_labels": [rendered[option_id] for option_id in selected]}
    if selection.get("include_custom_input"):
        custom_input = clean_text(user_input.get("custom_input"), "custom_input")
        value["custom_input"] = custom_input
    count = len(selected) + (custom_input is not None)
    maximum = selection.get("maximum")
    if maximum is not None and count > maximum:
        raise StageInputError("invalid_selection", "Too many selections for this stage")
    if count < selection["minimum"]:
        return []
    return [{"source": "options", "value": value}]


def prepare_stage(case, prompt):
    target_data = case.get("target_data")
    if not isinstance(target_data, dict):
        raise ValueError("Stage extraction requires target_data with stage_id, definition, and targets")
    interaction, user_input = read_interaction(case)
    stage_id = target_data["stage_id"]
    if not nonblank(stage_id):
        raise ValueError("target_data.stage_id must be nonblank")
    definition = definition_identity(target_data["definition"])
    policy = case.get("stage_actions", {})
    action = user_input.get("action")
    skip_actions = policy.get("skip_targets_by_action", {})
    skipped = set(skip_actions.get(action, []))
    if action not in policy.get("collect_actions", ["continue", None]) and action not in skip_actions:
        raise StageInputError("outside_extraction", f"Action {action!r} is outside this extraction fixture's collect/skip paths")

    targets = target_data["targets"]
    ids = [target["target_id"] for target in targets]
    if not all(nonblank(target_id) for target_id in ids) or len(ids) != len(set(ids)):
        raise ValueError("Target IDs must be unique nonblank strings")
    if not skipped.issubset(ids):
        raise ValueError("Skip mapping references an unknown target")

    model_targets, records, properties = [], {}, {}
    for target in targets:
        target_id = target["target_id"]
        if not nonblank(target.get("description")) or any(
            type(target.get(key)) is not bool for key in ("required", "skippable")
        ):
            raise ValueError(f"Target {target_id!r} needs a description and boolean fulfillment rules")
        mode = target["extraction"]["mode"]
        if mode not in ("direct", "semantic"):
            raise ValueError(f"Invalid extraction mode for {target_id!r}")
        if target_id in skipped:
            continue
        shape = value_schema(target)
        Draft202012Validator.check_schema(shape)
        approved = stage_evidence(case, user_input, target["extraction"])
        if mode == "direct":
            has_candidate = len(approved) == 1 and Draft202012Validator(shape).is_valid(approved[0]["value"])
            if not has_candidate:
                approved = []
        records[target_id] = approved
        properties[target_id] = shape
        model_targets.append({**target, "extraction": {"mode": mode}})

    schema = object_schema({"values": object_schema(properties)})
    payload = {"target_data": {**target_data, "targets": model_targets}, "evidence_by_target": records}
    rules = case.get("stage_instructions", [])
    if rules:
        prompt = "\n\n".join([prompt, "TRUSTED STAGE EXTRACTION RULES\n" + "\n".join(rules)])

    def finish(raw, *, version_as_text=False):
        identity = definition_identity(target_data["definition"], version_as_text=True) if version_as_text else definition
        result = envelope("stage", interaction, stage_id, identity)
        for target in targets:
            target_id = target["target_id"]
            value = raw["values"].get(target_id)
            approved = records.get(target_id, [])
            if value is not None and (not approved or (isinstance(value, str) and not nonblank(value))):
                raise ValueError(f"Unsupported value or blank output for target {target_id!r}")
            if approved and target["extraction"]["mode"] == "direct" and value != approved[0]["value"]:
                raise ValueError(f"Direct output differs from approved evidence for {target_id!r}")
            result["extraction_results"].append({
                "target_id": target_id, "description": target["description"],
                "extracted_value": value, "target_satisfied": value is not None,
            })
            if target["required"] and value is None and not (target_id in skipped and target["skippable"]):
                result["missing_targets"].append(target_id)
        return result

    no_call = {"values": dict.fromkeys(properties)} if not any(records.values()) else None
    return prompt, payload, schema, finish, no_call


def prepare_chat(case, prompt, catalog, schema):
    interaction, user_input = read_interaction(case)
    records = evidence(case, user_input, TEXT_SOURCES)
    context = {
        "referenced_image_generation": None, "pending_capability": None,
        "unavailable_interview_ids": [], "suppressed_interview_ids": [],
        **case.get("chat_context", {}),
    }
    reference = context["referenced_image_generation"]
    model_context = dict(context)
    if reference is not None:
        model_context["referenced_image_generation"] = {"brief": reference["brief"]}
    payload = {"interaction": {"evidence": records}, "context": model_context}
    prompt += "\n\nTRUSTED CHAT CAPABILITY LIST\n" + json.dumps(catalog, ensure_ascii=False)
    routes = {(row["capability_id"], row["operation_id"]): row for row in catalog["capabilities"]}
    interviews = {(row["experience_id"], row["operation_id"]) for row in catalog["interviews"]}
    if len(routes) != len(catalog["capabilities"]) or len(interviews) != len(catalog["interviews"]):
        raise ValueError("Chat catalog has duplicated routes")

    def finish(raw):
        result = envelope("chat", interaction, catalog_version=catalog["version"])
        decision = raw["decision"]
        kind = decision["kind"]
        if kind == "request_capability":
            key = (decision["capability_id"], decision["operation_id"])
            if key not in routes:
                raise ValueError(f"Unknown capability route: {key}")
            route = routes[key]
            argument = route["request_text"]
            value = clean_text(decision["request_text"], "request_text")
            if value is None and (argument["required"] or decision["request_text"] is not None):
                raise ValueError("Capability request requires nonblank request_text")
            if any(not context.get(required) for required in route["required_context"]):
                raise ValueError(f"Missing required context for {key}")
            arguments = {"operation_id": key[1], "arguments": {argument["argument_key"]: value}}
            if key == ("image_generation", "regenerate"):
                if not nonblank(reference.get("prior_generation_id")):
                    raise ValueError("Regeneration requires a verified prior_generation_id")
                arguments["prior_generation_id"] = reference["prior_generation_id"]
            result["capability_requests"].append({
                "capability_id": key[0], "description": route["description"],
                "extracted_value": arguments, "confidence": None,
            })
        elif kind == "clarify":
            if not nonblank(decision["question"]):
                raise ValueError("Clarification requires a question")
        elif kind == "suggest_interview":
            experience_id = decision["experience_id"]
            if (experience_id, decision["operation_id"]) not in interviews:
                raise ValueError("Unknown interview route")
            if experience_id in context["unavailable_interview_ids"] or (
                experience_id in context["suppressed_interview_ids"] and decision["basis"] != "explicit_request"
            ):
                raise ValueError("Interview unavailable for this decision")
            if not nonblank(decision["reason"]):
                raise ValueError("Interview offer requires a reason")
        return result

    no_call = {"decision": {"kind": "none"}} if not records else None
    return prompt, payload, schema, finish, no_call
