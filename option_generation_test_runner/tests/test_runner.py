"""No network calls. Use fixtures and a fake HTTP transport for the real Responses client."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from copy import deepcopy
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch
from urllib.error import HTTPError

from contracts import (policy, DATA, load, CheckError, TONE, TITLE, DESC, schema, validate, normalize,
                       has_name, sentence_count, check_descriptions, envelope)
from runner import run_case, build_request
from run import main
from sol import Sol, MODEL, unpack, URL

P=policy(DATA/"option_generation_policy.yaml")
C=load(DATA/"cases.json")
S=load(DATA/"replay.json")


def example(name=TONE, *, samples=None, client=None, **kw):
    return run_case(name,C[name],P,S if samples is None else samples,client=client,**kw)


class MockHTTP:
    """A test double for Responses, not a model or evidence of creative quality."""
    def __init__(self, tweak=None):
        self.sent=[]
        self.tweak=tweak

    def __call__(self,request,timeout):
        assert request.full_url==URL and timeout>0
        body=json.loads(request.data)
        spec=body["text"]["format"]
        payload=json.loads(body["input"])
        self.sent.append(body)
        role=spec["name"]
        if role in ("ThemeEvaluation","ToneEvaluation"):
            rows=[]
            for opt in reversed(payload["candidates"]):
                row=dict(option_id=opt["option_id"],score=4,reason="Test evidence.")
                if role=="ToneEvaluation":
                    row.update(matches_tone=True,preserves_meaning=True)
                rows.append(row)
            out=dict(options=rows,summary="Mock evaluator for transport tests only.")
            if role=="ToneEvaluation":
                out.update(distinct_voices=True)
        else:
            name=payload["generation"]["subject"]
            title=role.endswith(TITLE)
            key="title_output" if title else "candidate_output" if name==TONE else "description_output"
            out=deepcopy(S[name][key])
            if not role.startswith("Policy"):
                rows=([dict(option_id=r["option_id"],title=r["title"]["text"],color_codes=r.get("color_codes"))
                       for r in out["options"]] if title else out["descriptions"])
                out=envelope(TITLE if title else DESC,payload,rows)
        if self.tweak:
            self.tweak(role,out)
        result={"id":"resp_test","status":"completed","model":MODEL,"output":[{"type":"reasoning"},
                {"type":"message","content":[{"type":"output_text","text":json.dumps(out)}]}]}
        return io.BytesIO(json.dumps(result).encode())


def mock(tweak=None):
    return Sol("mock-secret-value",MockHTTP(tweak))


class TestRunner(unittest.TestCase):
    def test_all_stages_local(self):
        results=[example(k) for k in C]
        self.assertEqual(len(results),14)
        self.assertTrue(all(r["status"]=="LOCAL" and r["checks"]["theme"]=="PENDING" for r in results))
        self.assertEqual(sum(DESC in r["results"] for r in results),9)
        for r in results:
            for kind,result in r["results"].items():
                validate(result,schema(kind))
                self.assertEqual(result["request_id"],r["request_id"])
                self.assertEqual(result["capability_id"],"option_generation")
                self.assertEqual(result["execution_id"],"option_generation")
                self.assertEqual(result["status"],"completed")
                self.assertIsNone(result["error"])
            self.assertEqual(len(r["options"]),3)

    def test_result_format_every_enabled_pass(self):
        for name,rule in P.items():
            if name=="identity":
                continue
            for block,kind in (("title_generation", TITLE), ("description_generation", DESC)):
                if rule[block]["enabled"]:
                    fmt=rule[block]["result_format"]
                    self.assertEqual(fmt["metadata"]["capability_id"],"node.capability_id")
                    self.assertEqual(fmt["schema"],schema(kind))
                    self.assertIn("capability_id",fmt["schema"]["required"])
                    self.assertEqual(fmt["schema"]["properties"]["capability_id"],{"type":"string"})

    def test_distinct_capability_and_execution(self):
        p=deepcopy(P)
        p[TONE]["capability_result"]["execution_id"]="exec_123"
        for client,wire in ((None,"policy"),(mock(),"policy"),(mock(),"result")):
            r=run_case(TONE,C[TONE],p,S,client=client,wire=wire)
            self.assertEqual(r["status"],"PASS" if client else "LOCAL")
            for kind in (TITLE,DESC):
                obj=r["results"][kind]
                self.assertEqual(obj["capability_id"],"option_generation")
                self.assertEqual(obj["execution_id"],"exec_123")
                self.assertEqual(obj["request_id"],r["request_id"])
            if client and wire=="result":
                for call in client.open.sent[:2]:
                    self.assertEqual(json.loads(call["input"])["capability_id"],"option_generation")
                    self.assertIn("capability_id",call["instructions"])

    def test_missing_null_or_foreign_capability_rejected(self):
        for kind in (TITLE,DESC):
            for bad in ("absent",None,2,"image_search",""):
                def change(role,out):
                    if role==kind:
                        if bad=="absent":
                            del out["capability_id"]
                        else:
                            out["capability_id"]=bad
                r=example(client=mock(change))
                self.assertEqual(r["status"],"FAIL")
                self.assertEqual(len(r["calls"]),1 if kind==TITLE else 2)
                failed=r["results"][kind]
                self.assertEqual(failed["capability_id"],"option_generation")
                self.assertEqual(failed["status"],"failed")
                self.assertIn("capability_id",failed["error"]["message"])

    def test_incomplete_results_keep_the_node_id(self):
        for kind in (TITLE,DESC):
            for status in ("partial","failed"):
                def change(role,out):
                    if role==kind:
                        out.update(status=status,error={"code":"test","message":"incomplete","retryable":True})
                r=example(client=mock(change))
                self.assertEqual(r["status"],"FAIL")
                result=r["results"][kind]
                self.assertEqual(result["status"],status)
                self.assertEqual(result["capability_id"],"option_generation")
                self.assertNotIn("evaluation",r)

    def test_bad_capability_binding_blocks_calls(self):
        case=deepcopy(C[TONE])
        case["capability_id"]="image_generation"
        r=run_case(TONE,case,P,S,client=mock())
        self.assertEqual(r["status"],"ERROR")
        self.assertEqual(r["calls"],[])

    def test_baseline_is_a_negative_control(self):
        result=example(candidate=False)
        self.assertEqual(result["status"],"FAIL")
        self.assertEqual(result["issue"]["message"].count("missing exact creator_name"),3)

    def test_no_wrong_person_or_partial_name(self):
        self.assertFalse(has_name("I am Joanna.","Ann"))
        self.assertFalse(has_name("I am Minae.","Mina"))
        self.assertFalse(has_name("I am MINA.","Mina"))
        self.assertTrue(has_name("I’m 민아, a potter.","민아"))
        self.assertEqual(sentence_count("I’m M. Lee, a potter.","M. Lee"),1)

    def test_name_cannot_be_missing_from_context(self):
        case=deepcopy(C[TONE])
        case["context"]["user_response"]["creator_name"]=None
        result=run_case(TONE,case,P,S,client=mock())
        self.assertEqual(result["status"],"ERROR")
        self.assertEqual(result["calls"],[])

    def test_equal_sentences_and_lengths_fail(self):
        for text in ("I’m Mina. I make cups.","Mina "+"word "*27+".",S[TONE]["candidate_output"]["descriptions"][1]["description"]):
            s=deepcopy(S)
            s[TONE]["candidate_output"]["descriptions"][0]["description"]=text
            self.assertEqual(example(samples=s)["status"],"FAIL")

    def test_one_reserved_choice(self):
        for name,fixed in (("symbol_motif","lettering_only"),("lettering_direction","no_lettering")):
            r=example(name)
            self.assertEqual(len(r["results"][TITLE]["titles"]),2)
            self.assertEqual(r["options"][-1]["option_id"],fixed)
            self.assertEqual(DESC in r["results"],name=="lettering_direction")
            if name=="lettering_direction":
                self.assertEqual(len(r["results"][DESC]["descriptions"]),3)
                self.assertTrue(r["options"][-1]["description"])

    def test_symbol_gate(self):
        case=deepcopy(C["symbol_form"])
        case["context"]["user_response"]["symbol_mode"]="no_symbol"
        self.assertEqual(run_case("symbol_form",case,P,S)["status"],"ERROR")

    def test_permutation_does_not_break_join(self):
        s=deepcopy(S)
        s[TONE]["candidate_output"]["descriptions"].reverse()
        self.assertEqual(example(samples=s)["options"],example()["options"])

    def test_missing_extra_duplicate_or_unknown_ids(self):
        for mutation in (lambda rows:rows.pop(),lambda rows:rows.append(rows[0]),lambda rows:rows[0].update(option_id="3"),
                         lambda rows:rows[0].update(option_id="9"),lambda rows:rows[0].update(option_id=1)):
            s=deepcopy(S)
            mutation(s[TONE]["candidate_output"]["descriptions"])
            self.assertEqual(example(samples=s)["status"],"FAIL")

    def test_palette_mutations_and_unexpected_palette(self):
        for arr in (["#333333"],["#AAAAAA","#AAAAAA"],["#aaaaaa","#434654"],["black","white"]):
            s=deepcopy(S)
            s["color_direction"]["title_output"]["options"][0]["color_codes"]=arr
            self.assertEqual(example("color_direction",samples=s)["status"],"FAIL")
        self.assertIsNone(example("cover_image_concepts")["results"][TITLE]["titles"][0]["color_codes"])

    def test_flat_title_and_nullable_errors(self):
        result=example()["results"][TITLE]
        self.assertIsInstance(result["titles"][0]["title"],str)
        for val in ("partial","failed"):
            partial=deepcopy(result)
            partial.update(status=val,error={"code":"bad","message":"bad","retryable":False})
            partial["titles"][0]["title"]=None
            validate(partial,schema(TITLE))
        r=example()["results"][DESC]
        r["descriptions"][0]["description"]=None
        validate(r,schema(DESC))

    def test_schema_negative_paths(self):
        for mutate in (lambda r:r.update(status="success"),lambda r:r.update(extra=True),
                       lambda r:r.pop("error"),lambda r:r.update(error={"code":"bad","message":"bad","retryable":1}),
                       lambda r:r["titles"][0].update(title={"text":"wrong"}),lambda r:r["titles"][0].update(option_id=1)):
            r=example()["results"][TITLE]
            mutate(r)
            with self.assertRaises(CheckError):
                validate(r,schema(TITLE))

    def test_all_37_requests_in_both_wire_modes(self):
        for wire in ("result","policy"):
            client=mock()
            for name in C:
                record=example(name,client=client,wire=wire)
                self.assertEqual(record["status"],"PASS",record)
                self.assertNotIn("mock-secret-value",json.dumps(record))
                self.assertEqual(record["options"],example(name)["options"])
            self.assertEqual(len(client.calls),37)
            self.assertEqual(len([c for c in client.calls if c["role"].endswith("Evaluation")]),14)
            for sent in client.open.sent:
                self.assertEqual(sent["model"],"gpt-6.2-sol")
                self.assertFalse(sent["store"])
                self.assertNotIn("previous_response_id",sent)
                self.assertEqual(sent["text"]["format"]["type"],"json_schema")
                self.assertTrue(sent["text"]["format"]["strict"])
                if sent["text"]["format"]["name"].endswith("Evaluation"):
                    self.assertNotIn("execution",json.loads(sent["input"]))

    def test_no_reference_solution_in_generator(self):
        client=mock()
        example(client=client)
        self.assertNotIn("Warm & Personal",client.open.sent[0]["input"])
        self.assertNotIn(S[TONE]["candidate_output"]["descriptions"][0]["description"],client.open.sent[1]["input"])

    def test_per_option_threshold_and_evidence(self):
        for key,val,metric in (("score",3,"theme"),("preserves_meaning",False,"meaning"),("matches_tone",False,"voices")):
            def change(role,out):
                if role=="ToneEvaluation":
                    out["options"][0][key]=val
            r=example(client=mock(change))
            self.assertEqual(r["status"],"FAIL")
            self.assertEqual(r["checks"][metric],"FAIL")
        def change(role,out):
            if role=="ToneEvaluation":
                out["distinct_voices"]=False
        self.assertEqual(example(client=mock(change))["checks"]["voices"],"FAIL")

    def test_bad_judge_join(self):
        def change(role,out):
            if role=="ToneEvaluation":
                out["options"][0]["option_id"]="99"
        self.assertEqual(example(client=mock(change))["status"],"FAIL")

    def test_failed_generation_blocks_judge(self):
        for field,value in (("request_id","stale"),("execution_id","stale"),("status","partial"),("status","failed")):
            def change(role,out):
                if role==TITLE:
                    out[field]=value
            r=example(client=mock(change))
            self.assertEqual(r["status"],"FAIL")
            self.assertEqual(len(r["calls"]),1)

    def test_refusal_invalid_and_incomplete(self):
        for result in ({"status":"incomplete"},{"status":"failed"},
                       {"status":"completed","output":[{"type":"message","content":[{"type":"refusal"}]}]},
                       {"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"oops"}]}]}):
            with self.assertRaises(CheckError):
                unpack(result)

    def test_api_errors_are_not_replays(self):
        def fail(*a,**kw):
            raise HTTPError(URL,429,"rate limit",None,None)
        r=example(client=Sol("mock",fail))
        self.assertEqual(r["status"],"ERROR")
        self.assertEqual(r["results"][TITLE]["status"],"failed")
        self.assertTrue(r["results"][TITLE]["error"]["retryable"])
        self.assertNotIn("evaluation",r)

    def test_edited_policy_is_read(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"temp.yaml"
            original=(DATA/"option_generation_policy.yaml").read_text()
            path.write_text(original.replace("subject: expression_tone, option_count: 3","subject: expression_tone, option_count: 4"))
            try:
                new=policy(path)
            except CheckError as exc:
                if "needs PyYAML" in str(exc):
                    self.skipTest("Optional parser not installed")
                raise
            self.assertEqual(run_case(TONE,C[TONE],new,S)["status"],"ERROR")

    def test_cli_and_reports(self):
        with tempfile.TemporaryDirectory() as d,redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()),patch.dict(os.environ,{"OPENAI_API_KEY":""}):
            self.assertEqual(main(["--live","--out",d]),2)
            self.assertEqual(main(["--out",d]),0)
            records=load(next(Path(d).glob("*/results.json")))
            self.assertEqual(records["summary"],{"LOCAL":14})
            self.assertEqual(records["api_calls"],0)
            self.assertIn("Fixture replay",next(Path(d).glob("*/report.html")).read_text())
            self.assertEqual(main(["--baseline","--stage",TONE,"--out",d]),1)


if __name__=="__main__":
    unittest.main()
