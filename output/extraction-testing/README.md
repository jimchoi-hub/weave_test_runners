# Weave extraction test runner

Use one runner for Stage and Chat. It builds the Claude request, validates the structured response, and prints an `ExtractedData` JSON object. The included fixtures contain synthetic interaction data. The runner reads the existing prompts and Chat catalog directly.

## Setup

From the workspace root, create a Python 3.10+ environment and install the two validation dependencies.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r output/extraction-testing/requirements.txt
```

## Run the shared adapter fixtures offline

```sh
.venv/bin/python output/extraction-testing/run.py stage output/extraction-testing/cases/creator-offering.json
.venv/bin/python output/extraction-testing/run.py stage output/extraction-testing/cases/creator-offering-unsatisfied.json
```

The fixture combines a mock `interaction_result` with `target_data` for `creator_profile_interview`, stage `what_they_want_to_share`, using synthetic wire revision `1`. The default prompt operation is `stage_extraction_prompt` version `1.1`. The mock candidate yields an `what_they_want_to_share` row with `target_satisfied: true` and an empty `missing_targets` list. Use the named Stage runner below for the StageUpdater contract. [Prompt operation](../stage-extraction/stage_extraction_prompt.yaml) · [Expected shared adapter output](cases/creator-offering.expected.json)

`creator-offering-unsatisfied.json` submits a request for help without naming an offering. The mock response returns `what_they_want_to_share: null`. The runner emits `extracted_value: null`, `target_satisfied: false`, and `missing_targets: ["what_they_want_to_share"]`. [Expected unsatisfied ExtractedData](cases/creator-offering-unsatisfied.expected.json)

`creator-name.json` covers the direct extraction path and exact preservation of a name after trimming. The fixtures use resolved targets from the pasted interview.

To add a stage case, copy a fixture and edit these fields.

- `interaction_result` holds the submitted `user_input`. Keep its message and conversation IDs aligned with the enclosing mock interaction. Set `message_verified: true` if the fixture uses an authored `message` as evidence.
- Resolve the selected stage's `target_data` into `targets`. Copy the IDs, required flags, and skippable flags. Supply a description and the extraction mode and approved text sources (`text_input`, `custom_input`, or verified `message`). `schema.enum` can constrain the value. For a typed value, supply the value's JSON Schema under `schema.value_schema`. It must fit Claude's structured-output subset for live runs.
- `stage_actions` can specify `collect_actions` and `skip_targets_by_action`. The default collect paths are Continue and text-only submission. For semantic extraction rules specific to the stage, supply `stage_instructions`.
- `mock_response` holds the raw model response with `values` only. Set an unanswered target's candidate to `null`. Explicit skips omit the skipped target from `values`. The runner derives `target_satisfied` and `missing_targets` from the validated response and action.

## Test the prompt with Claude

Set `ANTHROPIC_API_KEY` in your shell environment and set `ANTHROPIC_MODEL` to the model ID you want to test. Choose `--live` to use Claude or `--show-request` to inspect the exact request body locally. Use `--prompt PATH` to compare a prompt revision against the same fixture. [Claude structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)

```sh
.venv/bin/python output/extraction-testing/run.py stage output/extraction-testing/cases/creator-offering.json --live
.venv/bin/python output/extraction-testing/run.py stage output/extraction-testing/cases/creator-offering.json --show-request
```

The live path sends the system prompt, restricted evidence, and structured-output schema through the Anthropic Messages API. It uses `output_config.format` and checks the stop reason before accepting the response. Stdout contains the validated JSON. Invalid input, provider failures, and invalid outputs return a nonzero exit code with an error on stderr. A stage with no approved evidence can produce null rows locally.

## Test Stage DataManager extraction

```sh
.venv/bin/python output/extraction-testing/stage_extraction_test_runner.py --report /tmp/stage-extraction-offline.json
```

The [creator profile suite](cases/creator-profile-suite.yaml) includes 50 synthetic interactions, five for each of the ten stages. It covers valid answers, insufficient evidence, skips, invalid selections, and actions that bypass extraction. Opening and completion exercise the bypass path because those stages declare no targets.

The runner checks Claude's candidate against the stage response schema and validates the full `ExtractedData` handoff to StageUpdater. It compares `session_id` and `user_id` with the original interaction using distinct IDs for each fixture. DataManager copies those IDs from verified input. The JSON report records the inputs, candidate, handoff, and separate schema and identity checks. Expected bypasses and correctly unsatisfied targets pass. Unexpected failures and provider errors return exit code `1`.

Offline mode uses canned candidates. Set `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL`, then use `--live` to send evidence-bearing cases to Claude. Skip, bypass, and no-evidence cases resolve locally. Use `--stage` or repeat `--case` to select scenarios.

```sh
.venv/bin/python output/extraction-testing/stage_extraction_test_runner.py --live --stage what_they_want_to_share
.venv/bin/python output/extraction-testing/stage_extraction_test_runner.py --live --repeat 5 --report /tmp/stage-extraction-live.json
```

For a prompt revision, pass a plain-text prompt or a YAML prompt operation to `--prompt PATH`. Compare reports with the same suite, model, token limit, and repeat count. Reports record the prompt identity when supplied and the hash of the loaded prompt text. Direct values and nulls are scored exactly. Semantic checks look for expected facts and flag specific unsupported claims. The report preserves the candidate text for review.

For a single interaction, pass `--input` with a JSON file containing `interaction_result` and `target_data`. Include `stage_extraction_prompt` as a string in that file, pass `--prompt PATH`, or use the default prompt. Include `mock_response` for an offline case that needs a Claude candidate. Copy optional stage actions and rendered options into the fixture when testing selections or skips. The command prints the validated handoff as JSON.

```sh
.venv/bin/python output/extraction-testing/stage_extraction_test_runner.py --input output/extraction-testing/cases/creator-offering.json
```

## Test the nullable StageUpdater contract

`stage_extraction_test_runner_2.py` runs 40 creator-profile interactions. Each stage with an extraction target has one `fulfilled`, `unfulfilled`, `partial`, and `missing` scenario. A partial answer supplies relevant evidence without meeting the target. A mixed valid and stale selection is rejected before extraction. Opening and completion each have four routing cases because they have no extraction targets. The runner uses `stage_extraction_prompt` version `1.1` and verifies `session_id` and `user_id` against `InteractionResult` on each handoff. [Scenario fixtures](cases/creator-profile-scenarios.yaml) · [Nullable StageUpdater schema](stage_extracted_data_2.schema.json)

```sh
.venv/bin/python output/extraction-testing/stage_extraction_test_runner_2.py --show-details --report /tmp/stage-extraction-2-offline.json
.venv/bin/python output/extraction-testing/stage_extraction_test_runner_2.py --show-details --input output/extraction-testing/cases/creator-offering.json
```

`--show-details` prints the full `InteractionResult`, including `user_input`, the `ExtractedData` handoff, the schema result, and both identity checks. Expected bypasses and invalid selections show `extracted_data: null`, the rejection code, and `extracted_data_schema: not_run`. Use `--case` or `--stage` to inspect a smaller set.

Use `--show-extracted-data` to print a JSON array of emitted handoffs for a suite run. With `--input`, the runner prints a single handoff object.

Use `--live` with `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL` to evaluate the prompt with Claude. Target descriptions guide extraction. The second runner's handoff uses string or null definition and capability-list versions and omits descriptions from result rows. Numeric input revisions are converted to strings. Every target with `target_satisfied: false` appears in `missing_targets`, including optional and explicitly skipped targets. Stage routing uses the configured required and skippable rules.

## Reuse it for Chat

```sh
.venv/bin/python output/extraction-testing/run.py chat output/extraction-testing/cases/chat-image-search.json
```

Chat uses `chat_extraction_prompt.txt`, `chat_capability_list.yaml`, and `claude_output_schema.json` from `output/chat-extraction`. Its fixture uses `mock_response.decision` and can include `chat_context` with mock runtime references. Chat writes capability requests to `ExtractedData`. Clarification and interview offer decisions pass validation and produce an empty `capability_requests` list.

## Contract and verification

The named Stage runner validates the StageUpdater contract. Its handoff includes the stage and definition IDs, an integer definition revision, `capability_list` with null `id` and `version`, and one all-null `capability_requests` entry. The runner emits a list for `missing_targets` and computes a boolean `target_satisfied` for every stage target. Set `target_data.definition.version` to the resolved integer revision when testing a custom interaction. The bundled fixtures use synthetic revision `1`. [StageUpdater schema](stage_extracted_data.schema.json)

```sh
.venv/bin/python -m unittest discover -s output/extraction-testing -p 'test_*.py'
```

## Test direct Chat DataManager extraction

The Chat DataManager harness exercises the `ExtractedData` handoff to ChatUpdater. The trusted catalog covers new image generation, regeneration, and existing image search. Every envelope carries `chat_capability_list` version `"1.0"`, one all-null `extraction_results` row, and `missing_targets: null`. [Runner](chat_data_extraction_test_runner.py) · [Catalog](chat-data-extraction/chat_capability_list.yaml) · [Capability request prompt](chat-data-extraction/chat_extraction_prompt.txt) · [Chat schema](chat-data-extraction/chat_extracted_data.schema.json) · [Synthetic suite](chat-data-extraction/suite.yaml)

```sh
.venv/bin/python output/extraction-testing/chat_data_extraction_test_runner.py
.venv/bin/python output/extraction-testing/chat_data_extraction_test_runner.py --all-cases
.venv/bin/python output/extraction-testing/chat_data_extraction_test_runner.py --case regenerate-plain --report /tmp/chat-extraction-report.json
.venv/bin/python output/extraction-testing/chat_data_extraction_test_runner.py --case generate-full-verified-interaction --show-extracted-data
```

Use `--kind request` for positive capability requests, `--kind no-request` for messages that should yield a valid envelope with an empty `capability_requests` array, and `--kind rejection` for invalid input or output that should fail validation. A well-formed capability request on a `no-request` case is reported as a false positive. The JSON report groups outcomes by kind and includes the phase and reason for failures.

Each selected Chat request requires numeric `confidence` from 0.0 to 1.0. It reflects the evidence for the specific route and arguments. The runner validates the range and preserves the value returned by the model. Offline cases use canned confidence values. The report's `identity_check` compares raw `user_id` and `session_id` with the verified interaction, including for empty results. `--show-extracted-data` prints the full validated envelope.

`--all-cases` displays each numbered result for the full suite. Valid responses show the complete `ExtractedData` envelope, including empty lists. Expected rejections show the reason and the validation phase. Add `--report PATH` to save the machine-readable results.

```sh
.venv/bin/python output/extraction-testing/chat_data_extraction_test_runner.py --kind no-request --report /tmp/chat-extraction-no-request.json
.venv/bin/python output/extraction-testing/chat_data_extraction_test_runner.py --kind rejection
```

Offline mode replays canned Claude responses to exercise contract validation, input handling, and reference resolution. Live mode evaluates the prompt against the semantic cases and skips cases that deliberately inject malformed responses. Set `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL` in the environment for live runs. Use `--model` to override the model. The runner enforces array upper bounds and the confidence range after receiving the structured response. [Claude structured-output constraints](https://platform.claude.com/docs/en/build-with-claude/structured-outputs#json-schema-limitations)

```sh
.venv/bin/python output/extraction-testing/chat_data_extraction_test_runner.py --live --kind no-request --report /tmp/chat-extraction-live-no-request.json
.venv/bin/python output/extraction-testing/chat_data_extraction_test_runner.py --case search-existing-references --show-request --model MODEL_ID
```

To add a case, supply an `id` and either a compact `user_input` or a full `interaction_result`. For a matched request, set `expect.route`, provide offline `mock_text` and optional `mock_confidence`, and assert `exact` or regex `includes` and `excludes` as needed. Use `expect: {}` for an expected empty result. `verified_options`, `verified_action_text`, and `referenced_image_generation` represent runtime-resolved fixture state. The prior generation ID stays in the harness until a regeneration candidate passes validation. Switch prompt, catalog, or suite revisions with `--prompt`, `--catalog`, or `--suite`. Any unexpected result or provider error returns a nonzero exit status.

## Test Weave message capability requests

Use [weave_chat_capability_request_test_runner.py](weave_chat_capability_request_test_runner.py) with the Weave [catalog](weave-chat-capability-request/weave_chat_capability_list.yaml), [prompt](weave-chat-capability-request/weave_capability_request_extraction_prompt.txt), and [suite](weave-chat-capability-request/suite.yaml). The prompt reflects the supplied one-route image search catalog and the `CapabilityRequest` context fields. The runner validates the nullable model response and records the unwrapped request at the CapabilityCoordinator handoff boundary.

```sh
.venv/bin/python output/extraction-testing/weave_chat_capability_request_test_runner.py
.venv/bin/python output/extraction-testing/weave_chat_capability_request_test_runner.py --all-cases
.venv/bin/python output/extraction-testing/weave_chat_capability_request_test_runner.py --case search-full-weave-message-contract --show-capability-request
.venv/bin/python output/extraction-testing/weave_chat_capability_request_test_runner.py --case no-search-unsupported-create
.venv/bin/python output/extraction-testing/weave_chat_capability_request_test_runner.py --case search-explicit-existing-examples --show-request --model MODEL_ID
```

Set `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL` for live prompt evaluation. Offline mode uses canned responses and exercises contract checks. Live mode includes the positive and no-request cases, while malformed-response fixtures run offline. The harness ends at extraction and does not run the coordinator or a provider search.

The detailed view and JSON report expose `user_response`, `weave_input`, and `input_mapping` alongside the validated request. They show the verified creator response and the Weave input for review, and the mapping is null whenever a case produces no validated request. An emitted `CapabilityRequest` carries the same `user_response` under `context` and `input_mapping` on its capability node.

The extractor emits a request when the interaction supports the selected route and its required arguments. It returns a null request when intent or required input remains unresolved.

```sh
.venv/bin/python output/extraction-testing/weave_chat_capability_request_test_runner.py --live --report /tmp/weave-capability-request-live.json
```

Use `message` for a compact fixture or provide the full incoming envelope under `weave_message`. `creator_message`, `creator_custom_input`, `verified_reference`, and `search_allowed` represent trusted runtime context. The harness uses the normalized `{message, custom_input}` shape for `context.user_response`. By default, `context.weave_input` carries the original Weave text as `{"message": "..."}`. To override the context snapshot with an explicit object or null, set `weave_input` on the fixture. The JSON report records checks for the three message IDs and the catalog route, including both copies of `operation_id`. Set `expect.search.includes` or `expect.search.excludes` to check the normalized brief, `expect: {}` for a null request, or `expect.reject` for a specified boundary failure. Use `--prompt`, `--catalog`, and `--suite` to compare revisions.

## Test principle guidance generation

Use [principle_guidance_generation_test_runner.py](principle_guidance_generation_test_runner.py) with the [principles catalog](principle-guidance-generation/weave_interaction_principles.yaml), [suite](principle-guidance-generation/suite.yaml), and [guidance instruction](../principle_guidance_instruction.yaml). Live mode requests the full `PrincipleGuidance` object through Claude Structured Outputs. Report rows include the Support Heart benchmark, the returned object, the schema result, and the four request ID comparisons.

```sh
.venv/bin/python output/extraction-testing/principle_guidance_generation_test_runner.py
.venv/bin/python output/extraction-testing/principle_guidance_generation_test_runner.py --case prefer-comparable-conversation-outcome --show-guidance --report /tmp/principle-guidance.json
```

Version 1.9 defines `interaction_guidance` with `principle_priorities` and `guidance`. Each of the one to five guidance strings applies the principle at the same position to a concrete detail from the creator's current turn. The runner checks the schema, correlation IDs and timestamp, and rejects copied catalog statements. Fixtures can use `expect.guidance_contains_any` to require at least one of several detail phrases in the guidance for a specific principle. These checks catch reused wording and misplaced guidance in those cases. Use `--show-guidance` or `--report` to inspect the target message alongside the generated guidance and validation checks.

The fixture's `verified_history` represents the query adapter's verified evidence and rubric comparability for the target turn. History outside that list or outside `relevant_conversations` is excluded from the evaluation rows sent to the model. The fixture uses `status` for query execution and `match_status` for whether rows were found.

Offline mode replays canned responses to check filtering and the output contract. Compact `mock_selection` fixtures specify `principle_priorities` and `guidances`. Use `mock_response` to test a raw response shape directly. Set `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL` to evaluate semantic fixtures with Claude. Live mode skips deliberate input or response rejections.

```sh
.venv/bin/python output/extraction-testing/principle_guidance_generation_test_runner.py --live --show-guidance --report /tmp/principle-guidance-live.json
.venv/bin/python output/extraction-testing/principle_guidance_generation_test_runner.py --case prefer-comparable-conversation-outcome --show-request --model MODEL_ID
```

Use `--instruction`, `--principles`, and `--suite` to try a different input. Cases can use compact `message` and `history` fields or provide a full `principle_guidance_request` and `principle_evaluation_query_result`.

## Test Weave and conversation principle evaluations

The [principle evaluation runner](principle_evaluation_test_runner.py) uses the [evaluation instruction](../weave_principle_evaluation_instruction.yaml), the [six-principle catalog](principle-guidance-generation/weave_interaction_principles.yaml), and a [suite of 40 synthetic creator conversations](principle-evaluation/suite.yaml). By default it evaluates every context in both modes and reports 80 results. Reply mode sends the Weave reply and any immediately preceding creator turn. Conversation mode sends the three-turn exchange and defers when the follow-up is missing.

```sh
.venv/bin/python output/extraction-testing/principle_evaluation_test_runner.py --report /tmp/principle-evaluation.json
.venv/bin/python output/extraction-testing/principle_evaluation_test_runner.py --all-cases
.venv/bin/python output/extraction-testing/principle_evaluation_test_runner.py --case chef-preserve-house-voice --show-details --show-evaluation
```

Instruction 1.4 asks Claude Structured Outputs for the full `WeaveEvaluation` or `ConversationEvaluation`. Each envelope carries the request IDs, evaluated message or messages, and six numeric principle scores from `0.0` to `1.0`. The runner displays the scores from highest to lowest, with ties in catalog order, followed by the top-level `timestamp`. The JSON report records the rubric and catalog versions as run metadata. `--show-details` prints the input turns and ranked scores. Mock runs also label the fixture evidence statuses. Use `--show-evaluation` for the complete validated envelopes.

`--all-cases` enables the detailed view for the full suite. With the default two modes, it prints numbered evaluations from `[1/80]` to `[80/80]`. `--case` selects individual contexts and is mutually exclusive with `--all-cases`.

Fixtures name the principle they grade and the expected result for each mode. The score bands are 0.65–1 for strong, 0.25–0.75 for mixed, and 0–0.40 for weak. Rubric 1.2 uses `0.50` for `not_applicable` and `insufficient_evidence`. JevAI results supply scores, so fallback expectations check the numeric value. Offline responses use the expected focus band, any additional `mock_score_bands`, and the fallback for remaining entries. A fixture can specify `expected_change: lower`, `higher`, or `stable`. A directional check can require `min_score_delta` and a stable check allows an absolute delta of `0.10`.

For a direct Claude prompt test, set `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL`, then add `--live`. For JevAI integration, use `--jevai module:callable` with a trusted Python adapter on `PYTHONPATH`. The adapter takes the filtered request, principle catalog, and shared instruction with `selected_instruction_id` and returns the full evaluation. The runner validates each backend's output and checks the request, user, and session IDs and the evaluated messages against the request. Claude also echoes the supplied runtime timestamp. Use `--show-contract` to print either expected JSON Schema locally.

```sh
.venv/bin/python output/extraction-testing/principle_evaluation_test_runner.py --live --report /tmp/principle-evaluation-live.json
.venv/bin/python output/extraction-testing/principle_evaluation_test_runner.py --jevai your_adapter:evaluate --report /tmp/principle-evaluation-jevai.json
.venv/bin/python output/extraction-testing/principle_evaluation_test_runner.py --show-contract weave_evaluation
.venv/bin/python output/extraction-testing/principle_evaluation_test_runner.py --show-contract conversation_evaluation
```

The follow-up controls reuse the same opening message and Weave reply with three different creator responses. They expect Support Experiment to rise by at least `0.10` when the creator gets useful feedback, fall by at least `0.10` when the follow-up exposes friction, and stay within `0.10` for generic thanks. The runner prints the backend, score deltas, and comparison results. [Follow-up controls](principle-evaluation/follow-up-controls.yaml)

```sh
.venv/bin/python output/extraction-testing/principle_evaluation_test_runner.py \
  --jevai your_adapter:evaluate \
  --suite output/extraction-testing/principle-evaluation/follow-up-controls.yaml \
  --all-cases --show-evaluation --report /tmp/principle-follow-up-jevai.json
```
