import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import weave_chat_capability_request_test_runner as runner


class WeaveCapabilityRequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _, cls.entry = runner.load_catalog(runner.FIXTURES / "weave_chat_capability_list.yaml")
        cls.cases = {case["id"]: case for case in runner.read_yaml(runner.FIXTURES / "suite.yaml")["cases"]}
        cls.args = SimpleNamespace(live=True, model="test-model", max_tokens=1024)

    def run_with_provider_response(self, case, response):
        with patch.object(runner, "claude_structured_output", return_value=response) as provider:
            result = runner.run_case(case, self.args, "System prompt", self.entry)
        provider.assert_called_once()
        return result

    def test_provider_response_preserves_weave_message_ids_and_catalog_route(self):
        case = self.cases["search-full-weave-message-contract"]
        payload = runner.prepare_case(case)
        response = runner.mock_response(case, self.entry, payload["runtime_metadata"])
        row = self.run_with_provider_response(case, response)
        self.assertEqual(row["status"], "pass")
        request = row["capability_request"]
        for key in runner.REQUEST_IDS:
            self.assertEqual(request[key], payload["weave_message"][key])
            self.assertTrue(row["identity_check"][key]["matches"])
        self.assertTrue(all(check["matches"] for check in row["route_check"].values()))
        self.assertEqual(request["context"]["weave_input"], case["weave_input"])
        self.assertEqual(row["user_response"], payload["runtime_metadata"]["user_response"])
        self.assertEqual(row["user_response"], request["context"]["user_response"])
        self.assertEqual(row["input_mapping"], {"search_brief": case["mock_brief"]})
        self.assertEqual(row["input_mapping"], request["capabilities"][0]["input_mapping"])

    def test_provider_result_requires_identity_route_context_and_mapping_fields(self):
        case = self.cases["search-full-weave-message-contract"]
        runtime = runner.prepare_case(case)["runtime_metadata"]
        for field in ("session_id", "operation_id", "weave_input", "user_response", "input_mapping", "search_brief"):
            with self.subTest(field=field):
                candidate = runner.build_candidate(self.entry, runtime, case["mock_brief"])
                parent = {
                    "session_id": candidate,
                    "operation_id": candidate["capabilities"][0],
                    "weave_input": candidate["context"],
                    "user_response": candidate["context"],
                    "input_mapping": candidate["capabilities"][0],
                    "search_brief": candidate["capabilities"][0]["input_mapping"],
                }[field]
                del parent[field]
                response = {
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": json.dumps({"capability_request": candidate})}],
                }
                result = self.run_with_provider_response(case, response)
                self.assertEqual((result["status"], result["phase"]), ("fail", "capability_request"))
                self.assertIn("is not valid under any", result["detail"])
                self.assertNotIn("capability_request", result)

    def test_provider_result_rejects_a_legacy_confidence_field(self):
        case = self.cases["search-explicit-existing-examples"]
        runtime = runner.prepare_case(case)["runtime_metadata"]
        for confidence in (None, 0.73):
            with self.subTest(confidence=confidence):
                response = runner.mock_response(
                    {**case, "mock_node_patch": {"confidence": confidence}}, self.entry, runtime,
                )
                row = self.run_with_provider_response(case, response)
                self.assertEqual((row["status"], row["phase"]), ("fail", "capability_request"))
                self.assertNotIn("capability_request", row)

    def test_success_defaults_weave_input_to_original_message(self):
        case = self.cases["search-explicit-existing-examples"]
        payload = runner.prepare_case(case)
        runtime = payload["runtime_metadata"]
        expected = {"message": payload["weave_message"]["message"]}
        self.assertEqual(runtime["weave_input"], expected)
        response = runner.mock_response(case, self.entry, runtime)
        result = self.run_with_provider_response(case, response)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["capability_request"]["context"]["weave_input"], expected)

        null_response = runner.mock_response(
            {**case, "mock_context_patch": {"weave_input": None}}, self.entry, runtime,
        )
        invalid = self.run_with_provider_response(case, null_response)
        self.assertEqual((invalid["status"], invalid["phase"]), ("fail", "capability_request"))

    def test_explicit_null_weave_input_is_preserved(self):
        case = {**self.cases["search-explicit-existing-examples"], "weave_input": None}
        runtime = runner.prepare_case(case)["runtime_metadata"]
        response = runner.mock_response(case, self.entry, runtime)
        result = self.run_with_provider_response(case, response)
        self.assertEqual(result["status"], "pass")
        self.assertIsNone(result["capability_request"]["context"]["weave_input"])

    def test_well_formed_search_is_a_false_positive_for_text_only_creator_intent(self):
        case = self.cases["no-search-weave-input-is-not-creator-intent"]
        runtime = runner.prepare_case(case)["runtime_metadata"]
        mocked = {**case, "mock_brief": "handmade paper lampshade photographs"}
        response = runner.mock_response(mocked, self.entry, runtime)
        result = self.run_with_provider_response(case, response)
        self.assertEqual((result["status"], result["phase"]), ("fail", "expectation"))
        self.assertIn("False positive", result["detail"])

    def test_reporting_preserves_input_without_a_capability_request(self):
        args = SimpleNamespace(live=False, model=None, max_tokens=1024)
        for case_id in ("no-search-text-only", "no-search-blank-weave-message",
                        "reject-invalid-weave-message-source", "reject-refusal"):
            with self.subTest(case=case_id):
                case = self.cases[case_id]
                row = runner.run_case(case, args, "System prompt", self.entry)
                self.assertEqual(row["status"], "pass")
                self.assertEqual(row["weave_input"], {"message": case["message"]})
                self.assertIsNone(row["input_mapping"])
                self.assertIsNone(row.get("capability_request"))
                if not case_id.startswith("reject-"):
                    self.assertEqual(row["user_response"], runner.prepare_case(case)["runtime_metadata"]["user_response"])
                if case_id.startswith("reject-"):
                    self.assertIn("rejected", row)


if __name__ == "__main__":
    unittest.main()
