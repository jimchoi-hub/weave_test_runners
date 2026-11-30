import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jsonschema.exceptions import ValidationError

import principle_evaluation_test_runner as runner
from claude import parse_response
from extraction import validate


class PrincipleEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.instruction, cls.catalog, cls.principles = runner.load_config(runner.INSTRUCTION, runner.PRINCIPLES)
        cls.fallback_score = cls.instruction["scoring"]["fallback_score"]
        cls.cases = runner.load_yaml(runner.SUITE)["cases"]

    def fixture_evaluation(self, case, request, targets, timestamp="2026-01-01T13:00:00Z"):
        mode = request["evaluation_target"]["type"]
        metadata = {**runner.evaluation_metadata(request, targets, self.instruction), "timestamp": timestamp}
        response, _ = runner.mock_response(case, mode, self.principles, self.fallback_score, metadata)
        return parse_response(response)

    def test_suite_covers_40_creator_types_and_all_principles(self):
        self.assertEqual(len(self.cases), 40)
        self.assertEqual(len({case["creator_type"] for case in self.cases}), 40)
        self.assertEqual({case["focus"] for case in self.cases}, set(self.principles))

    def test_reply_input_excludes_follow_up_and_exchange_includes_it(self):
        case = self.cases[0]
        reply, reply_targets = runner.prepare_request(runner.fixture_request(case, "weave_evaluation"), self.instruction)
        self.assertEqual([turn["role"] for turn in reply["messages"]], ["user", "weave"])
        self.assertEqual(reply_targets, [reply["messages"][1]])
        exchange, exchange_targets = runner.prepare_request(
            runner.fixture_request(case, "conversation_evaluation"), self.instruction,
        )
        self.assertEqual([turn["role"] for turn in exchange["messages"]], ["user", "weave", "user"])
        self.assertEqual(exchange_targets, exchange["messages"])

    def test_missing_follow_up_defers_conversation_evaluation(self):
        case = dict(self.cases[0])
        del case["follow_up"]
        with self.assertRaisesRegex(runner.EvaluationDeferred, "next creator response"):
            runner.prepare_request(runner.fixture_request(case, "conversation_evaluation"), self.instruction)

    def test_reply_can_be_evaluated_with_no_preceding_creator_message(self):
        case = dict(self.cases[0])
        del case["creator"]
        request, targets = runner.prepare_request(runner.fixture_request(case, "weave_evaluation"), self.instruction)
        self.assertEqual(request["messages"], targets)
        self.assertEqual([message["role"] for message in targets], ["weave"])

    def test_both_contracts_reject_legacy_metadata_and_require_timestamp(self):
        case = self.cases[0]
        for mode in runner.MODES:
            request, targets = runner.prepare_request(runner.fixture_request(case, mode), self.instruction)
            result = self.fixture_evaluation(case, request, targets)
            for field, value in (("principle_version", "1.0"), ("evaluated_at", result["timestamp"])):
                with self.subTest(mode=mode, field=field), self.assertRaisesRegex(ValidationError, "Additional properties"):
                    runner.validate_result_contract({**result, field: value}, mode, self.instruction)
            with self.subTest(mode=mode), self.assertRaisesRegex(ValidationError, "'timestamp' is a required property"):
                runner.validate_result_contract({key: value for key, value in result.items() if key != "timestamp"},
                                                mode, self.instruction)

    def test_jevai_adapter_receives_mode_and_returns_verified_contract(self):
        case = self.cases[0]
        args = SimpleNamespace(live=False)
        for mode in runner.MODES:
            with self.subTest(mode=mode):
                def adapter(request, catalog, instruction):
                    expected = instruction["evaluation_modes"][mode]
                    self.assertEqual(instruction["selected_instruction_id"], expected["instruction_id"])
                    self.assertEqual(request["evaluation_target"]["type"], mode)
                    request, targets = runner.prepare_request(request, instruction)
                    return self.fixture_evaluation(case, request, targets)

                result = runner.run_case(case, mode, self.instruction, self.catalog, self.principles, args, adapter)
                self.assertEqual((result["source"], result["status"]), ("jevai", "pass"))
                self.assertIn(self.instruction["evaluation_modes"][mode]["target_result_field"], result[mode])
                self.assertEqual(set(result[mode]["principle_evaluation"]), set(self.principles))
                self.assertTrue(all(type(score) in (int, float) for score in result[mode]["principle_evaluation"].values()))
                self.assertEqual(result["contract_validation"]["status"], "passed")
                self.assertEqual(result["contract_validation"]["schema_status"], "passed")
                self.assertEqual(result["contract_validation"]["request_match"], "passed")

    def test_jevai_contract_failure_identifies_missing_target(self):
        def adapter(request, catalog, instruction):
            return {"principle_evaluation": {}}

        row = runner.run_case(self.cases[0], "weave_evaluation", self.instruction, self.catalog,
                              self.principles, SimpleNamespace(live=False), adapter)
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["contract_validation"]["status"], "failed")
        self.assertNotIn("weave_evaluation", row)

    def test_full_contract_rejects_unsupported_conversation_role(self):
        case = self.cases[0]
        mode = "conversation_evaluation"
        request, targets = runner.prepare_request(runner.fixture_request(case, mode), self.instruction)
        result = self.fixture_evaluation(case, request, targets)
        invalid = [*targets[:2], {**targets[2], "role": "assistant"}]
        with self.assertRaises(ValidationError):
            runner.validate_result_contract({**result, "evaluated_messages": invalid}, mode, self.instruction)

    def test_ranking_keeps_all_six_and_orders_numeric_scores(self):
        scores = dict.fromkeys(self.principles, self.fallback_score)
        scores.update(support_safety=0, support_heart=0.85)
        statuses = dict.fromkeys(self.principles, "not_applicable")
        statuses.update(support_safety="scored", support_heart="scored")
        ranked = runner.ranked_scores(scores, self.catalog, statuses)
        self.assertEqual(ranked[0]["principle_id"], "support_heart")
        self.assertEqual(ranked[-1]["principle_id"], "support_safety")
        self.assertEqual([row["score"] for row in ranked], sorted((row["score"] for row in ranked), reverse=True))
        self.assertEqual(len(ranked), 6)

    def test_jevai_invalid_scores_fail_schema_before_request_match(self):
        case = self.cases[0]
        mode = "weave_evaluation"

        for invalid in (None, {"status": "scored", "score": 0.5}, 1.01, True, float("nan")):
            with self.subTest(invalid=invalid):
                def adapter(request, catalog, instruction):
                    request, targets = runner.prepare_request(request, instruction)
                    result = self.fixture_evaluation(case, request, targets)
                    result["principle_evaluation"]["support_becoming"] = invalid
                    return result

                row = runner.run_case(case, mode, self.instruction, self.catalog, self.principles,
                                      SimpleNamespace(live=False), adapter)
                self.assertEqual(row["contract_validation"]["schema_status"], "failed")
                self.assertEqual(row["contract_validation"]["request_match"], "not_checked")
                self.assertIn("principle_evaluation.support_becoming", row["detail"])

    def test_jevai_schema_can_pass_while_request_match_fails(self):
        case = self.cases[0]
        mode = "conversation_evaluation"

        def adapter(request, catalog, instruction):
            request, targets = runner.prepare_request(request, instruction)
            result = self.fixture_evaluation(case, request, targets)
            return {**result, "request_id": "another-request", "evaluated_messages": targets[:2]}

        row = runner.run_case(case, mode, self.instruction, self.catalog, self.principles,
                              SimpleNamespace(live=False), adapter)
        self.assertEqual(row["contract_validation"]["schema_status"], "passed")
        self.assertEqual(row["contract_validation"]["request_match"], "failed")
        self.assertIn("request_id, evaluated_messages", row["detail"])

    def test_mock_validates_request_match_and_rejects_invalid_timestamps(self):
        mode = "weave_evaluation"
        row = runner.run_case(self.cases[0], mode, self.instruction, self.catalog, self.principles,
                              SimpleNamespace(live=False), None)
        self.assertEqual(row["contract_validation"]["request_match"], "passed")
        result = row[mode]
        with self.assertRaises(ValidationError):
            runner.validate_result_contract({**result, "timestamp": "2026-02-30T13:00:00Z"}, mode, self.instruction)
        message = {**result["evaluated_message"], "timestamp": "2026-01-01T12:00:00"}
        with self.assertRaises(ValidationError):
            runner.validate_result_contract({**result, "evaluated_message": message}, mode, self.instruction)

    def test_claude_returns_the_full_evaluation_and_cannot_override_runtime_values(self):
        case = self.cases[0]
        args = SimpleNamespace(live=True, model="fixture-model", max_tokens=1024)
        for mode in runner.MODES:
            for mismatched_field in (None, "user_id", "timestamp"):
                with self.subTest(mode=mode, mismatched_field=mismatched_field):
                    result = None

                    def respond(body):
                        nonlocal result
                        payload = json.loads(body["messages"][0]["content"])
                        request, targets = runner.prepare_request(payload["principle_evaluation_request"], self.instruction)
                        result = self.fixture_evaluation(case, request, targets, payload["runtime_metadata"]["timestamp"])
                        if mismatched_field is not None:
                            result[mismatched_field] = "2099-01-01T00:00:00Z" if mismatched_field == "timestamp" else "wrong-user"
                        schema = body["output_config"]["format"]["schema"]
                        self.assertEqual(set(schema["required"]), set(result))
                        self.assertEqual(list(schema["properties"])[-2:], ["principle_evaluation", "timestamp"])
                        validate(result, schema)
                        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(result)}]}

                    with patch.object(runner, "claude_structured_output", side_effect=respond):
                        row = runner.run_case(case, mode, self.instruction, self.catalog, self.principles, args, None)
                    self.assertEqual(row["contract_validation"]["schema_status"], "passed")
                    if mismatched_field is None:
                        self.assertEqual((row["status"], row[mode]), ("pass", result))
                        self.assertEqual(list(row[mode])[-2:], ["principle_evaluation", "timestamp"])
                        scores = row[mode]["principle_evaluation"]
                        self.assertEqual(list(scores), sorted(self.principles, key=scores.get, reverse=True))
                    else:
                        self.assertEqual(row["contract_validation"]["request_match"], "failed")
                        self.assertIn(mismatched_field, row["detail"])

    def test_provider_schema_supports_nullable_and_nested_message_content(self):
        case = dict(self.cases[0], follow_up=None)
        mode = "conversation_evaluation"
        request = runner.fixture_request(case, mode)
        for message in request["messages"]:
            message["conversation_id"] = None
        request["messages"][1]["content"]["attachments"] = [{"caption": "A crop", "position": [1, "left"]}]
        request, targets = runner.prepare_request(request, self.instruction)
        result = self.fixture_evaluation(case, request, targets)
        validate(result, runner.provider_schema(mode, self.instruction, targets))
        runner.validate_result_contract(result, mode, self.instruction)

    def test_equal_scores_fail_only_when_pair_expects_a_change(self):
        case = next(case for case in self.cases if case["id"] == "chef-preserve-house-voice")
        score = {"principle_evaluation": {"support_heart": 0.70}}
        rows = [{"mode": mode, mode: score} for mode in runner.MODES]
        self.assertEqual(runner.compare_modes(case, rows)["status"], "fail")
        unchanged = runner.compare_modes({**case, "expected_change": None}, rows)
        self.assertTrue(unchanged["same_score_map"])
        self.assertNotIn("status", unchanged)

    def test_follow_up_controls_hold_reply_evidence_constant_and_check_each_direction(self):
        path = runner.SUITE.with_name("follow-up-controls.yaml")
        cases = runner.load_yaml(path)["cases"]
        args = SimpleNamespace(live=False)
        reply_inputs = []
        for case in cases:
            with self.subTest(case=case["id"]):
                rows = [runner.run_case(case, mode, self.instruction, self.catalog, self.principles, args, None)
                        for mode in runner.MODES]
                reply, exchange = rows
                self.assertEqual((reply["status"], exchange["status"]), ("pass", "pass"))
                self.assertEqual(reply["input_messages"], exchange["input_messages"][:2])
                self.assertNotIn(case["id"], reply["input_messages"][0]["conversation_id"])
                reply_inputs.append([message["content"] for message in reply["input_messages"]])

                comparison = runner.compare_modes(case, rows)
                self.assertEqual(comparison["status"], "pass")
                exchange["conversation_evaluation"]["principle_evaluation"][case["focus"]] = comparison["weave_score"]
                self.assertEqual(runner.compare_modes(case, rows)["status"],
                                 "pass" if case["expected_change"] == "stable" else "fail")
                if case["expected_change"] in ("higher", "lower"):
                    offset = 0.01 if case["expected_change"] == "higher" else -0.01
                    exchange["conversation_evaluation"]["principle_evaluation"][case["focus"]] += offset
                    self.assertEqual(runner.compare_modes(case, rows)["status"], "fail")
        self.assertEqual(reply_inputs, [reply_inputs[0]] * len(cases))

    def test_stable_comparison_allows_small_variation(self):
        case = {"id": "stable", "focus": "support_experiment", "expected_change": "stable"}
        reply = {"principle_evaluation": {"support_experiment": 0.7}}
        for actual, expected in ((0.8, "pass"), (0.81, "fail"), (0.59, "fail")):
            with self.subTest(actual=actual):
                conversation = {"principle_evaluation": {"support_experiment": actual}}
                rows = [{"mode": mode, mode: result} for mode, result in zip(runner.MODES, (reply, conversation))]
                self.assertEqual(runner.compare_modes(case, rows)["status"], expected)


if __name__ == "__main__":
    unittest.main()
