from collections import Counter
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from jsonschema.exceptions import ValidationError

import weave_presence_generation_test_runner as runner


class WeavePresenceGenerationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = runner.load_config()
        cls.cases = {case["id"]: case for case in runner.suite_cases(cls.config, runner.load_yaml(runner.FIXTURES / "suite.yaml"))}

    def prepare(self, case_id):
        case = self.cases[case_id]
        payload = runner.prepare_payload(self.config, *runner.fixture_inputs(case))
        eligible = runner.eligible_actions(self.config, case, payload)
        return case, payload, eligible, runner.mock_result(self.config, case, payload, eligible)

    def test_matrix_covers_all_ordered_priority_lists(self):
        matrix = [tuple(case["principle_priorities"]) for case in self.cases.values() if case["group"] == "matrix"]
        self.assertEqual(Counter(map(len, matrix)), {1: 6, 2: 30, 3: 120, 4: 360, 5: 720})
        self.assertEqual(len(set(matrix)), 1236)
        self.assertEqual(len(set(map(frozenset, matrix))), 62)
        self.assertTrue(all(len(set(priorities)) == len(priorities) for priorities in matrix))
        self.assertEqual({principle for priorities in matrix for principle in priorities}, set(self.config.principles))

    def test_permuting_priorities_also_permutes_their_guidance(self):
        _, first, _, first_result = self.prepare("matrix-heart-experiment")
        _, second, _, second_result = self.prepare("matrix-experiment-heart")
        self.assertEqual(first["principle_guidance"]["guidance"], second["principle_guidance"]["guidance"][::-1])
        self.assertEqual(first_result["presence"]["presence_id"], ["speak_with_empathy", "match_creator_pace"])
        self.assertEqual(second_result["presence"]["presence_id"], ["match_creator_pace", "speak_with_empathy"])

    def test_input_trims_later_messages_and_accepts_nullable_fields(self):
        guidance, metadata = runner.fixture_inputs(self.cases["turn-boundary"])
        self.assertEqual(len(guidance["current_conversation"]), 4)
        guidance["current_conversation"][0]["session_id"] = None
        guidance["current_conversation"][0]["role"] = None
        guidance["current_conversation"][0]["content"] = None
        payload = runner.prepare_payload(self.config, guidance, metadata)
        view = payload["principle_guidance"]
        self.assertEqual(len(view["current_conversation"]), 3)
        self.assertEqual(view["current_conversation"][-1]["message_id"], view["message_id"])
        self.assertNotIn("chartreuse glacier", json.dumps(payload))

    def test_reject_missing_or_duplicate_target(self):
        guidance, metadata = runner.fixture_inputs(self.cases["matrix-heart"])
        for messages in ([], guidance["current_conversation"] * 2):
            with self.subTest(messages=messages), self.assertRaises((ValidationError, ValueError)):
                runner.prepare_payload(self.config, {**guidance, "current_conversation": messages}, metadata)

    def test_reject_misaligned_priority_and_guidance_lengths(self):
        guidance, metadata = runner.fixture_inputs(self.cases["matrix-heart"])
        guidance["interaction_guidance"]["guidance"].append("An extra instruction.")
        with self.assertRaisesRegex(ValueError, "one nonblank guidance"):
            runner.prepare_payload(self.config, guidance, metadata)

    def test_schema_rejects_wrong_output_shapes(self):
        _, _, _, result = self.prepare("matrix-heart")
        cases = (
            ({"presence_id": []}, {}),
            ({"presence_id": ["speak_with_empathy"] * 2}, {}),
            ({"presence_id": list(self.config.actions)[:6]}, {}),
            ({"presence_id": "speak_with_empathy"}, {}),
            ({"presence_id": [1]}, {}),
            ({"guidance": ["One clause"]}, {}),
            ({"guidance": ""}, {}),
            ({"extra": True}, {}),
            ({}, {"session_id": None}),
            ({}, {"extra": True}),
        )
        for presence_patch, root_patch in cases:
            with self.subTest(presence_patch=presence_patch, root_patch=root_patch):
                candidate = {**result, **root_patch, "presence": {**result["presence"], **presence_patch}}
                self.assertFalse(self.config.output_validator.is_valid(candidate))
        for field in ("request_id", "user_id", "session_id", "presence"):
            with self.subTest(missing_field=field):
                self.assertFalse(self.config.output_validator.is_valid({key: value for key, value in result.items() if key != field}))
        for field in ("presence_id", "guidance"):
            with self.subTest(missing_presence_field=field):
                candidate = deepcopy(result)
                del candidate["presence"][field]
                self.assertFalse(self.config.output_validator.is_valid(candidate))

    def test_reject_swapped_order_unknown_id_and_wrong_request_id(self):
        case, payload, eligible, result = self.prepare("matrix-heart-experiment")
        variants = (
            ({**result, "request_id": "other"}, "request_id differs"),
            ({**result, "presence": {**result["presence"], "presence_id": ["invented_id"]}}, "unknown"),
            ({**result, "presence": {**result["presence"], "presence_id": ["ask_focused_question"]}}, "ineligible"),
            ({**result, "presence": {**result["presence"], "presence_id": result["presence"]["presence_id"][::-1]}}, "highest eligible priority"),
        )
        for candidate, detail in variants:
            with self.subTest(detail=detail), self.assertRaisesRegex(ValueError, detail):
                runner.validate_result(self.config, case, payload, candidate, eligible)

    def test_both_search_branches_and_shared_slot(self):
        for case_id, expected in (("search-available", "verify_with_reliable_sources"), ("search-unavailable", "explain_verification_gap")):
            with self.subTest(case=case_id):
                case, payload, eligible, result = self.prepare(case_id)
                ids = result["presence"]["presence_id"]
                self.assertEqual(ids[-1], expected)
                self.assertEqual([action_id for action_id, aligned in eligible.items() if not aligned], [expected])
                result["presence"]["presence_id"] = ids[:-1]
                with self.assertRaisesRegex(ValueError, "Append eligible shared"):
                    runner.validate_result(self.config, case, payload, result, eligible)

    def test_five_action_limit_with_seven_eligible(self):
        case, payload, eligible, result = self.prepare("five-action-cap")
        self.assertEqual(len(eligible), 7)
        self.assertEqual(len(result["presence"]["presence_id"]), 5)
        runner.validate_result(self.config, case, payload, result, eligible)

    def test_reject_long_guidance_and_copied_task_steps(self):
        case, payload, eligible, result = self.prepare("matrix-heart-experiment")
        long_guidance = (
            "Respond warmly to the creator's move from making bowls for neighbors to hand-thrown mugs, "
            "and to their wish to give people something useful that feels like a little company. "
            "Offer exactly one short profile line for the mugs."
        )
        copied_guidance = " ".join(payload["principle_guidance"]["guidance"])
        for text, detail in ((long_guidance, "exceeds 35 words"), (copied_guidance, "repeats a complete PrincipleGuidance")):
            with self.subTest(detail=detail), self.assertRaisesRegex(ValueError, detail):
                result["presence"]["guidance"] = text
                runner.validate_result(self.config, case, payload, result, eligible)

    def test_accept_brief_delivery_guidance_for_layout(self):
        case, payload, eligible, result = self.prepare("workshop-layout-delivery")
        self.assertEqual(result["presence"]["presence_id"], ["match_creator_pace", "speak_with_empathy"])
        runner.validate_result(self.config, case, payload, result, eligible)

    def test_live_adapter_keeps_oracle_out_of_provider_request(self):
        case, payload, _, result = self.prepare("material-missing")
        response = {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(result)}]}
        with patch.object(runner, "claude_structured_output", return_value=response) as provider:
            row = runner.run_case(self.config, case, live=True)
        self.assertEqual(row["status"], "pass")
        body = provider.call_args.args[0]
        self.assertEqual(json.loads(body["messages"][0]["content"]), payload)
        self.assertEqual(body["model"], "claude-fable-5-2")
        self.assertNotIn("signals", json.dumps(body["messages"]))
        provider_schema = body["output_config"]["format"]["schema"]
        self.assertEqual(provider_schema["properties"]["presence"]["properties"]["presence_id"]["items"]["enum"], list(self.config.actions))

    def test_openai_model_override_uses_openai_structured_outputs(self):
        case, payload, _, result = self.prepare("matrix-heart-experiment")
        response = {"status": "completed", "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(result)}]},
        ]}
        with patch.object(runner, "openai_structured_output", return_value=response) as provider:
            row = runner.run_case(self.config, case, live=True, model="gpt-6.2-astra")
        self.assertEqual((row["source"], row["status"]), ("openai", "pass"))
        body = provider.call_args.args[0]
        self.assertEqual(body["model"], "gpt-6.2-astra")
        self.assertEqual(json.loads(body["input"]), payload)
        self.assertTrue(body["text"]["format"]["strict"])
        self.assertEqual(body["text"]["format"]["schema"], self.config.wire_schema)

    def test_openai_incomplete_output_reports_token_limit(self):
        case, _, _, _ = self.prepare("matrix-heart-experiment")
        response = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
        with patch.object(runner, "openai_structured_output", return_value=response):
            row = runner.run_case(self.config, case, live=True, model="gpt-6.2-astra")
        self.assertEqual((row["status"], row["phase"]), ("fail", "structured_output"))
        self.assertIn("max_output_tokens", row["detail"])


if __name__ == "__main__":
    unittest.main()
