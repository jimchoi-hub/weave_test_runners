# option_generation_test_runner

Test Weave’s 14 option-generation stages against the two result contracts, then ask an independent GPT-6.2 Sol call to judge each set. The bundled examples follow a fictional potter named Mina.

## Start here

Unzip the folder. On a Mac, double-click **start.command** or run `bash start.command` from Terminal in the unzipped folder. Choose **1** for local replay, **2** for a live expression-tone test, **3** for all live stages, or **4** to see the original examples fail the new name requirement.

Python 3.10 or newer is sufficient for the bundled policy. To run directly from Terminal in this folder, start with the local check.

```sh
python3 run.py --open
```

The offline report says **LOCAL**. It checks the supplied examples and the runner’s handling of them. It makes zero API requests. No theme score or semantic judgment is simulated in the report.

### Test one stage with Sol

```sh
python3 run.py --live --stage expression_tone --ask-key --open
```

Use an OpenAI API key with model access. The hidden terminal prompt is used only if OPENAI_API_KEY is absent. The runner keeps the key in process memory. Do not enter it in any source, case file, command-line argument or chat.

A live expression-tone run makes up to three billable Responses API calls, one each for titles, descriptions and evaluation. A full run makes up to 37 calls, with 14 title passes, nine description passes and 14 judge passes. A title-only stage skips the description pass. Failures never switch to offline samples.

```sh
python3 run.py --live --ask-key --open
python3 run.py --list
python3 run.py --live --stage lettering_direction --stage color_direction --ask-key
python3 -m unittest discover -v
```

## Read a report

Every run writes a timestamped folder under `reports/`. Open `report.html` to expand individual stages, inspect choices and palettes, and view result JSON. Use `results.json` for automation. The `stages[].results` mapping contains TitleGenerationResult and, where enabled, DescriptionGenerationResult. The optional `evaluation` contains scores and reasons. The HTML and JSON under `examples/` are packaged offline runs.

| Status | Interpretation |
| --- | --- |
| LOCAL | The fixture passed structural and deterministic checks. The semantic checks are pending. |
| PASS | The live results and all applicable judge checks passed. |
| FAIL | A schema, stage rule, content check or evaluation failed. |
| ERROR | Input, transport, access or configuration prevented evaluation. |

The CLI exits with 0 for successful local or live checks, 1 for a failed test, and 2 for setup or execution errors. For a CI gate that requires model judgments, use `--live` and check that every requested stage has status PASS. The runner saves progress after each stage and identifies remaining stages if it stops early.

## What the three checks cover

### 1. Structured results

Policy v1.5 defines both public schemas in each enabled pass’s `result_format`. Each pass copies `request_id` from the request, `capability_id` from the active node and `execution_id` from the execution. Every status carries all three fields. The bundled interviews set `capability_id` to `option_generation`. The execution ID is resolved independently even when it has the same value.

When upgrading custom cases, add `"capability_id": "option_generation"` beside `operation_id` in each stage. A missing or mismatched returned ID fails the test and stops dependent calls. The failure record retains the trusted request identifiers.

The live default uses OpenAI Responses with strict JSON Schema, the exact public contracts in `schemas/TitleGenerationResult.json` and `schemas/DescriptionGenerationResult.json`, and the operation’s request, capability and execution IDs. In this mode only serialization instructions are adapted to the public field names and flat title strings.

- A valid envelope uses completed, partial or failed, with a nullable error object. A completed set must have a null error and valid nonblank content. Partial and failed results never count as successful generations.
- Separately, the runner checks the expected title count, string IDs, distinct titles, reserved choices, word limits, fixed labels, and palette rules. Generated titles exclude defaults. Display options include them. The lettering stage requests a reason for No Lettering. The symbol motif stage appends Lettering Only without a description request.
- Only color_direction and color_atmosphere generate palettes. Each uses two to four distinct uppercase hex codes. Other public title records use null for color_codes. Prior color choices in later stages remain contextual.
- The runner reconstructs title.text for the description pass, sends one request for the complete set, and joins descriptions by option_id. It rejects missing, duplicate or unrelated IDs.

Use `--wire policy` to exercise the original v1.4 model payloads. In this mode the runner derives strict schemas from the policy, checks raw options with title.text and raw descriptions, and assembles the two public result envelopes locally. Replay exercises this same conversion on saved examples.

```sh
python3 run.py --live --wire policy --stage color_atmosphere --ask-key
```

### 2. Independent theme judgment

The judge uses a fresh gpt-6.2-sol call, with no conversation history or reference solution. It receives the stage purpose, relevant creator context, fixed-choice IDs and the displayed options. Each choice gets a score and short reason. The default requires **every** score to be at least 4 out of 5. Set `--threshold 3` to change that cutoff.

A score of 5 means specific and grounded, 4 means useful and compatible, 3 means generic or tenuous, 2 indicates tension and 1 indicates contradiction. Judge scores are subjective. Inspect the explanations when comparing policy revisions. The runner tests text and palette data. It does not fetch images or run image generation.

### 3. Expression tone

The bundled v1.5 policy allows the name to be optional. Its saved examples omit Mina from all three introductions. The default test applies `data/expression_tone.json` in memory to the description requirements for this stage only. The original policy file stays intact.

The candidate requires a name and a shared statement of meaning. Every introduction must include the exact creator name, use one sentence of at most 26 words and have distinct wording. The separate judge checks first-person voice, factual equivalence to the shared statement, match with each title and distinguishable voices across the set. Changing a fact or adding a claim fails the meaning check. The local sentence counter is a punctuation heuristic.

Run the original examples as a negative control. This command should exit with 1 and flag three missing names.

```sh
python3 run.py --baseline --stage expression_tone --open
```

To compare both versions on live output, run the same command with `--live --ask-key`, then repeat without `--baseline`. Original live output may vary.

## Change the inputs

- **Creator and theme** — Copy `data/cases.json` to another JSON file and supply `--cases my_cases.json`. Use only the desired stage entries. For expression_tone, edit creator_name, vision and the single shared meaning together. Keep that statement grounded in the supplied creator facts. Live mode generates new text from these inputs. Replay always uses the fixed outputs in `data/replay.json`.
- **Policy** — Edit a copy of `data/option_generation_policy.yaml` and point `--policy` to it. The runner compares the source hash with the bundled parse cache. Changed YAML is loaded with PyYAML or Ruby’s safe YAML loader. If neither is available, install PyYAML with `python3 -m pip install PyYAML`. For an edited expression-tone prompt, use `--baseline` to exercise your YAML without the candidate override.
- **Scope** — Cases are independent snapshots, so changing a choice in one does not rewrite later inputs. The optional one-item cover_direction review is outside the 14 three-choice stages.
- **Privacy** — Live mode sends the selected creator inputs and options to the OpenAI API with store set to false. Reports may include personal text. Keep them private. No API key is written to the report.

## Files

| Path | Role |
| --- | --- |
| run.py, start.command | CLI and Mac launcher |
| runner.py | Stage checks, request assembly, default choices and evaluation |
| sol.py | Responses API transport and the independent judge prompt |
| contracts.py, schemas/ | Output definitions, supported schema checks and stage rules |
| data/ | Policy snapshot, test inputs, replay data and expression-tone override |
| report.py | Self-contained local HTML report |
| tests/ | Automated tests using a simulated transport with no paid calls |

Official references include [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) and [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs).
