import json
import unittest
from argparse import Namespace
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jsonschema.exceptions import ValidationError

from extraction import validate
from run import ROOT, load_json, run_case
from stage_extraction_test_runner_2 import SCHEMA, finish_stage_handoff, main


class NullableStageExtractionTests(unittest.TestCase):
    def setUp(self):
        self.case = load_json(ROOT / "cases" / "creator-offering.json")
        self.args = Namespace(prompt=None, model="fixture-model", max_tokens=1024, live=False)

    def run_fixture(self):
        return run_case("stage", self.case, self.args, finalize=finish_stage_handoff)

    def test_default_suite_reports_schema_and_identity_for_every_handoff(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "stage-report.json"
            with patch("sys.argv", ["stage_extraction_test_runner_2", "--report", str(path)]), redirect_stdout(StringIO()):
                self.assertEqual(main(), 0)
            report = load_json(path)

        summary = report["summary"]
        self.assertEqual(summary["passed"], 40)
        self.assertEqual(sorted(summary["cases_by_stage"].values()), [4] * 10)
        for stage in summary["cases_by_stage"]:
            with self.subTest(stage=stage):
                scenarios = Counter(row["scenario"] for row in report["results"] if row["stage_id"] == stage)
                if stage in {"opening", "completion"}:
                    self.assertEqual(scenarios, {"routing": 4})
                else:
                    self.assertEqual(scenarios, {"fulfilled": 1, "unfulfilled": 1, "partial": 1, "missing": 1})
        handoffs = [row for row in report["results"] if "extracted_data" in row]
        self.assertEqual(len(handoffs), 28)
        for row in handoffs:
            with self.subTest(case_id=row["case_id"]):
                self.assertEqual(row["checks"]["response_schema"], "pass")
                self.assertEqual(row["checks"]["extracted_data_schema"], "pass")
                self.assertEqual(row["identity_check"], {"session_id": True, "user_id": True})
                result = row["extracted_data"]
                target, = result["extraction_results"]
                self.assertEqual(set(target), {"target_id", "extracted_value", "target_satisfied"})
                self.assertEqual(result["definition"]["version"], "1")
                self.assertEqual(result["capability_requests"], [{
                    "capability_id": None, "extracted_value": None, "confidence": None,
                }])
                self.assertIs(target["target_satisfied"], row["scenario"] == "fulfilled")
                self.assertEqual(result["missing_targets"], [
                    target["target_id"] for target in result["extraction_results"]
                    if target["target_satisfied"] is False
                ])
                for key in ("session_id", "user_id"):
                    self.assertEqual(row["extracted_data"][key], row["interaction_result"][key])

    def test_show_details_prints_a_handoff_and_a_bypassed_interaction(self):
        argv = [
            "stage_extraction_test_runner_2", "--show-details",
            "--case", "opening-begin-bypasses-extraction", "--case", "offering-current-product",
        ]
        stdout = StringIO()
        with patch("sys.argv", argv), redirect_stdout(stdout):
            self.assertEqual(main(), 0)

        output = stdout.getvalue()
        bypass, handoff = [json.JSONDecoder().raw_decode("{" + block)[0] for block in output.split("\n{")[1:]]
        self.assertEqual(bypass["interaction_result"]["user_input"]["action"], "begin")
        self.assertEqual(bypass["scenario"], "routing")
        self.assertIsNone(bypass["extracted_data"])
        self.assertEqual(bypass["input_rejection"], "outside_extraction")
        self.assertEqual(bypass["checks"]["extracted_data_schema"], "not_run")

        self.assertIn("baskets", handoff["interaction_result"]["user_input"]["text_input"])
        self.assertEqual(handoff["scenario"], "fulfilled")
        validate(handoff["extracted_data"], load_json(SCHEMA))
        self.assertEqual(handoff["checks"]["extracted_data_schema"], "pass")
        self.assertEqual(handoff["identity_check"], {"session_id": True, "user_id": True})
        self.assertIn("ExtractedData schema · 1 passed · 0 failed · 1 not run", output)

    def test_show_extracted_data_prints_only_handoff_objects(self):
        argv = [
            "stage_extraction_test_runner_2", "--show-extracted-data",
            "--case", "opening-begin-bypasses-extraction", "--case", "offering-current-product",
        ]
        stdout = StringIO()
        with patch("sys.argv", argv), redirect_stdout(stdout):
            self.assertEqual(main(), 0)

        result, = json.loads(stdout.getvalue())
        validate(result, load_json(SCHEMA))
        self.assertEqual(result["stage_id"], "what_they_want_to_share")

    def test_show_details_prints_the_supplied_single_interaction(self):
        argv = [
            "stage_extraction_test_runner_2", "--show-details", "--input",
            str(ROOT / "cases" / "creator-offering.json"),
        ]
        stdout = StringIO()
        with patch("sys.argv", argv), redirect_stdout(stdout):
            self.assertEqual(main(), 0)

        details = json.loads(stdout.getvalue())
        self.assertEqual(details["interaction_result"], self.case["interaction_result"])
        self.assertEqual(details["extracted_data"], self.run_fixture())
        self.assertEqual(details["checks"]["extracted_data_schema"], "pass")
        self.assertEqual(details["identity_check"], {"session_id": True, "user_id": True})

    def test_nullable_definition_uses_the_resolved_input_revision(self):
        for version, expected in ((None, None), (1.3, "1.3"), (2.0, "2.0"), (2, "2"), ("v1.3", "v1.3")):
            with self.subTest(version=version):
                self.case["target_data"]["definition"] = {"id": None, "version": version}
                result = self.run_fixture()
                self.assertEqual(result["definition"], {"id": None, "version": expected})
                self.assertIs(type(result["definition"]["version"]), type(expected))

    def test_nullable_fields_do_not_make_interaction_ids_nullable(self):
        result = self.run_fixture()
        result.update(
            stage_id=None,
            missing_targets=None,
            extraction_results=[dict.fromkeys(("target_id", "extracted_value", "target_satisfied"))],
        )
        schema = load_json(SCHEMA)
        validate(result, schema)
        for key in ("session_id", "user_id"):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                validate({**result, key: None}, schema)

    def test_live_candidate_schema_excludes_handoff_metadata(self):
        self.args.live = True
        candidate = self.case["mock_response"]
        provider_response = {
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": json.dumps(candidate)}],
        }
        with patch("run.claude_structured_output", return_value=provider_response) as provider:
            result = self.run_fixture()
        request = provider.call_args.args[0]
        self.assertEqual(request["output_config"]["format"]["schema"]["required"], ["values"])
        payload = json.loads(request["messages"][0]["content"])
        self.assertEqual(payload["target_data"]["targets"][0]["description"],
                         self.case["target_data"]["targets"][0]["description"])
        for key in ("session_id", "user_id"):
            self.assertEqual(result[key], self.case["interaction_result"][key])
            self.assertNotIn(result[key], request["messages"][0]["content"])


if __name__ == "__main__":
    unittest.main()
