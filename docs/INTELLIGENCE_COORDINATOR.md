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

## Host behavior

- The authenticated loopback POST /api/chat accepts use_local_model=true and coordination set to facts or draft. Omit coordination for ordinary chat. Direct review requests with other fields beyond message, conversation_id and disabled tool controls are rejected. Clear calculator and document grants before reviewing.
- Every generation uses the existing local destination projection, strict Ollama client, prompt byte limit and conversation constraint guard. Model tags must have distinct local digests. Inventory is checked between stages and before return. These observations do not lock the Ollama process against a concurrent model replacement.
- Fact review refuses missing, ambiguous, partial, document or shortened evidence. The host maps integer selections to the original rows, validates citations and checks primary storage again under the existing assistant-commit guard. Model prose cannot replace the stored statement.
- The ordinary conversation store retains the user message, accepted answer, message kind and applicable source references. Some refusals retain the user's question. Per-stage roles, model names and prompt byte counts are in the response only. No fact, model preference or permission is written from a model answer.
- The control resets on dispatch or conversation change. A delayed coordinated reply cannot switch a user back into another conversation. An accepted result can still be saved to the original conversation.

## Independent checks

From the repository root with the existing dashboard dependencies, pytest and Node available, run the following command.

```text
python -m pytest -q tests/test_intelligence_coordinator.py tests/test_control_panel_restricted_runtime.py tests/test_chat_constraint_propagation.py tests/test_destination_context_contract.py
```

The tests use disposable memory and the actual Flask routes, with simulated Ollama responses and a Node harness for the rendered JavaScript. No live inference or Windows installation is required. For a separate native check, record source SHA, installed model tags and digests, timing, refusals, source revision and reopen behavior using synthetic data. Keep model quality results separate from host checks. See #234 for the acceptance sequence and #266 for the separate comparison experiment.
