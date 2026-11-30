from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

import chat_data_extraction_test_runner as runner


class ChatExtractionRejectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        catalog, cls.routes = runner.load_catalog(runner.FIXTURES / "chat_capability_list.yaml")
        cls.capability_list = {key: catalog["identity"][key] for key in ("id", "version")}
        cls.contract = runner.load_chat_contract()
        cls.schema = runner.response_schema(cls.contract, cls.routes)
        suite = yaml.safe_load((runner.FIXTURES / "suite.yaml").read_text(encoding="utf-8"))
        cls.cases = {case["id"]: case for case in suite["cases"]}
        cls.args = SimpleNamespace(live=True, model="test-model", max_tokens=1024)

    def run_with_provider_response(self, case, response):
        with patch.object(runner, "claude_structured_output", return_value=response) as provider:
            row = runner.run_case(
                case, self.args, "System prompt", self.schema, self.contract, self.routes,
                capability_list=self.capability_list,
            )
        provider.assert_called_once()
        return row

    def test_valid_candidate_for_each_route_is_a_false_positive_on_a_no_request_case(self):
        near_misses = [
            ("generate-quoted-brief", ("image_generation", "generate"), "Ink drawing of a cello."),
            ("regenerate-question-with-verified-reference", ("image_generation", "regenerate"), None),
            ("search-text-only-with-visual-subject", ("image_search", "image_search"), "Debossed kraft lettering."),
        ]
        for case_id, route, argument in near_misses:
            with self.subTest(case=case_id):
                case = self.cases[case_id]
                _, base, _ = runner.prepare_case(case, self.capability_list)
                response = runner.mock_response(
                    {**case, "mock_route": route, "mock_text": argument}, base, self.routes,
                )
                result = self.run_with_provider_response(case, response)
                self.assertEqual(result["kind"], "no-request")
                self.assertEqual(result["status"], "fail")
                self.assertEqual(result["phase"], "expectation")
                self.assertIn("False positive", result["detail"])
                self.assertIn("/".join(route), result["detail"])

    def test_verified_reference_for_another_user_cannot_enrich_a_regeneration_request(self):
        case = self.cases["regenerate-cross-user"]
        payload, base, reference = runner.prepare_case(case, self.capability_list)
        self.assertIsNone(reference)
        self.assertIsNone(payload["runtime_metadata"]["referenced_image_generation"])
        response = runner.mock_response(
            {**case, "mock_route": ("image_generation", "regenerate"), "mock_text": None}, base, self.routes,
        )
        result = self.run_with_provider_response(case, response)
        self.assertEqual((result["status"], result["phase"]), ("fail", "extracted_data"))
        self.assertIn("Missing verified referenced_image_generation", result["detail"])
        self.assertNotIn("extracted_data", result)

    def test_no_request_requires_a_complete_empty_envelope(self):
        case = self.cases["search-text-only-with-visual-subject"]
        _, base, _ = runner.prepare_case(case, self.capability_list)
        valid = runner.mock_response(case, base, self.routes)
        row = self.run_with_provider_response(case, valid)
        self.assertEqual(row["status"], "pass")
        self.assertEqual(row["extracted_data"], {
            "stage_id": None,
            "session_id": "session_chat_fixture",
            "user_id": "user_chat_fixture",
            "definition": {"id": None, "version": None},
            "capability_list": {"id": "chat_capability_list", "version": "1.0"},
            "extraction_results": [{
                "target_id": None, "description": None, "extracted_value": None, "target_satisfied": None,
            }],
            "missing_targets": None,
            "capability_requests": [],
        })

        refused = {**valid, "stop_reason": "refusal"}
        row = self.run_with_provider_response(case, refused)
        self.assertEqual((row["status"], row["phase"]), ("fail", "structured_response"))

        wrong_shape = runner.mock_response(
            {**case, "mock_patch": {"capability_requests": None}}, base, self.routes,
        )
        row = self.run_with_provider_response(case, wrong_shape)
        self.assertEqual((row["status"], row["phase"]), ("fail", "extracted_data"))
        self.assertIn("is not of type 'array'", row["detail"])
        self.assertNotIn("extracted_data", row)

    def test_provider_confidence_is_preserved_with_identical_interaction_ids(self):
        case = self.cases["generate-full-verified-interaction"]
        payload, base, _ = runner.prepare_case(case, self.capability_list)
        for confidence in (0.0, 0.73, 1.0):
            with self.subTest(confidence=confidence):
                response = runner.mock_response({**case, "mock_confidence": confidence}, base, self.routes)
                row = self.run_with_provider_response(case, response)
                self.assertEqual(row["status"], "pass")
                result = row["extracted_data"]
                self.assertEqual(result["capability_list"], {"id": "chat_capability_list", "version": "1.0"})
                self.assertEqual(result["capability_requests"][0]["confidence"], confidence)
                for key in ("user_id", "session_id"):
                    self.assertEqual(result[key], payload["interaction_result"][key])
                    self.assertTrue(row["identity_check"][key]["matches"])

    def test_id_tampering_fails_even_for_an_empty_capability_list(self):
        case = self.cases["search-text-only-with-visual-subject"]
        _, base, _ = runner.prepare_case(case, self.capability_list)
        for key in ("user_id", "session_id"):
            with self.subTest(key=key):
                response = runner.mock_response(
                    {**case, "mock_patch": {key: "different"}}, base, self.routes,
                )
                row = self.run_with_provider_response(case, response)
                self.assertEqual((row["status"], row["phase"]), ("fail", "extracted_data"))
                self.assertFalse(row["identity_check"][key]["matches"])
                self.assertNotIn("extracted_data", row)


if __name__ == "__main__":
    unittest.main()
