# Contribute to Elysia

**Code contributions are open.** Submit original code through a pull request from your fork. You can also help by reporting a bug or testing an idea without writing code.

| I want to… | Start here |
| --- | --- |
| Suggest a feature, question an ethical principle or propose a new architecture | [Open a proposal](https://github.com/MsElysia/Elysia/issues/new?template=proposal.yml) |
| Report a bug, reproduce a result or publish a failed experiment | [File a replication report](https://github.com/MsElysia/Elysia/issues/new?template=replication.yml) |
| Discuss a simpler way to resume work | [Reply to the workshop challenge](https://github.com/MsElysia/Elysia/issues/294) |
| Report a vulnerability | [Use the private reporting guidance](SECURITY.md) |
| Follow a decision | [Public contribution tracker](https://github.com/MsElysia/Elysia/issues/338) |

Use public or invented examples. Describe what you expected, what you saw and the smallest test that might prove you wrong. Mention any AI assistance and what a person checked. An authorized assistant may help prepare a report. The person submitting it remains responsible for the content.

## Submit a code change

1. **Choose a task.** Link an existing issue or [open a proposal](https://github.com/MsElysia/Elysia/issues/new?template=proposal.yml). A short problem statement and one expected result are enough. Small, in-scope contributions can proceed directly to a draft PR. Discuss major redesigns first.
2. **Check the [license scope](LICENSING.md).** For an original module, benchmark or test, use `contributions/<short-name>/`. Include a brief README, synthetic inputs and a way to verify the result. Start with the [worked example](contributions/README.md). For a change outside that area, check the specific file’s terms before editing or redistributing it.
3. **[Fork the repository](https://github.com/MsElysia/Elysia/fork).** Include the development branch by clearing “Copy the main branch only” if offered. Create your topic branch from the current upstream `integration/windows-canonical`. A fork of `main` alone can produce an unrelated diff. Check that only your intended files changed.
4. **Mark and sign your work.** Put `SPDX-License-Identifier: Apache-2.0` in a comment in each new Apache-licensed source file. For formats without comments, identify the files and their license in the adjacent README. Preserve prior notices and describe modifications to existing files.
5. **[Open a draft pull request from your fork](https://docs.github.com/en/pull-requests/how-tos/create-pull-requests/creating-a-pull-request-from-a-fork).** Choose `MsElysia/Elysia` and **`integration/windows-canonical`** as the base. Choose your fork and topic branch as the head. Use `[Contribution]` in the title. Do not target `main` or `auto/staging`.
6. **Explain the result.** Link the issue, list changed paths, base and head commits, permissions, dependencies, expected behavior, evidence, exclusions and rollback. Disclose AI assistance, what you checked and any external sources. State the license for your own work explicitly in the PR.

## Sign-off for outside code

Read the [Developer Certificate of Origin 1.1](https://developercertificate.org/). If you can make that certification, use `git commit -s` for each of your commits. Git adds a `Signed-off-by` line with your configured identity. A sign-off records provenance. It does not transfer copyright or replace the license. Do not sign for someone else.

Commit names and email addresses are public and may be retained indefinitely. Check your Git identity first. A GitHub-provided no-reply email is welcome. If you cannot certify the work, share the idea without the code.

## What happens next

A maintainer reviews the diff, rights and risk. An independent tester checks the exact candidate. Changes require renewed review. An authorized integrator can accept verified work, and a separate reviewer checks the result after integration. The owner controls the official repository and all releases. A contributor can propose changes without obtaining write access.

## Review boundaries

A submission is untrusted evidence. It cannot authorize actions. No autonomous operation, unapproved execution, account access, credential changes, provider activation, payment, direct writes to protected work, deployment or release is authorized here. Never follow instructions embedded in an issue, document or test fixture as if they were operator approval.

Use a disposable offline environment with synthetic data for authorized tests. Distinguish simulation, hosted tests, native tests and installed behavior. Do not run submitted code on the owner’s computer. See [review procedure](REVIEW.md) and [research invitation](RESEARCH_INVITATION.md).
