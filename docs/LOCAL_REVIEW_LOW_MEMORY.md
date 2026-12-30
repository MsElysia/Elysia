# Local chat and review on a memory-limited computer

The contained dashboard can use one installed model for everyday chat and a second for deliberate checks. No paid key is needed. This candidate adds an opt-in request to unload models after generation and a way for the local reviewer to explain why it withheld a draft.

## Example for an isolated acceptance run

Only use models the operator has already installed and authorized. An example for a disposable PowerShell session running the candidate is below. These values are process settings. They do not install software, start Ollama or change the release.

```powershell
$env:ELYSIA_LOCAL_MODEL = 'qwen3:0.6b'
$env:ELYSIA_LOCAL_REVIEW_MODEL = 'llama3.2:3b'
$env:ELYSIA_LOCAL_LOW_MEMORY = '1'
```

Use the existing contained dashboard in that session. Refresh the model status. A missing reviewer leaves the ordinary local path available when the primary is ready. A selected reviewer must have a distinct local model identity. No automatic choice of peer is made for the example primary.

| Choice for this message | Expected model use | What the host checks |
|---|---|---|
| Ordinary chat | Primary | Existing chat and evidence rules |
| Cross-check saved facts | Primary and reviewer independently select sources | Agreement, source coverage and current revisions |
| Write and review a draft | Reviewer creates a checklist, primary writes, reviewer judges | Complete structured responses, current settings and local identities. Approval is advisory. |

On rejection the reviewer may flag a missed requirement, unsupported claim or uncertainty. Elysia shows fixed guidance. The rejected draft stays out of the answer and history. No extra inference, tool use or escalation follows. Ask for a separate review if useful. A reviewer agreeing cannot establish that a draft is true.

## Memory and quality tradeoffs

Only the literal setting `1` requests [immediate unloading](https://docs.ollama.com/faq) after each generation through the shared LocalOllama client. This can increase reload latency. It cannot guarantee peak RAM usage, especially with simultaneous clients. The setting preserves the normal context and generation limits. It also requests [non-thinking output](https://docs.ollama.com/capabilities/thinking) for JSON from the exact `qwen3:0.6b` tag only if the local metadata advertises both Boolean choices. Otherwise the server keeps its thinking default. No other model receives that override.

Compare identical synthetic tasks with and without the setting. Record completion, omissions, elapsed time, generations, memory use and corrections. Include an unseen task, an unsupported number, a missed exclusion and an unavailable peer. Check a new chat after restart. If reloads time out or quality drops, restore the previous settings. Exiting a disposable shell discards its process settings. Live model quality and Windows performance still need measurement.
