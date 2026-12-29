# Settings package for Elysia maintainers

These proposed files are inert in Git. They are separate from the application. Check [live rules](https://github.com/MsElysia/Elysia/settings/rules) before importing anything. Never replace existing protections, add bypasses or grant a new account access to make a rule pass.

1. Review [Actions settings](https://github.com/MsElysia/Elysia/settings/actions). Require approval for all external contributors before authorizing outside code intake. Review each revision before allowing jobs. Keep auto-merge off.
2. In Rules → Rulesets, use the JSON import option. Inspect branch targets and enforcement before creating each rule. [protect-development-history.json](protect-development-history.json) rejects deletion and force pushes to canonical and staging. It preserves ordinary fast-forward staging handoffs.
3. [review-main.json](review-main.json) requires a PR, one approving review, stale review dismissal and resolved conversations. It rejects deletion and force pushes. Confirm a different eligible reviewer can approve owner-authored changes before enabling it. Different chats sharing one account cannot supply this approval.
4. [review-canonical.json](review-canonical.json) adds the same PR review requirements for canonical. Before activation reconcile any in-flight direct fast-forward handoffs with the PR-only route and confirm a second eligible reviewer. Use together with the history rule. No required check is removed. Keep actual check requirements and independent offline evidence.
5. Confirm each rule is active and matches its intended branch. Verify the merge panel on an existing open PR without merging. Record any differences in [the tracker](https://github.com/MsElysia/Elysia/issues/338). Do not push experimental changes to protected branches.
6. [topics.json](topics.json) contains suggested repository topics. Add them through the repository About panel, preserving existing topics. Suggested description: “Local-first AI coordination, source-linked memory and research on verifiable handoffs across models.”

The [public proposal tracker](https://github.com/MsElysia/Elysia/issues/338) uses ordinary Issues. If enabling Discussions, keep a single link to the workshop thread and direct actionable submissions to the forms. Private security reports belong in a confidential channel.
