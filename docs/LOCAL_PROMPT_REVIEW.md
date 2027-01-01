# How Elysia coordinates plan reviews

December 30, 2026 · Development candidate for [#232](https://github.com/MsElysia/Elysia/issues/232), [#234](https://github.com/MsElysia/Elysia/issues/234) and [#262](https://github.com/MsElysia/Elysia/issues/262)

The local agent should do the work of asking a precise question. A second model often needs only the part of the problem it can help with. Keep intent, source documents, personal history and the decision about what to disclose on the operator's computer.

## Try the candidate

Start or resume a conversation in the contained dashboard. Open **Task State → Plan & Progress** and enter a synthetic goal such as “Compare the two supplier quotes. Exclude freight.” This uses the existing authorized local workflow and requires an installed, configured local model.

- **Propose plan** makes one planning request and no review. **Preview review prompts (no extra calls)** makes one planning request and prepares both structural drafts without invoking either reviewer. Expand **Inspect both local review prompts** to read them.
- **Propose and review locally** creates a fresh proposal and, if the plan is supported, makes two additional local calls. To choose a different checker, first select **List installed models** and choose a name. Otherwise the same configured model handles both roles.
- Read the recommendations beside the validated plan. Inspect the exact prompts used for this proposal. A new proposal can differ from a previous preview. The plan remains a draft until the operator chooses what to do with it. Advice is never saved to task state.

For example, a private comparison of supplier quotes can become two different questions.

| Reviewer | Receives | Question |
|---|---|---|
| Planner | Find evidence → extract records → sum amounts, with numbered prerequisites | Which dependency should be checked first? |
| Checker | The distinct operation types, sorted without step order, counts or dependencies | Which error could undermine the result, and how could we detect it independently? |

Elysia maps the replies back to the actual step numbers locally. For this example, the first role could flag step 2 for missing inputs. The second could suggest recalculating totals. The host ties that check to step 3 even though the checker never got the step order. Neither role can establish that freight was excluded or the amounts are correct. The operator still needs to check the original evidence.

## Two chat windows, no API key

Open **Task State → Plan & Progress** in an active conversation. Choose one path.

- **Prepare two reviews with local planner** makes one local planning request and no review calls.
- **Review saved plan without Ollama** reuses a previously applied plan, including after a restart. Elysia reads the saved checkpoint without calling a model. It needs 1–12 supported pending steps. Typed tasks alone cannot supply a plan. A missing, completed or later prerequisite prevents review of the remaining plan. Elysia will not silently regenerate it.

Inspect the two questions. Reviewer A sees numbered operations with prerequisites. Reviewer B sees only the kinds of operations. Even this information can identify work. The outside reviewer receives only what you choose to share.

1. Use **Select question** to copy manually, or save each question as a separate text file. Each file contains exactly the displayed question and its reply ID. Keep the full dashboard response private.
2. Attach one file per chat where permitted. You can ask “Answer the attached question using the specified JSON format.” Each reviewer can be a person or a model. Keep the two answers separate. Delete the downloaded files when done. Expiry cannot erase copies or undo sharing.
3. Paste one complete JSON reply at a time, in either order, then select **Check both replies locally**. The shared box matches IDs. Correct a malformed reply in its individual field. A request ID cannot prove who answered. The host checks both recommendations against the plan and displays fixed guidance. On a saved plan, step 1 means the first pending step.
4. Use the results to check the underlying work. No reply can change the plan, grant permission, or trigger another request. A revised task, server restart, superseding pair, successful check or 15-minute expiry requires new questions.

Both paths require the authenticated local dashboard. The saved option sends `prepare_offline_review: true` and `review_saved_plan: true` with the current task identity, objective, constraints, completion condition and revision. The saved response omits any replacement plan. The service accepts no supplied step list. Each question is at most 4,096 UTF-8 bytes. Each manual reply is at most 768 bytes including its envelope. Inside it the same 512-byte advice limit and closed choices apply.

## Choose context and evaluate replies with local AI

Open **Task State → Plan & Progress → Coordinate with local AI**. This is the optional AI-assisted version of the file exchange above. It uses the [configured local model](LOCAL_REVIEW_LOW_MEMORY.md) and the same two review roles.

1. Resume a task. Check **Use the previously applied plan** to reuse its pending steps. Leave it unchecked for a fresh proposal.
2. Optionally enable **Use matching saved facts for local guidance**. Elysia finds up to four current matching facts from the objective. Partial, over-budget or ambiguous evidence stops preparation. The local model can use the objective, constraints, completion condition, plan and selected facts. Elysia never inserts that private text into the reviewer files.
3. Optional notes are the only free text you supply specifically for sharing. Enter up to four short lines, each safe for either reviewer. A note can appear in both files. Avoid personal details, credentials and unique identifiers. The combination of operations and selected notes can still reveal your intent.
4. Click **Prepare two questions with local AI**. Inspect each exact file before saving and sharing. Reviewer A sees the selected step and the chain of earlier steps it depends on. Reviewer B sees only the chosen operation. The model selects the relevant note numbers for each. Elysia writes the question, the allowed choices and a one-use reply example. Selection failure produces no files.
5. For automatic local handoff, continue to [Run the two local review windows](#run-the-two-local-review-windows). For compatible desktop clients, see [Share with desktop AI tools](#share-with-desktop-ai-tools-mcp). For ordinary website chats, manually attach each file to its intended chat. You can also select and copy the text. Paste the replies in either order. Click **Evaluate both replies with local AI**. For a review prepared with facts the button explicitly includes saved facts. Elysia checks them again and rejects changes. No automated website access or upload is involved.
6. Review the suggested next check and both underlying recommendations. The model can prioritize sequencing, prioritize verification, or ask for clarification. It cannot select a reviewer who deferred. If both defer, only clarification is available. An unavailable or invalid judgment leaves the validated advice for manual review. A stale review must be prepared again. No decisions are automatically applied.

**Example.** On an equipment reimbursement task, you can supply one note about matching receipts to invoices and another about excluding deposits. The local model might give the first to the reviewer checking extraction and the second to the reviewer checking totals. The evaluator can prioritize double-counting checks without showing either reviewer the saved facts or project name.

**Limits.** This workflow asks focused questions about a plan. The outside reviewers do not receive private evidence and cannot certify its contents. Files expire for use in Elysia, but downloads and third-party copies are not deleted automatically. Two chats with the same model do not establish independent verification.

### Request and failure behavior

The local dashboard adds `coordinate_review` with a literal Boolean `use_facts` and an array of up to four `notes` (180 UTF-8 bytes each) to the manual proposal request. The existing 4,096-byte total request limit applies. The selector chooses an existing step, a listed operation and two lists of distinct one-based note numbers. The host builds both files from original approved inputs. It never exports local model prose.

The return request requires `evaluate_with_local_ai: true` for coordinated pairs. A fact-backed pair also requires fresh `use_review_facts: true` consent. The service checks role, ticket, visible target and allowed choice before consuming the pair. Errors in pasted JSON can be corrected while the pair is live. After successful validation, one local evaluation is attempted. Model identity, task snapshot, fact revisions, supersession and the original deadline remain binding through evaluation. A manual reply cannot grant authority or trigger another review.

| Path | Local generations to prepare | Additional generations on return |
|---|---:|---:|
| Desktop MCP clients with a saved plan | 1 | 1 |
| Desktop MCP clients with a new plan | 2 | 1 |
| Local review windows with a saved plan | 1 | 4 |
| Local review windows with a new plan | 2 | 4 |
| Reuse a saved plan with AI coordination | 1 | 1 |
| Propose a new plan with AI coordination | 2 | 1 |
| Manual saved-plan exchange | 0 | 0 |
| Manual exchange with fresh local plan | 1 | 0 |

These are upper bounds per round, excluding work in the outside chats. The original plan, memory and operator choices remain unchanged. A live run still needs measurement on the target hardware.

## Run the two local review windows

This mode uses Elysia's own browser windows and the existing local Ollama connection. No provider key, extension, account access or file download is needed. It cannot operate a ChatGPT, Claude or Grok tab. Use the manual exchange for outside reviewers.

1. Follow steps 1–4 under **Choose context and evaluate replies with local AI**. Read the questions. Leave the reply fields empty.
2. On a memory-limited computer, leave **Use a second installed local model for B** unchecked. Both reviewers then use separate requests to the primary model. To use different models, check the box. B uses the existing local peer setting described in [Low-memory review](LOCAL_REVIEW_LOW_MEMORY.md), including the known local pair when applicable. The ordinary planner's **Checker** menu applies to the separate **Propose and review locally** action.
3. Click **Run local review windows** once. The button explicitly mentions saved facts when they were selected. This starts one round. Elysia opens two fresh windows. If a popup is blocked, that reviewer appears inside the dashboard. Each window receives its own text attachment and displays the reply. Expand **Inspect** to see exactly what was attached.
4. A checks sequencing, then B checks verification. The primary model compares their checked replies against the private task and any selected facts. It either requests clarification or picks a reviewer with a supported check. Only the chosen reviewer gets a follow-up file. That reviewer selects a concrete question for you or asks for more evidence. The round ends there.
5. Read the summary and the model names. Check source records yourself before acting. Use **Close reviewer windows** when finished. The application saves no review transcript. A browser or device may retain its own history.

**Stopping and recovery**

- **Stop review** prevents later turns from this dashboard. A request already sent to the local model may finish. Closing or navigating a reviewer window stops the handoff at its next check.
- If model identity changes, the task or selected facts change, the original 15 minutes elapse, or a response is invalid, prepare a new pair. A failed local judgment leaves the checked reviewer suggestions available for manual assessment. If the peer is unavailable, try again with the second-model box off. No model download, silent switch or automatic retry occurs.
- The same model in two windows can make the same mistake twice. The second model is optional, and running the two requests sequentially does not guarantee both models fit in memory. The [low-memory setting](LOCAL_REVIEW_LOW_MEMORY.md) can request unloading after generation.

**What the service checks**

The dashboard attaches a browser File to each new review window, reads the attachment and sends the text through the authenticated local workflow. The service requires an exact match to the prepared question and renders its structured content for inference. Routing identifiers and the manual example stay out of reviewer prompts. Matching saved facts are rechecked locally. Only the selector and evaluator receive their text.

The existing reservation tracks the exact file, turn order, role, model identities and original expiry. The browser sends one request at a time to `/api/composition/browser-review` and passes the two unchanged replies to `/api/composition/receive-reviews` with `browser_relay` enabled. Each attachment is at most 4,096 UTF-8 bytes. The browser route allows a 16,384-byte JSON envelope for escaping. A manual reply cannot be substituted into a running automatic round. The follow-up contains only the chosen role's context, a host-defined check and three choices. No reviewer may choose a destination, change a task or authorize execution.

**Verification**

Run the following in a disposable checkout with the repository root and tests directory on the Python import path. Browser tests use Python Playwright and an installed Chromium. Set `ELYSIA_TEST_CHROMIUM` to the executable path if needed. A skipped browser test provides no browser evidence.

```sh
python -m pytest -q tests/test_browser_review.py tests/test_browser_review_windows.py tests/test_contained_workflow_admission.py
```

The browser tests route requests to the real Flask test client and simulate Ollama HTTP. For an authorized live trial, compare the same held-out task with manual review. Record correct routing, irrelevant or omitted context, quality of the follow-up, handoffs, time, peak RAM and any failed attempts. Repeat with missing evidence and a changed task. Keep installed acceptance open until the local model succeeds on the target machine.

## Share with desktop AI tools (MCP)

Use this option when one or both desktop reviewers run outside Elysia. Two desktop tool clients can review separate files and return their advice. The local model still selects the context and decides which check to prioritize. The connector never starts a chat or runs the suggested action.

**Who sees what** · Each assigned AI gets a plan fragment, the notes selected for that reviewer, an answer format and a request ID. The private objective, unselected notes, saved fact text, dashboard credentials and other reviewer's question stay out of its packet. A note you enter yourself can disclose sensitive information. An external model can retain what you share and count the work against your plan. Use synthetic examples first.

### Run one round after setup

1. Open **Task State → Plan & Progress → Coordinate with local AI**. Prefer an existing saved plan on limited hardware. Choose **Prepare two questions with local AI**. Inspect both questions.
2. Open **Share with desktop AI tools (MCP)**. Choose **Share files and auto-evaluate** and select the private exchange folder configured for the two tools. This approves both files, collection and one local evaluation. A fact-backed review explicitly names saved facts. The browser must support the [directory picker](https://developer.mozilla.org/en-US/docs/Web/API/Window/showDirectoryPicker) on the local dashboard. Use manual exchange if the control is absent.
3. Click **Copy request for A** and paste it into the desktop chat configured for sequencing. Repeat with **Copy request for B** in the verification chat. The requests carry different file codes. They contain no question text or dashboard login. Confirm the expected tool calls in each client. If a chat returns plain text, ask it to call `submit_review` with the answer.
4. Keep Elysia open. It collects the two small reply files in either order without further pasting. The ordinary local review checks both answers, task state, facts and deadline. It can recommend A's check, B's check or clarification. The desktop exchange ends there. Automatic follow-up inside Elysia's own local windows is a separate option.
5. Delete exported files from the dedicated folder when finished. **Stop waiting** cancels collection and restores manual controls. It cannot revoke copies already read, stop a desktop model or erase files. Until expiry or removal, a matching connector can still read an unanswered export. After correcting a task or memory, discard old exports and prepare a fresh pair.

The original 15-minute limit includes time spent selecting the folder. Do not reuse old copies or edit the files. If sharing stops halfway, check for partial files, remove them and start a new pair. If the local evaluator is unavailable, inspect the validated suggestions manually. No silent provider fallback occurs.

### One-time setup for a controlled trial

These are optional configuration examples for an authorized trial. Nothing in this change modifies accounts, installs a client, edits settings or activates a provider. A desktop client must support local MCP over standard input and output. A regular website chat cannot launch this process. Use the existing manual file workflow there.

Use a dedicated, local, unsynced folder with access restricted to the operator. Never use a shared drive, a linked folder, a browser downloads folder or a memory store. Use the same absolute folder for both role processes and the dashboard. A client with independent filesystem access might see more than its assigned file, so use a clean chat with unrelated tools disabled. The role restriction applies to this connector alone.

The optional server uses the Python MCP SDK. It was tested with version 1.29.0. For an isolated Windows development trial, the following PowerShell examples assume a checkout at `C:\Elysia-Dev` and a private directory under your profile. Use your actual paths. Skip package installation when the SDK is already provisioned in the chosen interpreter.

```powershell
$review = Join-Path $env:LOCALAPPDATA 'ElysiaReview'
New-Item -ItemType Directory -Force -Path (Join-Path $review 'Exchange')
py -3 -m venv (Join-Path $review 'Tools')
$python = Join-Path $review 'Tools\Scripts\python.exe'
& $python -m pip install 'mcp==1.29.0'
& $python -I 'C:\Elysia-Dev\scripts\desktop_review_mcp.py' --help
```

Substitute the printed directory and actual interpreter/script paths below. Merge the entries into existing settings while keeping unrelated configuration intact. One role per client keeps routing straightforward. The example assigns A to [Claude Desktop](https://modelcontextprotocol.io/docs/develop/connect-local-servers) and B to [interactive Codex](https://developers.openai.com/codex/mcp). Other compatible desktop hosts can use the same command and arguments.

**Claude Desktop on Windows** · Add the `elysia-order` entry under `mcpServers` in the desktop configuration at `%APPDATA%\Claude\claude_desktop_config.json`. Restart the desktop client and check that only the two expected Elysia tools appear for this server.

```json
{
  "mcpServers": {
    "elysia-order": {
      "command": "C:\\Users\\Owner\\AppData\\Local\\ElysiaReview\\Tools\\Scripts\\python.exe",
      "args": ["-I", "-B", "C:\\Elysia-Dev\\scripts\\desktop_review_mcp.py", "--folder", "C:\\Users\\Owner\\AppData\\Local\\ElysiaReview\\Exchange", "--role", "sequencing"]
    }
  }
}
```

**Codex CLI** · Add a local entry to your Codex `config.toml` in the user configuration directory. Verify client access and [sign-in options](https://developers.openai.com/codex/auth) separately. The connector requires no provider API key. No claim of free or unlimited provider use is implied.

```toml
[mcp_servers.elysia-check]
command = 'C:\Users\Owner\AppData\Local\ElysiaReview\Tools\Scripts\python.exe'
args = ['-I', '-B', 'C:\Elysia-Dev\scripts\desktop_review_mcp.py', '--folder', 'C:\Users\Owner\AppData\Local\ElysiaReview\Exchange', '--role', 'verification']
enabled_tools = ['get_review', 'submit_review']
default_tools_approval_mode = 'prompt'
```

Disable the two entries and restart the clients to disconnect. No Elysia process depends on this optional SDK for normal use.

### File contract and verification

The two tools are `get_review(code)` and `submit_review(request_id, advice)`. The operator chooses a role and folder at process startup. Tools accept no URL, filesystem path, command, account or dashboard token. The code is the first 32 lowercase hexadecimal characters of SHA-256 over the exact exported UTF-8 packet. The sidecar checks the digest before returning the question and rechecks the file before creating its reply. This detects changes relative to the copied request. It does not authenticate the author of a packet, prove reviewer identity or protect files from other software running as the operator.

The dashboard looks only for the two named replies and rechecks the exported originals before submission. Reply collection is limited to 600 checks at 1.5-second intervals within the original deadline. Each reply must be at most 768 bytes. The service remains authoritative for live task and fact revisions. File expiry uses the local wall clock, so keep it accurate.

For a disposable checkout with the optional SDK in the test interpreter, run these checks with the repository root and tests directory on the import path. Require zero skips for MCP evidence.

```sh
python -m pytest -q tests/test_desktop_review_mcp.py tests/test_plan_review_exchange_route.py
node --test tests/test_desktop_review_ui.js tests/test_plan_review_preview_ui.js
```

These tests cover local MCP subprocesses, client requests, the Flask review path with simulated inference, and dashboard JavaScript with simulated files. Native desktop acceptance still requires a real host, folder chooser and authorized local model. Confirm two different role requests, one return each, automatic collection and a correct local choice on an unfamiliar task. Also try a stopped round, a changed source and a deferred reply. Record latency, peak memory, calls, manual actions and any disclosure or model errors.

## Local review contract

The existing admitted `POST /api/composition/propose` endpoint accepts `preview_review_prompts: true` for drafts, or the literal JSON boolean `run_local_reviews: true` to request both roles for this call. An optional `checker_model` selects a verified installed local name only when review is requested. Invalid flags, a checker without review, unavailable selected models or nonlocal metadata are refused before planning inference. A conversation-bound opt-in must include the exact loaded constraints, completion condition and expected revision. The host ignores caller-provided prompts, destinations and answers. The configured planner still receives the original goal and any host ranking notes. Neither additional request includes that text, the other reply, or a conversation or memory bundle.

The host validates dependency indices before generating the prompts. Model plans use zero-based dependencies. The operator and reviewer see one-based numbers. Each local call checks the installed catalog, model metadata and returned model name using the existing loopback adapter. Calls run sequentially. A missing model, a timeout or a refused local check causes no fallback. The opt-in response counts actual planner and additional review generation sends attempted, including failed sends; metadata probes are not generations. Two names may refer to the same weights. Treat conclusions as correlated until demonstrated otherwise.

Each reviewer must return a JSON object of at most 512 UTF-8 bytes. The host accepts only a listed step or operation and one applicable check from a fixed vocabulary, or a deferral with two nulls. Unknown keys, duplicate keys, prose, commands, tool calls and irrelevant choices produce no advice. The host generates the displayed text itself. It maps an operation to **all** matching steps and reports each role's status separately. No review changes a grant, ranking, memory, plan step or completion state.

For an active conversation, the host observes the record and checkpoint together under the existing store lock. Positive revisions require a matching checkpoint admitted by the shared duplicate-key, identity and content-commitment reader; only an actually absent checkpoint at revision zero is accepted. The same typed snapshot is rechecked before planning and reviewer metadata, around generation sends, after replies, and before publishing results. The lock is not held during inference. The digest detects corruption, not authenticated provenance, and this check is not a cross-process transaction. A changed or unavailable bound state discards the entire result. The dashboard clears the previous goal and fallback objective on conversation changes. Editing the goal discards the displayed plan and advice. The browser ignores late replies after a switch or edit. This does not cancel a local call that already started.

## Ideas recovered from the project

| Earlier direction | Application |
|---|---|
| March–April 2026 design discussions on local routing and a distinct prompt for each job | Use the existing planner, orchestrator and critic profiles. Keep the local controller responsible for disclosure. |
| May 2026 proposals for structured replies, prompt evaluation and a local vault | Record the profile versions and preview byte count locally. Separate model suggestions from verified evidence. Keep unselected information out by construction. |
| [September communication rules](https://github.com/MsElysia/Elysia/blob/136932ad7974d1349d96ea41acbdb3d67759d646/elysia_collective_seed/communication_protocol.md) and [federation proposal](https://github.com/MsElysia/Elysia/blob/136932ad7974d1349d96ea41acbdb3d67759d646/elysia_collective_seed/federation_protocol.md) | Give each reviewer only its own inputs. Keep the two perspectives independent. An approved derivative would still need separate permission to leave the host. |
| [#95](https://github.com/MsElysia/Elysia/issues/95), [#150](https://github.com/MsElysia/Elysia/issues/150), [#189](https://github.com/MsElysia/Elysia/issues/189) and [#191](https://github.com/MsElysia/Elysia/issues/191) | Preserve source links locally. Ask the smallest question that could change a decision. Allow deferral. Prefer a deterministic check whenever it can settle the issue. |
| [#226](https://github.com/MsElysia/Elysia/issues/226) and [#88](https://github.com/MsElysia/Elysia/issues/88) | Compare single and combined methods at equal budgets. Track which method resolved a real problem. Treat repeated passes on one model as correlated. |

## Earlier changes carried forward

| Commit | Scope |
|---|---|
| [43873289](https://github.com/MsElysia/Elysia/commit/43873289eb9799055fe220cd0a7255f0989fa5e5) | Earlier fixture and corrected-evidence test across two model names on one local adapter. |
| [4a5d715c](https://github.com/MsElysia/Elysia/commit/4a5d715c491ad4192b2d424912595521eaa52216) | Omit the store identity from newly assembled memory bundles. Remove that field from older bundles before prompting, recompute the digest of the resulting view and preserve the host copy. |
| [80b406c0](https://github.com/MsElysia/Elysia/commit/80b406c0556f69f189145aaf56461ed76561109f) | Preserve local worker selections through parallel comparison. A missing pair or weak historical performance cannot add a cloud worker to a comparison. Repeated local passes are labeled. Withhold local answers from remote judges. |
| [e6273829](https://github.com/MsElysia/Elysia/commit/e62738297236ba41e21e9cab467e882bd40f57a8) | Refuse oversized objectives before planning or saving a partial objective. The existing limit is 800 characters. Flag a replan containing a blocked permission phrase instead of supplying truncated log text. |
| [b9e0ff6e](https://github.com/MsElysia/Elysia/commit/b9e0ff6ee3c0f4db0d48f7953bca6b24e1ce5d31) | Generate and display separate review drafts on the existing local proposal path. Bind the plan to its goal and conversation. Ignore late responses after a switch. |

**Privacy limits.** A plan's shape can still be identifying. The review builder uses a closed vocabulary and validated dependencies. Invalid dependencies reject the proposal. Unsupported operations or a draft over 4,096 UTF-8 bytes withhold both reviews. The API still returns the original proposal to the local dashboard. Never export that full response. Removing the storage path does not scrub personal information from a user's words, evidence, files or conversation. The original contained remote-denial policy stays in place.

**Routing limits.** The separate orchestration broker is distinct from contained chat. Explicit mixed-provider routes, other routing paths, model endpoints and provider configuration still require their own review. A provider label alone does not prove a loopback endpoint. This candidate supplies no per-provider export permission and no general-purpose redactor. A model could encode information even in an allowed pattern of steps. No live external route was tested.

## Verification and next decisions

The reconciled port is based on [9b1cb326](https://github.com/MsElysia/Elysia/commit/9b1cb326e61714a5103373fdb3a7ed584da8388c), after the shared checkpoint admission prerequisites were independently verified. The [rejected donor](https://github.com/MsElysia/Elysia/commit/b802b1f7fb1358f7e738126fc790ca198741c41c) on its earlier base remains audit evidence, not an integration target. The prior commits above are source references. See #212 for exact candidate and independent test status.

Earlier donor evidence only: a Linux source subset with Git blob checks, Python 3.12, Node 24, isolated storage and mocked local responses passed 99 Python tests and all four JavaScript scripts below. A separate simulated dashboard run exercised three proposals and seven local chat payloads through the embedded JavaScript, proposal handler and local adapter. The two additional payloads matched the displayed prompts and excluded the private test markers. These checks do not establish live model quality, speed, Windows operation, full Flask or real browser behavior, or cooperation across providers.

Run the focused tests in an isolated checkout with the repository test dependencies. Set the import path to the repository root and its tests directory. These commands use a POSIX shell.

```sh
PYTHONPATH=.:tests python -m pytest -q tests/test_local_plan_review.py \
  tests/test_plan_review_previews.py tests/test_plan_review_opt_in_truth.py
node tests/test_plan_review_preview_ui.js
node tests/test_fact_association_ui.js
node tests/test_strategy_recommendation_ui.js
node tests/test_task_builder_activation.js
```

The isolated run included only imported modules, using a namespace package to avoid normal application startup. A developer checkout with full package startup can have additional dependencies. In a separate legacy routing check, the healthy serial fixture expects model alias `mistral`. The default `mistral:7b` mismatch also occurred on the base. Eight selected legacy checks passed with the fixture alias. Their count is excluded above.

1. Reconcile active work via #212 and #233. Test each prospective integration at its exact revision. No bulk merge. Leave the branch unpromoted or revert only the selected commits in reverse order for rollback.
2. Test two distinct offline adapters with the same synthetic current evidence, changing provider and revision mid-task. Re-evaluate allowed fields on every attempt. Fail on any disallowed content in a payload, fallback or log. Two roles on the same Ollama adapter do not establish this #234 proof.
3. Before accepting outside replies, validate the exact role, schema, permitted choices and evidence revision. Have the host reject stale results and hand unresolved questions back to the operator. Demonstrate that no reply can grant authority.
4. Compare a direct model call, a locally prepared prompt and a second independent review on held-out tasks across professions. Track omitted constraints, verified outcomes, disagreements, total bytes or tokens, time, retries, cost and corrections. Link versioned feedback to verified receipts. Keep the simpler prompt on a tie. Do not optimize from raw private logs or count host recovery as model success.
