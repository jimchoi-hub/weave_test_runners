# Chat extraction integration

`chat_extraction_prompt.txt` classifies one creator turn. `chat_capability_list.yaml` defines four callable operations and three interview offers. `claude_output_schema.json` constrains the model to one capability candidate, one interview offer, one clarification question, or ordinary chat. ChatEvaluator owns the dispatch decision after ChatUpdater records the validated extraction.

## DataManager input and validation

1. Load and pin the catalog version. Validate unique `(capability_id, operation_id)` and `(experience_id, operation_id)` pairs. Resolve each `definition_ref` through the registry and pin the resolved revision for the logical execution and its retries. Verify the registered implementation accepts the operation and the arguments produced by its adapter. The supplied references are preserved exactly in the YAML. Resolving the deployed policies and experience IDs requires the runtime registry.
2. Verify the interaction against the authenticated chat, session, and current turn. Build `interaction.evidence` from creator-authored `message`, `text_input`, `custom_input`, and applicable selected labels verified against the rendered interaction. Use `{ "source": "message", "value": "…" }` for a chat message and the relevant field name for other evidence. Whitespace-only text yields no evidence. Resolve bound controls such as accepting or dismissing a specific offer in the application action path.
3. Pass the base prompt and the trusted catalog as system instructions. Send `interaction.evidence` and the optional runtime context below as a separate JSON message. Use the supplied schema with ClaudeStructuredOutput. Keep the schema's capability pairs and interview IDs synchronized with the catalog when it changes. [Claude structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs#json-schema-limitations)
4. Check for a complete provider response and validate exact keys, route, nonblank required text, and any catalog prerequisites. A nullable `request_text` is allowed only for a plain rerun of an eligible prior generation. Verify the reference again before dispatch. Reject unknown routes, unavailable interviews, and proactive offers currently suppressed by the runtime. A failed extraction emits no capability candidate or offer. Preserve the normal chat response path and record extraction failures separately from a valid `none` decision.

### Runtime context

The three supplied DataManager inputs are enough to classify independent messages. When the chat runtime has verified state for the current turn, DataManager can include the following fields in `context`. Use these defaults when no state is available.

```json
{
  "referenced_image_generation": null,
  "pending_capability": null,
  "unavailable_interview_ids": [],
  "suppressed_interview_ids": []
}
```

- `referenced_image_generation` can be `{ "brief": "…" }` when the runtime unambiguously resolves the intended generation and it is eligible for reuse by this creator in this chat. Keep its actual reference ID server-side. A missing or ambiguous reference leaves this field null.
- `pending_capability` can be `{ "capability_id": "…", "operation_id": "…", "request_text": "…" }` for one current, validated capability offer awaiting a reply. Set it only when the user can reasonably identify what they are confirming. Recheck the route and prerequisites before dispatch. A bare “yes” without that context cannot fulfill a capability request.
- `unavailable_interview_ids` blocks every offer for those interviews while unavailable. `suppressed_interview_ids` blocks proactive repeats of a dismissed or declined offer in the current chat. A fresh explicit request can reopen a suppressed offer if the interview is available.

## ChatUpdater handoff

Use the shared `ExtractedData` envelope. DataManager owns the stable `extraction_id` and verified `user_id` and `session_id`. Chat sets `stage_id: null`, `definition: {id: null, version: null}`, `extraction_results: []`, and `missing_targets: []`. Set `capability_list.version` to the pinned catalog version.

- For `request_capability`, emit one `capability_requests` row. Copy `capability_id` and `description` from the matched catalog entry. Put `operation_id` and the catalog-mapped argument in `extracted_value`. For regeneration, also include the server-resolved `prior_generation_id`. Use `confidence: null` because the routing rules make no use of a model confidence score. ChatEvaluator resolves the pinned definition and dispatches through the existing capability path after checking the current turn and deduplicating the request.
- For `clarify` and `suggest_interview`, use an empty `capability_requests` list and put the validated decision in **`chat_guidance`**, a proposed optional field on `ExtractedData`. It carries either `{kind, question}` or `{kind, experience_id, operation_id, basis, reason}`. ChatUpdater passes the guidance into the conversation and rendering path. A `none` decision yields `capability_requests: []` and an omitted or null `chat_guidance`.
- For an interview offer, render the registry title and a Begin action bound to the offered experience and current chat. The action handler checks that the offer is current, permitted, and belongs to the same user/session before dispatching `experience_id` with `operation_id: begin`. Consume an accepted action once. Chat text, model output, and stale or cross-session actions have no authority to start an interview. This rule also applies to “Start the profile image interview” typed in chat, which yields an offer with Begin.

### Worked capability example

The creator says “Try the last image again with a softer palette.” The runtime resolves `generation_demo` as the referenced result and sends its brief as context. The expected Claude decision includes the new palette direction.

```json
{
  "decision": {
    "kind": "request_capability",
    "capability_id": "image_generation",
    "operation_id": "regenerate",
    "request_text": "Use a softer palette."
  }
}
```

DataManager wraps the validated decision in the following `ExtractedData` envelope.

```json
{
  "extraction_id": "extraction_demo",
  "stage_id": null,
  "session_id": "session_demo",
  "user_id": "user_demo",
  "definition": {"id": null, "version": null},
  "capability_list": {"version": 1},
  "extraction_results": [],
  "missing_targets": [],
  "capability_requests": [
    {
      "capability_id": "image_generation",
      "description": "Generate another version from an eligible prior image-generation brief.",
      "extracted_value": {
        "operation_id": "regenerate",
        "arguments": {"variation_guidance": "Use a softer palette."},
        "prior_generation_id": "generation_demo"
      },
      "confidence": null
    }
  ]
}
```

## Image search in Chat

“What does debossed lettering look like on kraft packaging?” can route to image search because examples help answer the question. The extractor produces this decision.

```json
{
  "decision": {
    "kind": "request_capability",
    "capability_id": "image_search",
    "operation_id": "search",
    "request_text": "debossed lettering on kraft packaging"
  }
}
```

1. ChatUpdater maps `request_text` to `arguments.query`. ChatEvaluator resolves `image_search_policy.image_search` and checks for a nonblank query within Brave's 400-character and 50-word limits. Pass the query as `q` in one Brave Image Search request with `count: 8` and `safesearch: strict`. [Brave Image Search API](https://api-dashboard.search.brave.com/api-reference/images/image_search)
2. Keep the first four eligible, distinct images in Brave order. Use the original image URL for deduplication when available and the provider thumbnail URL as a fallback. Render the provider thumbnail and link to the source page when available. Check any explicit domain restrictions from the creator's turn against the source page URL before selection. Chat can display fewer results for a smaller quantity requested in the original turn. [Brave image thumbnails and URLs](https://api-dashboard.search.brave.com/app/documentation/image-search/get-started)
3. Reuse the search adapter and candidate metadata. If the shared request requires an `option_id`, allocate one internal grouping ID, map `images_per_query` to `images_per_option` for that group, and render its images as one list in Chat. A completed search can return fewer than four eligible images or an empty list. Distinguish zero matches from a provider failure in the Chat response.

`option_image_search` supplies references attached to individual generated options. The Chat extractor selects one capability per turn. A request to generate options and attach images to each belongs to the option-rendering path with an image-search successor.

## Acceptance cases

- **Capability routing.** “Give me five names for a pottery studio” selects `option_generation/generate` and preserves the count. “Find minimalist pottery logos for inspiration” selects `image_search/search`. “Create a black ink illustration of a pottery wheel” selects `image_generation/generate`. “Give me three new illustrations of a pottery wheel” still selects image generation and preserves the requested count for the downstream adapter.
- **Inferred image search.** “What does debossed lettering look like on kraft packaging?” selects `image_search/search`. “Explain how debossing is done in text only” stays in ordinary chat. “I like kraft boxes” alone emits no capability request. Stub eight provider results with duplicates and a source-domain restriction and verify that the response keeps up to four eligible images in provider order. A zero-result response shows no matches, and a provider error shows a search failure.
- **Regeneration.** “Try that image again” with a verified reference selects `image_generation/regenerate` with null variation guidance. The same turn with no verified reference asks which image to redo. A revoked or stale reference blocks dispatch even if Claude selects the correct route.
- **Explicit and proactive interview offers.** Ask to start each interview by name and expect the matching `experience_id` with `explicit_request`. “I need a Resonance profile image and I’m stuck on the style and what it should show” offers `profile_image_interview` with `guided_setup`. Repeat for a Resonance cover without a visual direction and for a Resonance profile without an offering or description. Expect their corresponding interviews. Each offer emits zero capability requests. Add a usable image brief and an explicit generation request to a visual case and expect a capability candidate instead.
- **Consent and dismissal.** Run an explicit interview request, render Begin, accept it, and replay the action. Verify one interview starts only after the valid action. Reject stale and cross-session actions. After a dismissal, verify a repeated proactive offer is suppressed and a fresh explicit request can reopen it. Verify the runtime blocks an unavailable interview even on explicit request.
- **Clarification and ordinary chat.** “Show me some dog images” asks whether to search or create. “Can Weave create images?” stays in ordinary chat. “Find ceramics references, then create a slide illustration from them” routes search first and leaves the later step for conversation. “Find ceramics references. Actually, never mind” emits `none`.
- **Output enforcement.** Stub a wrong capability/operation pair, unknown interview, fabricated prior ID, blank request body, extra fields, duplicate JSON keys, refusal, and incomplete output. Verify zero dispatches and zero offers. Run the valid cases through the real Claude wrapper and verify the original interaction is still available to ConversationGeneration.
