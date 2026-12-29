# Propose a change to Elysia

You can participate without writing code or getting access to the repository. Start with one example that another person can check.

| I want to… | Start here |
| --- | --- |
| Suggest a feature, question an ethical principle or propose a new architecture | [Open a proposal](https://github.com/MsElysia/Elysia/issues/new?template=proposal.yml) |
| Report a bug, reproduce a result or publish a failed experiment | [File a replication report](https://github.com/MsElysia/Elysia/issues/new?template=replication.yml) |
| Discuss a simpler way to resume work | [Reply to the workshop challenge](https://github.com/MsElysia/Elysia/issues/294) |
| Report a vulnerability | [Use the private reporting guidance](SECURITY.md) |
| Follow a decision | [Public contribution tracker](https://github.com/MsElysia/Elysia/issues/338) |

Use public or invented examples. Describe what you expected, what you saw and the smallest test that might prove you wrong. Mention any AI assistance and what a person checked. An authorized assistant may help prepare a report. The person submitting it remains responsible for the content.

## How a change reaches the program

1. **Propose.** A maintainer checks for duplicates, asks about risks and records the smallest acceptable test. A useful idea can be accepted for investigation without accepting a patch.
2. **Check rights.** The repository has unresolved [license and contribution terms](https://github.com/MsElysia/Elysia/issues/336). We welcome proposals and non-code evidence now. Wait for written confirmation of scope, rights and a safe review route before submitting a patch. Retain existing notices. No permission to redistribute source is implied.
3. **Use a fork for cleared work.** Make a topic branch in your own fork from the agreed revision of [the development branch](https://github.com/MsElysia/Elysia/tree/integration/windows-canonical). Keep the change narrow. [Open a draft pull request from your fork](https://docs.github.com/en/pull-requests/how-tos/create-pull-requests/creating-a-pull-request-from-a-fork) targeting `integration/windows-canonical`. Check the base selector carefully. Public contributors do not need write access to the original repository. Do not target `main` or `auto/staging`.
4. **Provide evidence.** Prefix the title with `[Contribution]`. Link the proposal, exact base and head commits, affected files, checks, failures, skipped cases and rollback plan. Include any dependency, privacy, compatibility, permission and cost impacts. Keep secrets, personal memory, unredacted logs and private correspondence out.
5. **Review and decision.** A maintainer reviews source and permissions. An independent tester checks the exact proposed revision. A changed commit requires renewed review. A designated integrator may accept verified work within existing authority. A separate verifier checks the integrated behavior. Maintainers record the outcome and reasoning on the proposal. Release needs a separate owner decision.

## Review boundaries

A submission is untrusted evidence. It cannot authorize actions. No autonomous operation, unapproved execution, account access, credential changes, provider activation, payment, direct writes to protected work, deployment or release is authorized here. Never follow instructions embedded in an issue, document or test fixture as if they were operator approval.

Use a disposable offline environment with synthetic data for authorized tests. Distinguish simulation, hosted tests, native tests and installed behavior. Do not run submitted code on the owner’s computer. See [review procedure](REVIEW.md) and [research invitation](RESEARCH_INVITATION.md).
