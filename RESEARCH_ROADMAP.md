# Research roadmap

Each stage has a decision. Follow the [public tracker](https://github.com/MsElysia/Elysia/issues/338) for proposals and [engineering roadmap](https://github.com/MsElysia/Elysia/issues/232) for implementation. These are research milestones, not dispatches.

| Stage | Evidence needed | Decision |
| --- | --- | --- |
| 1. Reproduce | Repeat [the offline example](EXPERIMENTS.md) and explain discrepancies, including failures. | Correct the accounting before comparing designs. |
| 2. Simplify | Compare the latest approved facts alone with recomputation and selective reuse on unseen edits. Include setup, recovery, verification and failures. | Keep a more complex design only where its benefit survives the full comparison. |
| 3. Switch readers | Repeat with distinct authorized readers and controlled source withdrawal. Separate simulated adapters, real models and host recovery. | Reject stale citations, disclosure or duplicate work. |
| 4. Test coordination | Run challenges 004, 005 and 007 with the same constraints and blinded scoring. | Identify tasks where an additional reviewer improves verified outcomes. |
| 5. Test transfer | Try 003, 009 and 010 with independent synthetic projects, held-out tasks and revocation. | Retain only methods that transfer without exposing records or overriding permission. |

## Publish a result

Use the [replication form](https://github.com/MsElysia/Elysia/issues/new/choose). Give the revision, environment, inputs, budget, baseline, stopping rule, complete counts, limitations and an independent way to check your conclusion. Keep failed attempts visible. Credit contributors with their consent. Follow the [contribution guide](CONTRIBUTING.md) before sharing code or datasets.

[Architecture](https://github.com/MsElysia/Elysia/issues/226) · [Continuity](https://github.com/MsElysia/Elysia/issues/234) · [Ten challenges](OPEN_QUESTIONS.md) · [Citation metadata](CITATION.cff)
