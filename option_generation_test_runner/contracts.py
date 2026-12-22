"""Weave option generation. The public results and the policy's raw messages differ."""
import hashlib
import json
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
TITLE = "TitleGenerationResult"
DESC = "DescriptionGenerationResult"
TONE = "expression_tone"
COLORS = {"color_direction", "color_atmosphere"}
RESULT_IDS = ("request_id", "capability_id", "execution_id")


class CheckError(ValueError):
    def __init__(self, message, code="invalid_output", retryable=False):
        super().__init__(message)
        self.code, self.retryable = code, retryable


def require(ok, message, code="invalid_output"):
    if not ok:
        raise CheckError(message, code)


def unique_keys(pairs):
    data = {}
    for k, v in pairs:
        require(k not in data, "Duplicate JSON property: " + k)
        data[k] = v
    return data


def parse(text):
    return json.loads(text, object_pairs_hook=unique_keys)


def load(file):
    return parse(Path(file).read_text(encoding="utf-8"))


def policy(path):
    """The bundled JSON snapshot is valid only for the identical source YAML."""
    data = Path(path).read_bytes()
    cache = load(DATA / "policy_cache.json")
    if hashlib.sha256(data).hexdigest() == cache["sha256"]:
        return cache["policy"]
    try:
        import yaml
    except ImportError:
        require(shutil.which("ruby"), "Edited YAML needs PyYAML or Ruby. Install PyYAML with python3 -m pip install PyYAML.", "configuration")
        code = """require 'yaml'; require 'json'
        text = STDIN.read
        doc = if Psych::VERSION.to_i >= 4
          YAML.safe_load(text, aliases: true)
        else
          YAML.safe_load(text, [], [], true)
        end
        puts JSON.generate(doc)"""
        p = subprocess.run(["ruby", "-e", code], input=data, capture_output=True, timeout=15)
        require(not p.returncode, "Cannot parse policy YAML. " + p.stderr.decode(errors="replace")[:250], "configuration")
        raw = parse(p.stdout)
    else:
        try:
            raw = yaml.safe_load(data)
        except yaml.YAMLError as exc:
            raise CheckError("Invalid policy YAML: " + str(exc)[:250], "configuration") from exc
    return raw["option_generation_policy"]


def schema(name):
    return load(ROOT / "schemas" / (name + ".json"))


def validate(value, spec, path="$"):
    """Check the exact subset of JSON Schema used here. Fail closed on unknown keywords."""
    allowed = {"anyOf","type","enum","properties","required","additionalProperties","items",
               "minItems","maxItems","pattern"}
    require(not set(spec).difference(allowed), path + ": unsupported schema keyword", "configuration")
    if "anyOf" in spec:
        for sub in spec["anyOf"]:
            try:
                validate(value, sub, path)
                return
            except CheckError as error:
                if error.code == "configuration":
                    raise
        raise CheckError(path + ": no allowed type matched", "schema")
    types = {"object":dict, "array":list, "string":str, "integer":int, "boolean":bool, "null":type(None)}
    kind = spec["type"]
    require(type(value) is types[kind], f"{path}: expected {kind}", "schema")
    if "enum" in spec:
        require(value in spec["enum"], path + ": invalid enum value", "schema")
    if kind == "object":
        props = spec["properties"]
        missing = set(spec["required"]) - set(value)
        extra = set(value) - set(props)
        require(not missing, f"{path}: missing {sorted(missing)}", "schema")
        require(not extra, f"{path}: unexpected {sorted(extra)}", "schema")
        for k, v in value.items():
            validate(v, props[k], path+"."+k)
    elif kind == "array":
        require(spec.get("minItems", 0) <= len(value) <= spec.get("maxItems", len(value)),
                path + ": array length out of range", "schema")
        for i, item in enumerate(value):
            validate(item, spec["items"], f"{path}[{i}]")
    elif kind == "string" and "pattern" in spec:
        require(re.fullmatch(spec["pattern"], value), path + ": invalid format", "schema")


def raw_schema(block):
    """Translate the v1.4 output_format vocabulary to strict Structured Outputs."""
    def convert(field):
        if field == "string":
            return {"type":"string"}
        kind = field["type"]
        if kind == "object":
            props = {k:convert(v) for k,v in field["fields"].items()}
            return {"type":"object","properties":props,"required":list(props),"additionalProperties":False}
        if kind == "array":
            if "type" in field["item"]:
                item = convert(field["item"])
            else:
                item = convert({"type":"object","fields":field["item"]})
            return {"type":"array","items":item,
                    "minItems":field.get("min_items", count),"maxItems":field.get("max_items", count)}
        if kind == "string":
            return dict(field)
        raise CheckError("Unsupported policy output type", "configuration")
    count = block["generation"]["option_count"]
    return convert(block["output_format"])


def result_ids(req):
    return {k: req[k] for k in RESULT_IDS}


def validate_identity(result, req):
    for key in RESULT_IDS:
        require(result[key] == req[key], key + " did not match request")


def envelope(kind, req, rows, status="completed", error=None):
    key = "titles" if kind == TITLE else "descriptions"
    out = dict(**result_ids(req),
               status=status, **{key:rows}, error=error)
    validate(out, schema(kind))
    return out


def normalize(kind, request, raw):
    """Validate the policy response before converting any value."""
    validate(raw, raw_schema(request))
    if kind == TITLE:
        rows = [{"option_id":o["option_id"],"title":o["title"]["text"],
                 "color_codes":o.get("color_codes")} for o in raw["options"]]
    else:
        rows = raw["descriptions"]
    return envelope(kind, request, rows)


def text_key(v):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFC",v).casefold()))


def has_name(text, name):
    # Delimit the name to reject "Ann" inside "Joanne". Preserve case, script and punctuation.
    esc = re.escape(unicodedata.normalize("NFC", name.strip()))
    return bool(re.search(r"(?<!\w)"+esc+r"(?!\w)", unicodedata.normalize("NFC",text)))


def sentence_count(text, name=""):
    # Known names like "M. Lee" can contain periods. This is a smoke check, not an NLP parser.
    if name:
        text = text.replace(name, "Name")
    return len([part for part in re.split(r'[.!?。！？]+[”’"\']*(?:\s+|$)', text.strip()) if part.strip()])


def check_envelope(result, kind, req):
    validate(result, schema(kind))
    validate_identity(result, req)
    require(result["status"] == "completed", "Incomplete result: "+result["status"],"incomplete")
    require(result["error"] is None, "Completed result has an error")


def check_titles(result, req, defaults):
    check_envelope(result, TITLE, req)
    stage = req["generation"]["subject"]
    rows = result["titles"]
    n = req["generation"]["option_count"]
    require([r["option_id"] for r in rows] == [str(i+1) for i in range(n)],
            f"Expected {n} ordered decimal string IDs starting at 1")
    fmt = req["requirements"]["title_format"]
    seen = {text_key(d["title"]["text"]) for d in defaults}
    options = []
    for row in rows:
        label = row["title"]
        require(label and text_key(label), "Empty title")
        require(text_key(label) not in seen, "Duplicate or reserved title: "+label)
        seen.add(text_key(label))
        require(len(label.split()) <= fmt.get("maximum_words",1000), "Title exceeds word limit: "+label)
        if fmt["pattern"] == "adjective_pair":
            pair = label.split(fmt["separator"])
            require(len(pair)==2 and all(piece.strip() for piece in pair), "Expected a paired tone title")
            require(all(piece[0].isupper() for piece in pair), "Tone labels must use title case")
        codes = row["color_codes"]
        out = {"option_id":row["option_id"],"title":{"text":label}}
        if stage in COLORS:
            require(codes and 2<=len(codes)<=4 and len(set(codes))==len(codes)
                    and all(re.fullmatch(r"#[0-9A-F]{6}", v) for v in codes), "Expected 2–4 unique uppercase hex colors")
            out["color_codes"] = codes
        else:
            require(codes is None, "Non-palette titles must have null color_codes")
        options.append(out)
    if "values" in fmt:
        require([r["title"] for r in rows]==fmt["values"], "Preset level names or order changed")
    options.extend({"option_id":d["option_id"],"title":{"text":d["title"]["text"]}} for d in defaults)
    require(len(options)==3 and len({o["option_id"] for o in options})==3, "Expected three unique display options")
    return options


def indexed(rows, options):
    ids = [o["option_id"] for o in options]
    actual = [r["option_id"] for r in rows]
    require(len(set(actual))==len(actual) and sorted(actual)==sorted(ids), "Missing, duplicate or foreign option_id")
    return {r["option_id"]:r for r in rows}


def check_descriptions(result, req, name):
    check_envelope(result,DESC,req)
    options = req["context"]["options"]
    require(req["generation"]["option_count"] == len(options), "Wrong description count")
    mapped = indexed(result["descriptions"],options)
    fmt = req["requirements"]["description_format"]
    seen, issues = set(), []
    for opt in options:
        oid = opt["option_id"]
        desc = mapped[oid]["description"]
        require(desc and desc.strip(), f"Empty description for {oid}")
        opt["description"] = desc
        if len(desc.split()) > fmt["maximum_words"]:
            issues.append(oid+": exceeds word limit")
        if sentence_count(desc,name) != fmt["sentence_count"]:
            issues.append(oid+": wrong sentence count")
        if name:
            if not has_name(desc,name):
                issues.append(oid+": missing exact creator_name")
            if text_key(desc) in seen:
                issues.append(oid+": repeated introduction")
            seen.add(text_key(desc))
    require(not issues, " | ".join(issues), "content")
    return options
