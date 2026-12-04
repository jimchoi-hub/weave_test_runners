# Weave Presence generation tests

The runner tests the operation in [weave_presence_instruction.yaml](../../weave_presence_instruction.yaml) using the supplied [v1.0 presence catalog](weave_presence.yaml). It assembles the operation input from the full `PrincipleGuidance` contract, including `current_conversation`, plus a fixture `request_id` and boolean search capability. The target message is resolved before the request is built, so later messages stay out of Claude's context.

## Coverage

- The matrix includes **1,236 ordered lists** of one to five distinct principles, covering all **62 unordered sets**. Counts by list length are 6, 30, 120, 360, and 720. Each case keeps its guidance paired with its priority as the order changes.
- Eleven targeted scenarios exercise correction, disagreement, change of mind, material and nonmaterial gaps, withheld details, both search branches, the five-action limit, the target-message boundary, and delivery guidance for a workshop layout.
- Each result is checked against the instruction's `WeavePresence` schema. The harness also checks copied IDs, action eligibility and alignment, highest-priority precedence, and shared action placement. Guidance is checked for a nonblank paragraph, the 35-word limit, and verbatim copies of complete PrincipleGuidance instructions. The fixtures model delivery cues. Fixture signals and expectations stay in the test harness.
- Unit tests exercise malformed contracts, out-of-order and ineligible actions, input validation, and the provider request path with a mocked transport.

## Run offline

From the repository root, using the environment with [test dependencies](../requirements.txt) installed.

```sh
.venv/bin/python -B output/extraction-testing/weave_presence_generation_test_runner.py
.venv/bin/python -B -m unittest discover -s output/extraction-testing -p test_weave_presence_generation_runner.py
```

The offline suite uses mock results. It verifies the request assembly, coverage, and validators. Live mode measures Claude's output against the same cases.

To inspect one request or save a full report, use the following commands.

```sh
.venv/bin/python -B output/extraction-testing/weave_presence_generation_test_runner.py --case material-missing --show-request
.venv/bin/python -B output/extraction-testing/weave_presence_generation_test_runner.py --report /tmp/weave-presence-offline.json
```

## Run with OpenAI or Claude

Set `ANTHROPIC_API_KEY` in the environment. The runner defaults to Claude Fable 5.2 (`claude-fable-5-2`) with low effort and a 2,048-token limit for thinking and output. Set `ANTHROPIC_MODEL` or pass `--model` to override it. For OpenAI, set `OPENAI_API_KEY` and pass a model such as `--model gpt-6.2-astra`. Use `--max-tokens` to override the limit. A single case makes one API call. The full matrix makes 1,236 calls.

```sh
.venv/bin/python -B output/extraction-testing/weave_presence_generation_test_runner.py --live --case matrix-heart-experiment
.venv/bin/python -B output/extraction-testing/weave_presence_generation_test_runner.py --live --group scenarios
.venv/bin/python -B output/extraction-testing/weave_presence_generation_test_runner.py --live --group matrix --report /tmp/weave-presence-live.json
```

Use `--catalog`, `--instruction`, `--principles`, or `--suite` to test a different fixture or instruction revision. Matrix IDs use the priority order, as in `matrix-heart-experiment` and `matrix-experiment-heart`. The runner exits with a nonzero status when a validation or provider check fails.
