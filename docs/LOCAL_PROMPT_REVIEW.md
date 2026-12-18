# How Elysia prepares a second opinion locally

December 18, 2026 · Development candidate for [#232](https://github.com/MsElysia/Elysia/issues/232), [#234](https://github.com/MsElysia/Elysia/issues/234) and [#262](https://github.com/MsElysia/Elysia/issues/262)

The local agent should do the work of asking a precise question. A second model often needs only the part of the problem it can help with. Keep intent, source documents, personal history and the decision about what to disclose on the operator's computer.

## Try the candidate

In the contained dashboard, open **Plan & Progress**, enter a synthetic goal and choose **Propose plan** using the existing authorized local workflow. After a successful supported proposal, expand **Preview two AI review prompts**. The first model remains local. The previews require no additional inference and send nothing. Neither draft can grant permission, execute a tool or write to memory.

For example, a private comparison of supplier quotes can become two different questions.

| Reviewer | Receives | Question |
|---|---|---|
| Planner | Find evidence → extract records → sum amounts, with numbered prerequisites | Which dependency should be checked first? |
| Independent checker | The distinct operation types, sorted without step order, counts or dependencies | Which error could undermine the result, and how could we detect it independently? |

The local planner retains the actual request, including exclusions. An outside reviewer cannot certify a price, an exclusion or factual correctness from these structural drafts. Local checks against the original evidence still matter. No external send, automatic reply import, promotion or execution is implemented.

## Ideas recovered from the project

| Earlier direction | Application |
|---|---|
| March–April 2026 design discussions on local routing and a distinct prompt for each job | Use the existing planner, orchestrator and critic profiles. Keep the local controller responsible for disclosure. |
| May 2026 proposals for structured replies, prompt evaluation and a local vault | Record the profile versions and preview byte count locally. Separate model suggestions from verified evidence. Keep unselected information out by construction. |
| [September communication rules](https://github.com/MsElysia/Elysia/blob/136932ad7974d1349d96ea41acbdb3d67759d646/elysia_collective_seed/communication_protocol.md) and [federation proposal](https://github.com/MsElysia/Elysia/blob/136932ad7974d1349d96ea41acbdb3d67759d646/elysia_collective_seed/federation_protocol.md) | Give each reviewer only its own inputs. Keep the two perspectives independent. An approved derivative would still need separate permission to leave the host. |
| [#95](https://github.com/MsElysia/Elysia/issues/95), [#150](https://github.com/MsElysia/Elysia/issues/150), [#189](https://github.com/MsElysia/Elysia/issues/189) and [#191](https://github.com/MsElysia/Elysia/issues/191) | Preserve source links locally. Ask the smallest question that could change a decision. Allow deferral. Prefer a deterministic check whenever it can settle the issue. |
| [#226](https://github.com/MsElysia/Elysia/issues/226) and [#88](https://github.com/MsElysia/Elysia/issues/88) | Compare single and combined methods at equal budgets. Track which method resolved a real problem. Treat repeated passes on one model as correlated. |

## What changed

| Commit | Scope |
|---|---|
| [43873289](https://github.com/MsElysia/Elysia/commit/43873289eb9799055fe220cd0a7255f0989fa5e5) | Earlier fixture and corrected-evidence test across two model names on one local adapter. |
| [4a5d715c](https://github.com/MsElysia/Elysia/commit/4a5d715c491ad4192b2d424912595521eaa52216) | Omit the store identity from newly assembled memory bundles. Remove that field from older bundles before prompting, recompute the digest of the resulting view and preserve the host copy. |
| [80b406c0](https://github.com/MsElysia/Elysia/commit/80b406c0556f69f189145aaf56461ed76561109f) | Preserve local worker selections through parallel comparison. A missing pair or weak historical performance cannot add a cloud worker to a comparison. Repeated local passes are labeled. Withhold local answers from remote judges. |
| [e6273829](https://github.com/MsElysia/Elysia/commit/e62738297236ba41e21e9cab467e882bd40f57a8) | Refuse oversized objectives before planning or saving a partial objective. The existing limit is 800 characters. Flag a replan containing a blocked permission phrase instead of supplying truncated log text. |
| [b9e0ff6e](https://github.com/MsElysia/Elysia/commit/b9e0ff6ee3c0f4db0d48f7953bca6b24e1ce5d31) | Generate and display separate review drafts on the existing local proposal path. Bind the plan to its goal and conversation. Ignore late responses after a switch. |

**Privacy limits.** A plan's shape can still be identifying. The review builder uses a closed vocabulary and validated dependencies. Unknown operations, lossy dependencies or a draft over 4,096 UTF-8 bytes suppress both previews. The UI requests drafts explicitly. The API still returns the original proposal to the local dashboard. Never export that full response. Removing the storage path does not scrub personal information from a user's words, evidence, files or conversation. The original contained remote-denial policy stays in place.

**Routing limits.** The separate orchestration broker is distinct from contained chat. Explicit mixed-provider routes, other routing paths, model endpoints and provider configuration still require their own review. A provider label alone does not prove a loopback endpoint. This candidate supplies no per-provider export permission and no general-purpose redactor. A model could encode information even in an allowed pattern of steps. No live external route was tested.

## Verification and next decisions

The base was [b6032b04](https://github.com/MsElysia/Elysia/commit/b6032b041a2c2d1244921ee5ff48a16d36d1eb78). A Linux source subset with Git blob checks, Python 3.12, Node 24, isolated storage, mocked adapters, extracted dashboard functions and a simulated DOM passed 74 focused Python tests plus two UI scripts and ten task-builder cases. These are component checks. They do not establish native Windows, full Flask or browser operation, actual model quality or live cooperation across providers.

Run the focused tests in an isolated checkout with the repository test dependencies. Set the import path to the repository root and its tests directory. These commands use a POSIX shell.

```sh
PYTHONPATH=.:tests python -B -m unittest -v \
  test_plan_review_previews test_parallel_route_privacy test_plan_goal_fidelity \
  test_destination_context_contract test_stale_model_context test_structured_memory_answer \
  test_local_memory_chat_pilot test_resumed_model_payload test_resumed_document_totals
node tests/test_plan_review_preview_ui.js
node tests/test_strategy_recommendation_ui.js
node tests/test_task_builder_activation.js
```

The isolated run included only imported modules, using a namespace package to avoid normal application startup. A developer checkout with full package startup can have additional dependencies. In a separate legacy routing check, the healthy serial fixture expects model alias `mistral`. The default `mistral:7b` mismatch also occurred on the base. Eight selected legacy checks passed with the fixture alias. Their count is excluded above.

1. Reconcile active work via #212 and #233. Test each prospective integration at its exact revision. No bulk merge. Leave the branch unpromoted or revert only the selected commits in reverse order for rollback.
2. Test two distinct offline adapters with the same synthetic current evidence, changing provider and revision mid-task. Re-evaluate allowed fields on every attempt. Fail on any disallowed content in a payload, fallback or log. The current role previews do not establish this #234 proof.
3. Before accepting outside replies, validate the exact role, schema, permitted choices and evidence revision. Have the host reject stale results and hand unresolved questions back to the operator. Demonstrate that no reply can grant authority.
4. Compare a direct model call, a locally prepared prompt and a second independent review on held-out tasks across professions. Track omitted constraints, verified outcomes, disagreements, total bytes or tokens, time, retries, cost and corrections. Link versioned feedback to verified receipts. Keep the simpler prompt on a tie. Do not optimize from raw private logs or count host recovery as model success.
