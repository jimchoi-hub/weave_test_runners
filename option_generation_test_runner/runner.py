"""Run one complete, isolated option-generation case at a time."""
from copy import deepcopy
from uuid import uuid4
from contracts import (CheckError, DATA, TITLE, DESC, TONE, COLORS, require, load, schema, validate,
                       raw_schema, normalize, envelope, check_titles, check_descriptions, indexed,
                       result_ids, validate_identity)
from sol import generation_prompt, judge_prompt


def verify_config(name, case, p):
    require(name in p, f"No policy for {name}", "configuration")
    rule=p[name]
    require(case.get("capability_id")=="option_generation", "Expected an option_generation node", "configuration")
    cap=rule["capability_result"]
    require(isinstance(cap["execution_id"],str) and cap["execution_id"].strip(), "Missing execution ID","configuration")
    op=rule["operation_id"]
    require(op==case["operation_id"], "Operation differs from interview binding", "configuration")
    require(op in ("title_generation","title_description_generation","title_color_description_generation"),
            "Unsupported operation", "configuration")
    ctx=case["context"]
    data=rule["data_requirements"]
    require(set(ctx)=={"user_response","human_context"}, "Expected only user_response and human_context", "configuration")
    answers=ctx["user_response"]
    require(isinstance(answers,dict) and set(answers)<=set(data["user_response"]["fields"]),
            "Unexpected user_response field", "configuration")
    for field in data["user_response"].get("required_fields",[]):
        require(answers.get(field), f"Missing required answer: {field}", "configuration")
    if name=="symbol_form":
        require(answers.get("symbol_mode")=="symbol","symbol_form requires a confirmed symbol", "configuration")
    hc=ctx["human_context"]
    require(isinstance(hc,dict) and set(hc)<=set(data["human_context"])-{"enabled"}, "Unbound human context", "configuration")
    for section, values in hc.items():
        require(isinstance(values,dict) and set(values)<=set(data["human_context"][section]),
                f"Unexpected human_context.{section} key", "configuration")
    if name==TONE:
        for label, val in (("creator_name",answers.get("creator_name")),("meaning",case.get("meaning"))):
            require(isinstance(val,str) and val.strip(), f"expression_tone requires {label}", "configuration")
    titles=rule["title_generation"]
    desc=rule["description_generation"]
    expected=2 if name in ("lettering_direction","symbol_motif") else 3
    require(titles["enabled"] and titles["generation"]["option_count"]==expected,"Wrong generated title count","configuration")
    fixed=rule.get("default_options",[])
    require(len(fixed)+expected==3, "Wrong default count", "configuration")
    if fixed:
        target=("no_lettering","No Lettering") if name=="lettering_direction" else ("lettering_only","Lettering Only")
        require((fixed[0]["option_id"],fixed[0]["title"]["text"])==target, "Wrong reserved ID or label","configuration")
    require(desc["enabled"]==(op!="title_generation"), "Description pass and operation disagree", "configuration")
    if desc["enabled"]:
        require(desc["generation"]["option_count"]==3, "All three options require descriptions","configuration")
    palette="color_codes" in titles["output_format"]["fields"]["options"]["item"]
    require(palette==(op=="title_color_description_generation")== (name in COLORS), "Palette routing mismatch","configuration")
    for kind,b in ((TITLE,titles),(DESC,desc)):
        if b["enabled"]:
            fmt=b["result_format"]
            require(fmt["contract"]==kind and fmt["schema"]==schema(kind),
                    f"{kind} schema differs from the public contract","configuration")
            require(fmt["metadata"]=={"request_id":"request.request_id","capability_id":"node.capability_id",
                                     "execution_id":"capability_result.execution_id"}
                    and cap["metadata"]["capability_id"]==fmt["metadata"]["capability_id"],
                    f"Invalid {kind} ID binding","configuration")
            require(b["generation"]["subject"]==name and b["execution"]["mode"]=="single_request",
                    "Wrong stage or execution mode", "configuration")
    return rule


def build_request(case, rule, rid, kind, candidate, options=None):
    block=rule["title_generation" if kind==TITLE else "description_generation"]
    # Only resolve trusted metadata. Creator content must never supply an ID.
    fmt=block["result_format"]
    sources={"request.request_id":rid, "node.capability_id":case["capability_id"],
             "capability_result.execution_id":rule["capability_result"]["execution_id"]}
    req={k:sources[path] for k,path in fmt["metadata"].items()}
    req["context"]=deepcopy(case["context"])
    req["result_format"]=fmt
    for k in ("generation","execution","requirements","output_format"):
        req[k]=deepcopy(block[k])
    if kind==DESC:
        req["context"]["options"]=deepcopy(options)
        if req["generation"]["subject"]==TONE and candidate:
            req["context"]["meaning"]=case["meaning"]
            req["requirements"]=load(DATA/"expression_tone.json")
    return req


def generate(kind, req, client, wire, sample):
    if client is None:
        return normalize(kind,req,deepcopy(sample))
    schema_result = wire=="result"
    spec=req["result_format"]["schema"] if schema_result else raw_schema(req)
    payload={k:req[k] for k in ("context","generation","requirements")}
    if schema_result:
        payload.update(result_ids(req))
    raw=client.call(kind if schema_result else "Policy"+kind, generation_prompt(req,kind,wire),payload,spec)
    if schema_result:
        validate(raw,spec)
        validate_identity(raw,req)
        return raw
    return normalize(kind,req,raw)


def evaluate(stage, case, rule, options, client, record, threshold):
    is_tone=stage==TONE
    role="ToneEvaluation" if is_tone else "ThemeEvaluation"
    spec=schema(role)
    evidence={"stage":stage, "creator_context":case["context"],
              "purpose":rule["title_generation"]["requirements"]["purpose"],
              "reserved_choices":[v["option_id"] for v in rule.get("default_options",[])],
              "candidates":options}
    if is_tone:
        evidence["shared_meaning"]=case["meaning"]
    # No generator messages, reference answers, chain of thought or previous_response_id.
    grade=client.call(role,judge_prompt(is_tone),evidence,spec)
    validate(grade,spec)
    scores=indexed(grade["options"],options)
    require(all(row["reason"].strip() for row in scores.values()) and grade["summary"].strip(), "Empty judge rationale")
    record["evaluation"]=grade
    record["checks"]["theme"]="PASS" if all(v["score"]>=threshold for v in scores.values()) else "FAIL"
    if is_tone:
        record["checks"]["meaning"]="PASS" if all(v["preserves_meaning"] for v in scores.values()) else "FAIL"
        record["checks"]["voices"]="PASS" if grade["distinct_voices"] and all(v["matches_tone"] for v in scores.values()) else "FAIL"


def run_case(stage, case, policy, samples, *, client=None, candidate=True, threshold=4, wire="result"):
    rid="req_"+uuid4().hex
    record={"stage":stage,"interview":case.get("interview"),"request_id":rid,"results":{},
            "checks":{"titles":"PENDING","descriptions":"PENDING","policy":"PENDING","theme":"PENDING"}}
    checks=record["checks"]
    if stage==TONE:
        checks.update(name_and_sentences="PENDING",meaning="PENDING",voices="PENDING")
        record["meaning"]=case.get("meaning")
    before=len(client.calls) if client else 0
    current="policy"
    req=None
    kind=None
    try:
        rule=verify_config(stage,case,policy)
        if not rule["description_generation"]["enabled"]:
            checks["descriptions"]="N/A"
        options=[]
        for kind,slot in ((TITLE,"titles"),(DESC,"descriptions")):
            if checks[slot]=="N/A":
                continue
            req=build_request(case,rule,rid,kind,candidate,options)
            current=slot
            fixture_key="title_output" if kind==TITLE else "candidate_output" if candidate and stage==TONE else "description_output"
            sample=samples[stage][fixture_key] if client is None else None
            result=generate(kind,req,client,wire,sample)
            record["results"][kind]=result
            checks[slot]="PASS"
            current="policy"
            if kind==TITLE:
                options=check_titles(result,req,rule.get("default_options",[]))
                record["options"]=options
            else:
                name=case["context"]["user_response"]["creator_name"].strip() if stage==TONE else ""
                # Validate the displayed descriptions independently of their response order.
                record["options"]=req["context"]["options"]
                try:
                    options=check_descriptions(result,req,name)
                except CheckError as exc:
                    if exc.code!="content":
                        raise
                    # Valid IDs and strings can still be judged even if the local name/length check fails.
                    options=record["options"]
                    checks["policy"]="FAIL"
                    record["issue"]={"code":"content","message":str(exc),"retryable":False}
                if stage==TONE:
                    checks["name_and_sentences"]="FAIL" if checks["policy"]=="FAIL" else "PASS"
        if checks["policy"]=="PENDING":
            checks["policy"]="PASS"
        if client is not None:
            current="theme"
            evaluate(stage,case,rule,options,client,record,threshold)
    except CheckError as exc:
        if current in ("titles","descriptions") and req is not None:
            record["results"][kind]=envelope(kind,req,[],status="failed",
                         error={"code":exc.code,"message":str(exc),"retryable":exc.retryable})
        checks[current]="FAIL" if exc.code in ("content","schema","invalid_output","incomplete") else "ERROR"
        previous=record.get("issue",{}).get("message","")
        record["issue"]={"code":exc.code,"message":(previous+" | " if previous else "")+str(exc),"retryable":exc.retryable}
    except (TypeError, KeyError, AttributeError, IndexError, ValueError) as exc:
        checks[current]="ERROR"
        record["issue"]={"code":"configuration","message":"Invalid policy or fixture: "+str(exc)[:180],"retryable":False}
    if client is not None:
        record["calls"]=client.calls[before:]
    values=set(checks.values())
    record["status"]=("ERROR" if "ERROR" in values else "FAIL" if "FAIL" in values else
                      "LOCAL" if client is None else "ERROR" if "PENDING" in values else "PASS")
    return record
