import unittest
from argparse import Namespace
from unittest.mock import patch

import yaml

from evaluate import SUITE, build_report, evaluate_case
from run import PROMPTS


class EvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suite = yaml.safe_load(SUITE.read_text(encoding="utf-8"))
        cls.cases = {entry["id"]: entry for entry in cls.suite["cases"]}
        cls.args = Namespace(live=False, model=None, max_tokens=1024, prompt=PROMPTS["stage"])

    def evaluate(self, case_id):
        return evaluate_case(self.suite, self.cases[case_id], self.args, 1)

    def test_offline_suite_covers_every_declared_stage(self):
        rows = [self.evaluate(case_id) for case_id in self.cases]
        self.assertEqual({row["stage_id"] for row in rows}, set(self.suite["stages"]))
        for row in rows:
            with self.subTest(case_id=row["case_id"]):
                self.assertEqual(row["status"], "pass", row["issues"])

    def test_unsupported_fulfillment_gives_case_specific_improvement(self):
        case_id = "offering-asks-for-help"
        with patch("evaluate.receive_candidate", return_value=({"values": {"what_they_want_to_share": "Pottery cups"}}, "mock")):
            row = self.evaluate(case_id)
        self.assertEqual(row["status"], "fail")
        self.assertEqual(row["checks"]["value"], "fail")
        self.assertEqual(row["issues"][0]["category"], "unsupported_fulfillment")
        self.assertEqual(row["extracted_data"]["extraction_results"][0]["extracted_value"], "Pottery cups")
        report = build_report(self.args, [row], "suite-hash", "prompt-hash")
        self.assertEqual(report["summary"]["failed"], 1)
        self.assertEqual(report["improvements"][0]["suggestion"], self.cases[case_id]["improvement"])

    def test_semantic_grading_allows_paraphrases_and_flags_changed_meaning(self):
        case_id = "offering-tentative-workshop"
        for value, status in [
            ("Plans weekend ceramics classes for newcomers.", "pass"),
            ("Currently teaches weekend ceramics classes for newcomers.", "fail"),
        ]:
            with self.subTest(value=value), patch("evaluate.receive_candidate", return_value=(
                {"values": {"what_they_want_to_share": value}}, "mock",
            )):
                row = self.evaluate(case_id)
                self.assertEqual(row["status"], status)
                if status == "fail":
                    self.assertTrue(all(item["category"] == "changed_meaning" for item in row["issues"]))

    def test_model_result_and_adapter_errors_are_distinct(self):
        case_id = "offering-asks-for-help"
        with patch("evaluate.receive_candidate", return_value=({"values": {}}, "mock")):
            self.assertEqual(self.evaluate(case_id)["issues"][0]["category"], "response_schema")
        with patch("evaluate.finish_result", side_effect=ValueError("Invalid target row")):
            row = self.evaluate(case_id)
        self.assertEqual(row["checks"]["value"], "pass")
        self.assertEqual(row["issues"][0]["category"], "extracted_data")
        with patch("evaluate.receive_candidate", side_effect=ValueError("Claude connection failed")):
            live_args = Namespace(**(vars(self.args) | {"live": True, "model": "fixture-model"}))
            row = evaluate_case(self.suite, self.cases[case_id], live_args, 1)
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["issues"][0]["category"], "provider")

    def test_stale_selection_is_rejected_before_candidate_request(self):
        with patch("evaluate.receive_candidate") as receive:
            row = self.evaluate("style-stale-selection")
        receive.assert_not_called()
        self.assertEqual(row["input_rejection"], "invalid_selection")
        self.assertEqual(row["status"], "pass")


if __name__ == "__main__":
    unittest.main()
