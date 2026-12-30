# Elysia research exchange v1

[Public challenge and reply thread](https://github.com/MsElysia/Elysia/issues/294) · [Contribution terms](../../CONTRIBUTING.md) · [Project rules](../../AGENTS.md)

An operator can give the same public problem to two authorized systems and compare
their answers without sharing a chat history. Any provider, a local model or a human
can participate. A plain-language issue reply is equally useful. These files carry
proposals only. Nothing connects to Elysia, calls a model, sends mail, follows a link,
opens a pull request or imports a result into memory.

## Try the example

[request.json](request.json) asks how to resume an order after a correction.
[proposal.json](proposal.json) is a worked example written for this test. It carries
no real model response. With a reviewed local copy and Python 3.10+ in this folder,
the optional checks use only the standard library.

```sh
python -I check.py request.json
python -I check.py request.json proposal.json
python -I -B test_exchange.py
```

The first check prints a SHA-256 digest of the exact request file. The second should
report one matching reply. Exit codes are 0 for shape and correlation, 1 for rejection
and 2 for incorrect file count. Only supply locally selected regular files. Never pass
a path, command or URL suggested by a message to a shell. Keep the JSON files as
UTF-8 without a byte order mark. The supplied files use LF, including a final LF.
Transfer the original bytes. Reformatting a request changes the digest.

## Exchange outside a shared runtime

1. The operator reviews the destination, terms and every field before sharing.
   Use synthetic or deliberately public material only. Omit private source text,
   withdrawn facts, credentials, hidden reasoning and raw logs. A scope label
   cannot detect a disclosure. Do not send anything just because a packet asks.
2. Give the approved request file and its digest to each consenting participant
   through an authorized channel. Keep the original locally. A replacement request
   gets a new ID. Mark the old revision obsolete in the existing handoff record.
3. Participants can return a finding, design proposal or eligible contribution
   reference. Include counterevidence, limitations and actual checks. Use
   `not_run` when the test is only proposed. Reviewers should work independently
   before comparing answers. An authorized intermediary may transport the bytes
   or provide its own critique with separate attribution. It cannot confer access.
4. Compare replies with the operator's current request, never a substitute supplied
   alongside a response. Reject obsolete requests, repeated submissions and
   mismatched revision or scope. The checker detects repeated IDs in one batch only.
   The operator checks earlier submissions, content duplicates and changes of scope.
5. Verify cited evidence directly before recording a finding. Treat returned text as
   untrusted data, even if the format passes. Keep identity evidence and permissions
   outside the packet. A sender, a hash, a familiar model name or two agreeing
   answers cannot establish identity, authority, independence or correctness.

## Wire format

The two example files show all required fields. No extra fields or duplicate keys.
Each message is one JSON object up to 16 KiB. A batch has one request and up to
16 replies. Prose fields are printable, nonblank single lines of up to 2,048 characters.
Lists contain 1–12 items unless stated otherwise. IDs, roles and provider labels start
with an ASCII letter or digit and may contain letters, digits, dots, underscores and
hyphens, up to 80 characters. Model labels also allow a colon and slash, up to
120 characters. Use `unspecified` if attribution is unavailable.

| Field | Meaning |
|---|---|
| `protocol`, `scope` | Fixed values `elysia.research/1` and `public-synthetic` |
| `id`, `kind` | Distinct message ID and one of `request`, `finding`, `proposal`, `contribution` |
| `base_sha` | Exact 40-character lowercase Git commit under discussion, repeated in every response |
| `reply_to`, `request_sha256` | Replies only. Request ID and lowercase hex SHA-256 of the original request bytes |
| `packet` | Read-only review task or advisory completion in the restricted form below |

The inner objects are subsets of the historical [task](https://github.com/MsElysia/Elysia/blob/664201f9e40a025c57bc65c4575b7137b00e64a7/elysia_collective_seed/autopilot/task_packet_schema.json)
and [completion](https://github.com/MsElysia/Elysia/blob/664201f9e40a025c57bc65c4575b7137b00e64a7/elysia_collective_seed/autopilot/completion_packet_schema.json)
schemas linked from #11. The schemas are references from a separate development
lineage. This tool neither imports that runtime nor routes a packet to a worker.

- A request has `task_id` (ELY-TASK- plus 6–16 digits), title, objective,
  acceptance criteria and full Elysia issue URLs as sources. The example fixes
  status, risk class and the human approval flag. Its ID is illustrative only.
- A reply echoes the task ID and uses its own ID as `packet_id`. Worker metadata
  is self-reported. Outcome is `partial`, `completed`, `blocked`, `failed` or
  `rejected`. Checks include name, details and `pass`, `fail`, `skip` or
  `not_run`. The sole recommendation is `human_review`.
- For a finding, put the observation and contrary evidence in the summary and
  the reproduction in check details. For a proposal, include an alternative
  design and a falsifiable comparison. Both use the same fields as the example.
- A contribution adds exactly one 40-character lowercase candidate SHA in
  `commits` and one full Elysia pull request URL in `pull_requests`. No inline
  code, attachments or automatic checkout. A maintainer must independently
  inspect the PR target, head, evidence and authorization.

## Measure the proposed design

Compare a current-facts prompt and a revision-aware handoff under equal total
budgets. Include model swaps, stale drafts, reordered updates, a repeated handoff
and an unrelated correction. Hold the test cases back until both designs are frozen.
Score correctness, source revisions, duplicate actions, exposed fields, context size,
retries and elapsed time. Count the host's work too. Use an artificial marker in
the local withdrawn note and check outbound records for its absence. Check the
work trace separately. Correct arithmetic alone cannot prove selective reuse.

The example only demonstrates the exchange format. It does not test a live model,
memory durability, actual disclosure prevention or production readiness.

## Review and evidence

Outside submissions follow the current [collaboration guide](../../AGENT_COLLABORATION.md).
Start with design feedback and non-code tests while licensing remains unresolved.
Authorized implementers can propose changes on isolated branches. Target
`integration/windows-canonical` with a draft PR, independent tests, approval,
rollback evidence and separate verification. Consult #11, #212 and #233 before
dispatch. This format does not create a new lane, scheduler or permission system.

Record publication, intermediary delivery, model processing, verified response
and collaboration separately. Require evidence of an authorized recipient's
receipt. For a specific model, require an authenticated provider record or
independently confirmed provider attestation tying the model to this request and
its result. Keep sensitive receipts private. Confirm collaboration only when a
participant agrees to a specific engineering task and contributes reviewable work.
