# Local intelligence coordinator

This candidate adds two optional workflows to the contained dashboard's existing Chat tab. Each selection applies to one message. Ordinary chat remains the default. No workflow starts a server, installs a model, authorizes a tool, or sends a message outside Elysia.

## Using it

On a reviewed development checkout with an authenticated contained dashboard, local Ollama and two installed models, open Chat. The **For this message** selector appears when the status request finds both configured model names. The configured primary is ELYSIA_LOCAL_MODEL. With llama3.2:3b or qwen3:4b as primary, the other is the default reviewer. Set ELYSIA_LOCAL_REVIEW_MODEL in the host environment for another installed tag. Reload the dashboard after changing the configuration. An authenticated request can select a workflow, never a model or a URL.

| Selection | What each worker sees | What you receive |
| --- | --- | --- |
| Cross-check saved facts | Both see the current question, saved constraints and matching fact text with local indices and revisions. Neither sees the other's choices. | Exact stored quotations with source references when both select the same nonempty set. Disagreement withholds the answer. |
| Write and review a draft | The reviewer proposes a checklist. The primary writes from the checklist. The reviewer checks the resulting draft. Every call includes the request and saved constraints. | One clearly labeled draft if the reviewer accepts. Rejected text and intermediate messages stay out of the transcript. |

For example, correct a synthetic saved fact from “The depot door finish is oil paint” to “The depot door finish is water-based paint.” Ask “What is the depot door finish?” in fact mode. Inspect the quoted statement and revision. Reopen the conversation to inspect the transcript. Then try “Write a short pickup reminder. Leave the time blank.” in draft mode. Neither mode sends prior messages or the saved objective. Include the full request in the current message.

Agreement means the same sources were selected. It does not establish real-world truth, resolve contradictions in the underlying data or prove that an answer is complete. The draft reviewer also authored its checklist. It does not independently verify factual claims. Use the existing plan workflow for executable task planning. No performance-based routing, remote communication or change to permissions is introduced.

If two current facts match the same approved phrase, selecting just one can hide a different answer. The host checks every matching approved phrase after both reviewers agree. For example, if one fact matches both “boathouse door” and “boathouse door color,” the shorter match cannot hide another fact tagged “boathouse door color.” These extra match details stay local to the host. Ordinary chat still records the first match per link. If any phrase appears in both the selected and omitted records, Elysia withholds the reply. This conservative rule can also withhold compatible details. Both records can still be quoted together. The check does not detect contradictions expressed under different phrases or certify either statement as true.

A saved fact may also give a value directly. For example, a fact tagged with the approved phrase “boathouse door color” and a separate fact saying “Boathouse door color is red” must be reviewed together if either is selected. Both facts must already qualify for the question. The host compares an opening label followed by “is”, “are”, a colon or an equals sign against a matching approved phrase with at least two distinct content words. An initial “the” is optional. A mention later in a sentence does not count.

This check can withhold compatible values. It cannot recognize arbitrary paraphrases. It adds no approval or citation to the plain statement. The extra source IDs count toward the existing evidence limit and stay out of worker prompts.

Ordinary chat applies the same rule to saved fact citations, even if the only citation is a plain statement. The host compares eligible saved facts before the prompt limit of four records. If the model leaves out a matching source, chat withholds the answer. If a competing fact appears just before the reply is saved, chat asks for a retry and saves no assistant reply. No extra model request is made. The check covers citations only. A model can still misstate a cited fact or write an uncited claim.

Identical statements in the same project scope take one slot. A duplicate may carry the only matching phrase shared with a different answer. The host checks those overlaps again before saving the reply. Only the retained record supplies citation details. The duplicate does not transfer its approvals to that record or get an extra vote.

Fact review has room for up to four distinct matching records. If more qualify or the full text cannot fit, narrow the question, for example by naming the project or a specific item. Ordinary chat still uses the best matches. If matching facts change during review, retry the question to check the new evidence. Elysia does not automatically repeat a review.

## Host behavior

- The authenticated loopback POST /api/chat accepts use_local_model=true and coordination set to facts or draft. Omit coordination for ordinary chat. Direct review requests with other fields beyond message, conversation_id and disabled tool controls are rejected. Clear calculator and document grants before reviewing.
- Every generation uses the existing local destination projection, strict Ollama client, prompt byte limit and conversation constraint guard. Both configured tags must keep distinct, stable local digests on every observed inventory, including each worker's own lookup. These observations do not lock the Ollama process against a concurrent model replacement.
- Fact review refuses missing, ambiguous, partial, document or shortened evidence. The host maps integer selections to the original rows and validates citations. It rechecks the matching fact set during review and inside the existing storage guard before saving the answer. This protects against newly matching facts as well as edits to selected sources. Document retrieval takes place only at the initial lookup.
- The ordinary conversation store retains the user message, accepted answer, message kind and applicable source references. Some refusals retain the user's question. Per-stage roles, model names and prompt byte counts are in the response only. No fact, model preference or permission is written from a model answer.
- Use Start or Resume before sending to another conversation. Navigation clears one-message choices. Delayed chat replies, history loads and checkpoint responses cannot replace the new conversation's view. Requests already sent can still finish and save results to the original conversation.

## Rephrasing an approved alias

If you approved `boathouse door color`, chat can match “What is the color of the boathouse door?” The two groups of words on either side of “of” must form one complete approved alias when reversed. Word order within each group stays fixed. Literal matches take priority within each link. This English pattern handles simple questions and an optional matching “for project paloma” suffix on scoped facts. It does not infer synonyms or save new associations.

For this match the evidence retains the original `matched_alias` and adds `match_form=attribute_of_subject`. Corrections invalidate the previous revision’s approval. A document still requires a verified managed copy and an approved receipt. Ordinary document search stays literal. The pattern is a retrieval hint only. A phrase with multiple possible meanings still needs source review.

## Measuring ordinary citation checks

From the repository root run `python -m scripts.benchmark_citation_coverage`. Each result is the median elapsed time for seven runs after one warm-up on synthetic in-memory facts. Each run measures one check except for the three-check correction sequence. The test excludes disk access, model generation and the initial prompt. Compare on the same machine with the same script on each revision.

The plain case has no approvals. The sparse and dense cases each have one unrelated approval. In the dense case all records share the question's topic. The conflict case must reject a partial citation when the last record carries a matching approval.

The plain_conflict case puts an untagged competing label in the final row. The correction case times three checks together using three snapshots of the same source IDs. The first accepts the citation. Revision two introduces an omitted value and must trigger a refusal. Revision three changes that value to an unrelated detail and must allow the citation again. The timer includes the refusal and excludes snapshot construction. A missing refusal or unexpected failure stops the benchmark. This measures verification on supplied snapshots, not the cost of writing corrections or restarting Elysia.

Citation verification still checks source eligibility, shared phrases and project ambiguity against the current snapshot. It skips ordering and fitting a fresh prompt after those checks. Initial retrieval and coordinated review still build their normal evidence bundles.

## Independent checks

From the repository root with the existing dashboard dependencies, pytest and Node available, run these checks.

```text
python -m pytest -q tests/test_intelligence_coordinator.py tests/test_coordinator_freshness.py tests/test_approved_phrase_variants.py tests/test_review_labeled_facts.py tests/test_ordinary_phrase_coverage.py tests/test_ordinary_labeled_facts.py tests/test_citation_cost.py tests/test_control_panel_restricted_runtime.py tests/test_chat_constraint_propagation.py tests/test_destination_context_contract.py
node --test tests/test_chat_navigation_ui.js
```

The tests use disposable memory and the actual Flask routes, with simulated Ollama responses and a Node harness for the rendered JavaScript. No live inference or Windows installation is required. For a separate native check, record source SHA, installed model tags and digests, timing, refusals, source revision and reopen behavior using synthetic data. Keep model quality results separate from host checks. See #234 for the acceptance sequence and #266 for the separate comparison experiment.
