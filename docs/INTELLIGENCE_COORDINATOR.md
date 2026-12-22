# Local intelligence coordinator

The contained dashboard offers three optional Chat workflows. Each selection applies to one message. Ordinary chat remains the default. No workflow starts a server, installs a model, authorizes a tool, or sends a message outside Elysia.

## Using it

On a reviewed development checkout with an authenticated contained dashboard, local Ollama and two installed models, open Chat. The **For this message** selector appears when the status request finds both configured model names. The configured primary is ELYSIA_LOCAL_MODEL. With llama3.2:3b or qwen3:4b as primary, the other is the default reviewer. Set ELYSIA_LOCAL_REVIEW_MODEL in the host environment for another installed tag. Reload the dashboard after changing the configuration. An authenticated request can select a workflow, never a model or a URL.

| Selection | What each worker sees | What you receive |
| --- | --- | --- |
| Cross-check saved facts | Both see the current question, saved constraints and matching fact text with local indices and revisions. Neither sees the other's choices. | Exact stored quotations with source references when both select the same nonempty set. Disagreement withholds the answer. |
| Check facts and reuse an unchanged review | The host retrieves the current facts and checks the previous review. A fresh review uses the same inputs as cross-checking. | A current quotation with the source revision and a record of any generation calls. |
| Write and review a draft | The reviewer proposes a checklist. The primary writes from the checklist. The reviewer checks the resulting draft. Every call includes the request and saved constraints. | One clearly labeled draft if the reviewer accepts. Rejected text and intermediate messages stay out of the transcript. |

For example, correct a synthetic saved fact from “The depot door finish is oil paint” to “The depot door finish is water-based paint.” Ask “What is the depot door finish?” in fact mode. Inspect the quoted statement and revision. Reopen the conversation to inspect the transcript. Then try “Write a short pickup reminder. Leave the time blank.” in draft mode. Neither mode sends prior messages or the saved objective. Include the full request in the current message.

Agreement means the same sources were selected. It does not establish real-world truth, resolve contradictions in the underlying data or prove that an answer is complete. The draft reviewer also authored its checklist. It does not independently verify factual claims. Use the existing plan workflow for executable task planning. No performance-based routing, remote communication or change to permissions is introduced.

If two current facts match the same approved phrase, selecting just one can hide a different answer. The host checks every matching approved phrase after both reviewers agree. For example, if one fact matches both “boathouse door” and “boathouse door color,” the shorter match cannot hide another fact tagged “boathouse door color.” These extra match details stay local to the host. Ordinary chat still records the first match per link. If any phrase appears in both the selected and omitted records, Elysia withholds the reply. This conservative rule can also withhold compatible details. Both records can still be quoted together. The check does not detect contradictions expressed under different phrases or certify either statement as true.

A saved fact may also give a value directly. For example, a fact tagged with the approved phrase “boathouse door color” and a separate fact saying “Boathouse door color is red” must be reviewed together if either is selected. Both facts must already qualify for the question. The host compares an opening label followed by “is”, “are”, a colon or an equals sign against a matching approved phrase with at least two distinct content words. An initial “the” is optional. A mention later in a sentence does not count.

This check can withhold compatible values. It cannot recognize arbitrary paraphrases. It adds no approval or citation to the plain statement. The extra source IDs count toward the existing evidence limit and stay out of worker prompts.

Ordinary chat applies the same rule to saved fact citations, even if the only citation is a plain statement. The host compares eligible saved facts before the prompt limit of four records. If the model leaves out a matching source, chat withholds the answer. If a competing fact appears just before the reply is saved, chat asks for a retry and saves no assistant reply. No extra model request is made. The check covers citations only. A model can still misstate a cited fact or write an uncited claim.

Identical statements in the same project scope take one slot. A duplicate may carry the only matching phrase shared with a different answer. The host checks those overlaps again before saving the reply. Only the retained record supplies citation details. The duplicate does not transfer its approvals to that record or get an extra vote.

Fact review has room for up to four distinct matching records. If more qualify or the full text cannot fit, narrow the question, for example by naming the project or a specific item. Ordinary chat still uses the best matches. If matching facts change during review, retry the question to check the new evidence. Elysia does not automatically repeat a review.

## Reuse a review with current evidence

Choose **Check facts and reuse an unchanged review** for each turn you want checked. Try saving “The seminar meets Monday.” Ask “When does the seminar meet?” twice in the same saved conversation. If both workers selected the full set on the first turn, the second can return a fresh quotation with zero generation calls. Correct Monday to Friday and ask again. The old review cannot supply Monday. A new two-worker review needs both configured local models. An unavailable review never falls back to an outside provider.

The host retrieves evidence again. It checks the exact question, ordered source IDs, chunk IDs, revisions, content hashes and full quotations against the original review. A stored message ID ties that review to its question. The original must remain in the retained conversation after the new turn. Rechecks cannot extend its lifetime. Older transcripts without this marker require a fresh review. Constraints on either review, a rephrasing, a partial selection or changed matching facts prevent reuse. Ambiguous or incomplete evidence can stop the check. A matching document also prevents this fact-only path at retrieval. The host rechecks facts under the existing write guard. Documents and facts do not share an atomic snapshot.

A change of local model can preserve an eligible review. The response reports `source_rechecked` and an empty call list when this happens. No current model gets credit for reviewing the old decision. To request two fresh selections choose **Cross-check saved facts**.

## Apply a rule entirely on this computer

Open **Chat → Check a total on this device**. Enter a total quantity, item quantity and USD rate. The item may occur once or be separate. For a fence with two five-foot gates, enter 320, 10 and 20. Choose **Exclude the item** and **Unsure**. If the gates were in the 320 feet, the subtotal is $6,200. If separate, it is $6,400. Select the correct interpretation and check again. Elysia asks about inclusion only if the rounded amounts differ. Use the same units, up to seven whole digits and two decimal places. This is a subtotal only.

Alternatively save a single fact such as `West fence | total=320 | item=10 | rate=20`. Review it in Chat without saved constraints. If the latest complete answer has that one fact, select the offered source. The server retrieves and verifies the current record again before using its numbers. After an edit, another turn or a changed match, review the fact again. Manual inputs remain available without a model.

The optional sharing panel prepares a fixed method for another Elysia or a generic question for another AI. Inspect the text and copy it yourself if desired. An incoming method must exactly match a supported version 1 template. A proposed answer has to give the expected actions for included, separate and unknown cases. The host checks the rule and computes both quantities locally. Only `include_once` and `exclude_once` are supported. No remote text becomes an executable instruction or a new saved method.

## Split a plan across two reviewers

1. Resume a saved conversation with an objective. Load its task state and keep the goal aligned with the objective.
2. In the plan controls choose **Prepare two offline reviews**. The existing local planner proposes one plan. Elysia validates it, then prepares an order question and an evidence question if the operations are supported. It makes no reviewer calls.
3. Inspect the separate questions. These use generic operations, per-question IDs and limited structural information. They omit the raw objective, constraints, history and source text. Even the operations can reveal information. Copy only the question you intend each reviewer to see. Any disclosure to a service you choose is outside Elysia's control.
4. Paste both JSON answers and choose **Check both replies locally**. Elysia checks each role and presents advice from its own vocabulary. A reviewer can defer. Advice cannot change a task, approve an action or execute a step.

The pair belongs to one task snapshot. A successful check consumes both tickets together. An invalid paste can be corrected. Each answer has a 768-byte limit. Prepare a new pair after 15 minutes, a conversation or checkpoint change, another preparation for that conversation, or a restart. The dashboard holds at most 32 pending pairs in memory. The IDs correlate answers and cannot establish who wrote them, their independence or the truth of the advice.

## Take current facts with you

In the saved facts controls expand **Take your current facts with you**, select **Download current facts**, then confirm. Keep the downloaded plaintext JSON private, including any copies in synced download folders. This contains current restricted statements, IDs, revisions, operation, approved labels and checksums. It omits chat, documents and previous statements. The host refuses incomplete exports over 5,000 facts or 4 MiB. The offline reader `portable_facts.read_current_facts` validates structure and checksums without writing to memory. Checksums cannot establish authorship. Full restoration and importing approvals are outside this format.

## Reproduce the routing comparison

Run `python -m pytest -qs tests/test_guided_comparison.py` with the development dependencies. Three synthetic cases cover painting, farming and teaching. Each mode receives the same five turns per case, including a repeat, a correction and a rephrasing. Each uses a fresh local store and scripted replies through the dashboard. The assertions cover exact quotations, revisions, omitted unrelated facts, no tool execution and generation counts.

| Mode | Turns | Scripted generations |
| --- | ---: | ---: |
| Ordinary | 15 | 15 |
| Two fresh selections | 15 | 30 |
| Guided | 15 | 18 |

The six eligible repeats saved twelve generations relative to always asking two workers. Ordinary chat still used the fewest generations. Inventory lookups and host work are excluded. This measures the routing rule only. Real model accuracy, latency and energy use require separate trials.

## Scope and next evidence

This is a local implementation of the owner direction in [#232](https://github.com/MsElysia/Elysia/issues/232) and [#234](https://github.com/MsElysia/Elysia/issues/234). It uses the existing conversation, memory, review, composition and permission paths. One reusable rule, one plan and one fact review can each be checked without a provider account. The operator chooses the workflow. No background discovery, provider activation, direct peer connection, model training, paid compute or permission change is included.

Before expanding to automated routing, compare the same unseen tasks under one worker, fixed review and guided review. Record incorrect reuse, omissions, unnecessary questions, disclosure, elapsed time and cost. Include restarts, model replacement, source corrections and contradictory answers. Use the existing outcome store for verified feedback only. Keep a manual override. For future multi-step work, invalidate only descendants of changed evidence, bound retries and stop at an unresolved prerequisite. Require separate operator decisions for any new transport or spending. A peer should be replaceable without moving the owner's private memory.

## Host behavior

- The authenticated loopback POST /api/chat accepts use_local_model=true and coordination set to facts, guided or draft. Omit coordination for ordinary chat. Direct review requests with other fields beyond message, conversation_id and disabled tool controls are rejected. Clear calculator and document grants before reviewing.
- Every generation uses the existing local destination projection, strict Ollama client, prompt byte limit and conversation constraint guard. For fresh paired calls both configured tags must keep distinct, stable local digests on every observed inventory, including each worker's own lookup. These observations do not lock the Ollama process against a concurrent model replacement.
- Fact review refuses missing, ambiguous, partial, document or shortened evidence. The host maps integer selections to the original rows and validates citations. It rechecks the matching fact set during review and inside the existing storage guard before saving the answer. This protects against newly matching facts as well as edits to selected sources. Document retrieval takes place only at the initial lookup.
- The ordinary conversation store retains the user message, accepted answer, message kind and applicable source references. Some refusals retain the user's question. Per-stage roles, model names and prompt byte counts are in the response only. No fact, model preference or permission is written from a model answer.
- Use Start or Resume before sending to another conversation. Navigation clears one-message choices. Delayed chat replies, history loads and checkpoint responses cannot replace the new conversation's view. Requests already sent can still finish and save results to the original conversation.

## Rephrasing an approved alias

If you approved `boathouse door color`, chat can match “What is the color of the boathouse door?” The two groups of words on either side of “of” must form one complete approved alias when reversed. Word order within each group stays fixed. Literal matches take priority within each link. This English pattern handles simple questions and an optional matching “for project paloma” suffix on scoped facts. It does not infer synonyms or save new associations.

For this match the evidence retains the original `matched_alias` and adds `match_form=attribute_of_subject`. Corrections invalidate the previous revision’s approval. A document still requires a verified managed copy and an approved receipt. Ordinary document search stays literal. The pattern is a retrieval hint only. A phrase with multiple possible meanings still needs source review.

## Measuring ordinary citation checks

From the repository root run `python -m scripts.benchmark_citation_coverage`. Each result is the median of seven single checks after one warm-up on synthetic in-memory facts. The test excludes disk access, model generation and the initial prompt. Compare on the same machine with the same script on each revision.

The plain case has no approvals. The sparse and dense cases each have one unrelated approval. In the dense case all records share the question's topic. The conflict case must reject a partial citation when the last record carries a matching approval.

Citation verification still checks source eligibility, shared phrases and project ambiguity against the current snapshot. It skips ordering and fitting a fresh prompt after those checks. Initial retrieval and coordinated review still build their normal evidence bundles.

## Independent checks

From the repository root with the existing dashboard dependencies, pytest and Node available, run these checks.

```text
python -m pytest -q tests/test_intelligence_coordinator.py tests/test_coordinator_freshness.py tests/test_approved_phrase_variants.py tests/test_review_labeled_facts.py tests/test_ordinary_phrase_coverage.py tests/test_ordinary_labeled_facts.py tests/test_citation_cost.py tests/test_control_panel_restricted_runtime.py tests/test_chat_constraint_propagation.py tests/test_destination_context_contract.py
node --test tests/test_chat_navigation_ui.js
```

The tests use disposable memory and the actual Flask routes, with simulated Ollama responses and a Node harness for the rendered JavaScript. No live inference or Windows installation is required. For a separate native check, record source SHA, installed model tags and digests, timing, refusals, source revision and reopen behavior using synthetic data. Keep model quality results separate from host checks. See #234 for the acceptance sequence and #266 for the separate comparison experiment.
