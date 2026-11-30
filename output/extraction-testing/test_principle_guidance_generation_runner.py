import json
import unittest
from argparse import Namespace
from unittest.mock import patch

import principle_guidance_generation_test_runner as runner
from extraction import validate


class PrincipleGuidanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.instruction, cls.catalog, cls.guidance, cls.wire_schema = runner.load_config(
            runner.ROOT.parent / "principle_guidance_instruction.yaml",
            runner.FIXTURES / "weave_interaction_principles.yaml",
        )
        cls.suite = runner.load_yaml(runner.FIXTURES / "suite.yaml")
        cls.cases = {case["id"]: case for case in cls.suite["cases"]}

    def run_provider_case(self, case_id, mutate=None):
        case = self.cases[case_id]

        def respond(body):
            payload = json.loads(body["messages"][0]["content"])
            self.assertEqual(set(payload["runtime_metadata"]), {"timestamp"})
            candidate = runner.mock_candidate(case, payload["principle_guidance_request"], payload["runtime_metadata"])
            validate(candidate, body["output_config"]["format"]["schema"])
            if mutate is not None:
                mutate(candidate)
            return {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(candidate)}]}

        args = Namespace(live=True, model="fixture-model", max_tokens=1024)
        with patch.object(runner, "claude_structured_output", side_effect=respond) as provider:
            result = runner.run_case(case, self.suite["history"], args, self.instruction, self.catalog,
                                     self.guidance, self.wire_schema)
        provider.assert_called_once()
        return result

    def test_structured_response_is_the_accepted_principle_guidance(self):
        for case_id, count in (("allow-one-priority", 1), ("allow-five-priorities", 5)):
            with self.subTest(case=case_id):
                row = self.run_provider_case(case_id)
                self.assertEqual((row["source"], row["status"], row["schema_check"]), ("claude", "pass", "passed"))
                self.assertEqual(set(row["identity_check"]), set(runner.REQUEST_IDS))
                self.assertTrue(all(check["matches"] for check in row["identity_check"].values()))
                self.assertEqual(row["principle_guidance"], row["candidate"])
                self.assertEqual(set(row["principle_guidance"]),
                                 {*runner.REQUEST_IDS, "interaction_guidance", "timestamp"})
                interaction = row["principle_guidance"]["interaction_guidance"]
                self.assertEqual(len(interaction["principle_priorities"]), count)
                for key, statement in zip(interaction["principle_priorities"], interaction["guidance"], strict=True):
                    self.assertIn(key, self.guidance)
                    self.assertNotIn(statement, self.guidance[key])
                self.assertEqual(set(interaction), {"principle_priorities", "guidance"})

    def test_provider_cannot_change_any_request_id(self):
        for key in runner.REQUEST_IDS:
            with self.subTest(key=key):
                row = self.run_provider_case("allow-one-priority", lambda candidate: candidate.update({key: "wrong-id"}))
                self.assertEqual((row["status"], row["schema_check"]), ("fail", "passed"))
                self.assertFalse(row["identity_check"][key]["matches"])
                self.assertIn(key, row["detail"])
                self.assertNotIn("principle_guidance", row)

    def test_provider_cannot_add_legacy_fields_or_change_the_timestamp(self):
        for field, value in (("generated_at", "2026-01-01T00:00:00Z"), ("principle_version", "1.0")):
            with self.subTest(field=field):
                row = self.run_provider_case("allow-one-priority", lambda candidate: candidate.update({field: value}))
                self.assertEqual((row["status"], row["schema_check"]), ("fail", "failed"))
                self.assertIn(f"'{field}' was unexpected", row["detail"])

        row = self.run_provider_case("allow-one-priority", lambda candidate: candidate.update(timestamp="2026-01-01T00:00:00Z"))
        self.assertEqual((row["status"], row["schema_check"]), ("fail", "passed"))
        self.assertIn("supplied values for timestamp", row["detail"])

    def test_guidance_requires_ordered_plain_strings(self):
        def combine(candidate):
            interaction = candidate["interaction_guidance"]
            interaction["guidance"] = "\n".join(interaction["guidance"])

        def wrap_statements(candidate):
            interaction = candidate["interaction_guidance"]
            interaction["guidance"] = [
                {"principle_id": key, "statement": statement}
                for key, statement in zip(interaction["principle_priorities"], interaction["guidance"], strict=True)
            ]

        def swap_statements(candidate):
            candidate["interaction_guidance"]["guidance"].reverse()

        for mutation, error in ((combine, "is not of type 'array'"), (wrap_statements, "is not of type 'string'"),
                                (swap_statements, "Guidance for support_heart must mention a current-turn detail")):
            with self.subTest(mutation=mutation.__name__):
                row = self.run_provider_case("allow-two-priorities", mutation)
                self.assertEqual(row["status"], "fail")
                self.assertIn(error, row["detail"])

    def test_support_heart_guidance_depends_on_the_creator_message(self):
        landing_page = self.run_provider_case("prefer-comparable-conversation-outcome")
        workshop = self.run_provider_case("sustain-a-ceiling-score")
        for row in (landing_page, workshop):
            self.assertEqual(row["status"], "pass")
            self.assertEqual(row["target_message"]["message_id"], row["id"])

        page_guidance = landing_page["principle_guidance"]["interaction_guidance"]["guidance"][0]
        def reuse_page_guidance(candidate):
            candidate["interaction_guidance"]["guidance"][0] = page_guidance

        row = self.run_provider_case("sustain-a-ceiling-score", reuse_page_guidance)
        self.assertEqual((row["status"], row["schema_check"], row["phase"]), ("fail", "passed", "expectation"))
        self.assertIn("Guidance for support_heart must mention a current-turn detail", row["detail"])

    def test_generic_paraphrase_fails_a_context_check(self):
        def remove_context(candidate):
            candidate["interaction_guidance"]["guidance"][0] = "Protect what matters most as you suggest the next step."

        row = self.run_provider_case("sustain-a-ceiling-score", remove_context)
        self.assertEqual((row["status"], row["schema_check"], row["phase"]), ("fail", "passed", "expectation"))

    def test_guidance_uses_the_latest_correction(self):
        case_id = "use-latest-creator-correction"
        row = self.run_provider_case(case_id)
        self.assertEqual(row["status"], "pass")
        self.assertIn("matte", row["target_message"]["content"]["message"])

        def use_earlier_preference(candidate):
            candidate["interaction_guidance"]["guidance"][0] = "Preserve the glossy look the creator wants for the packaging."

        row = self.run_provider_case(case_id, use_earlier_preference)
        self.assertEqual((row["status"], row["schema_check"], row["phase"]), ("fail", "passed", "expectation"))
        self.assertIn("Guidance for support_heart must mention a current-turn detail", row["detail"])

    def test_provider_reasoning_is_rejected_by_the_contract(self):
        def add_reasoning(candidate):
            candidate["interaction_guidance"]["reasoning"] = [
                {"principle_id": "support_experiment", "rationale": "The request is for a reversible step."},
            ]

        row = self.run_provider_case("allow-one-priority", add_reasoning)
        self.assertEqual((row["status"], row["schema_check"]), ("fail", "failed"))
        self.assertIn("'reasoning' was unexpected", row["detail"])

    def test_benchmark_requires_evidence_status(self):
        query = {"query_result": [
            {"conversation_evaluation": {"principle_evaluation": {"support_heart": 0.95}}},
            {"conversation_evaluation": runner.score_map(0.75)},
        ]}
        self.assertEqual(runner.support_heart_benchmark(query), 0.75)
