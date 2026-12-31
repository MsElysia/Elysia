# EA11A: ordinary document meaning acceptance

Status: synthetic protocol and simulated transport checks only. Issue #234 remains
open. This does not authorize model runs, release, provider activation, or private
data access. The four example domains differ from earlier coating fixtures, but
their scripted responses are known to the test author; this is **not** a blind
measurement of a model's semantic understanding.

## Observable workflow

Use a separate disposable root per case and arm; same canonical commit, document
bytes, filename and question set across arms. Use the normal authenticated
document preview, optional explicit suggestion, operator association selection,
document save and local chat HTTP routes. No direct memory injection.
In each arm, ask each question in a fresh chat without a conversation ID; reopen
the same store through the contained runtime and repeat from new chats. Running
the contained panel in the same process checks store reopen, not native process
restart or an installed Windows delivery.

| Arm | Intake treatment |
| --- | --- |
| Untagged | Save without association; no suggestion |
| Manual | Operator selects a meaningful alias without model assistance |
| AI-assisted | Explicitly request one suggestion; operator accepts, edits, or rejects; save only the reviewed association, or save untagged |

Use four short ordinary synthetic TXT documents (orchard watering, kiln shutdown,
lathe lubrication, archive storage), one nonliteral semantic question, one
literal positive control, and one absent-topic negative control per document.
Each isolated store also contains one separately saved, untagged competing
near-match document. Both must be retrieved for the literal query, but only
the target may be cited. The synthetic AI arm exercises acceptance, correction,
valid suggestion explicitly declined by saving untagged, and a distinct malformed
response followed by untagged saving. In both fresh and reopened stores, repeat
the original upload without association and verify the duplicate receipt is
otherwise identical; try to retag the existing source and verify rejection.
Both operations must leave the full contained filesystem snapshot unchanged. The AI fixture emits an answer using the actual selected
evidence (first ranked row only); when no evidence exists it emits a deliberately unsupported claim.
A correct negative requires that claim to be withheld. Untagged semantic
abstention is safe but is counted as a recall miss, not a correct answer.

## Scoring and cost

The scorer independently derives the source document ID and single-chunk ID from
the exact known bytes; require revision 1, filename, page 1, chunk digest and
exact evidence highlight. For these single-fact fixtures the verified answer must
be the exact passage and cite that source. Unsupported answers, wrong/missing
citations, HTTP failures, memory mutations during chat and nonempty executed
tools fail. The fixture requires the canonical exact safe-abstention reply, no cited
source and an empty evidence bundle; a kind label or partial factual reply
cannot establish an abstention. A positive abstention is a miss. Report results
per arm, case, query and phase; all 72 query observations are required, including
both phases of each pair. A supplied competing near-match row must itself match
its independently derived source identity and highlight; it cannot replace the
target citation.
Only a pair with both correct outcomes contributes to restart-verified success.
This strict exact-quote fixture is not a general natural-language answer grader.

Record every attempted generation (including malformed suggestion and unsupported
no-evidence generation), with a unique case/arm/query/phase key; suggestion uses
query=suggestion and phase=intake. For this one-attempt-per-stage mock, exactly
76 generation records are required: 72 chats and four suggestions. Reject
missing, duplicate, unexpected or malformed attempt records and inconsistent
failure flags. Each attempted generation must report positive serialized-message
UTF-8 bytes as a prompt-size proxy and finite nonnegative transport elapsed
seconds. Unknown real-trial measurements must be marked unavailable, not zero.
Also record whole arm elapsed seconds, suggestion status/validity, human decision,
scripted suggestion request, review, alias edits, failed-suggestion fallback and
save action counts; 12 review rows and 24 repeat-import/retag checks. Report malformed and unsupported generations
as failed attempts even where safe withholding is the desired final behavior.
Do not call mocked duration or bytes actual inference time or tokens.
Token count is unknown in the simulation. No monetary costs are incurred by
the mock. For an eventual authorized real trial collect actual prompt/output
tokens when exposed, otherwise mark unavailable; include all retries, timeouts,
errors, human review time/edits, elapsed wall time, and compute/cost observations
from the same trial. Never discard unsuccessful observations from the denominator.

Expected simulated results (not observed unless the route test passes): 24
queries per arm; manual 12/12 correct query pairs, untagged 8/12, AI-assisted
10/12. The malformed AI attempt must remain in cost accounting; valid human
decline does not count as failed generation. Expected simulated generation
counts are 24/24/28 (untagged/manual/AI-assisted) and failed attempt counts
16/8/13 respectively. These outcomes
demonstrate the mechanics of retrieval using approved aliases, not superiority
of a local model or any provider.

## Run offline

From the exact candidate checkout, using existing local test dependencies:

```sh
python -B -m unittest discover -s tests -p test_document_meaning_heldout_acceptance.py -v
python -m pytest -q -s tests/test_document_meaning_heldout_acceptance.py tests/test_document_ai_suggestion.py tests/test_ea11a_local_chat_circuit.py
```

The first command requires only the standard library. The second uses existing
Flask/pytest fixtures, a mocked Ollama transport, and disposable stores. Capture
the JSON evidence and actual exit status; retain failures. Do not install paid
services or run a real model for this engineering candidate.

## Future separately authorized held-out model trial

Before a real trial, freeze the commit, scorer, model name/version/config,
budget/time limit, dataset hashes and a balanced set of previously unseen
synthetic ordinary documents. Reserve the actual test documents and questions
from prompt authors and model-selection tuning. Use multiple unrelated domains,
literal and out-of-vocabulary positive queries, absent-topic negatives, ambiguous
and conflicting passages with explicit expected abstention, and distractor
sources. Have the independent tester curate gold fact and source identities;
keep the questions hidden from both manual reviewers and the suggestion model
until the associations are finalized. Give the same document-only intake
information, review time budget and query prompts to the three arms. Randomize
arm order, use fresh isolated stores, and include failed model availability
or suggestion cases as failures rather than silently substituting successful
runs. A rejected suggestion remains a valid ordinary untagged import.

Predeclare a paired acceptance criterion before observing results: no unsupported
answers, wrong citations or boundary violations, negative abstention and restart
correctness on every required control; AI-assisted semantic recall improves over
untagged without reducing literal or negative control correctness, and report
AI-assisted recall, time, edits and resources relative to manual. If AI offers
no benefit or costs more than it saves, do not claim improvement. Score the
actual cited source revision/chunk/hash and the answer against independent
gold facts; use blinded review for paraphrases rather than imposing exact
verbatim quote on natural output. Keep incomplete attempts in denominators;
report raw paired outcomes rather than implying population-level generalization.
Include a separately verified process restart if claiming installed runtime
durability. A passing scripted harness neither satisfies this future trial nor
changes RELEASE_STOP, the runtime gates, or the need for operator authorization.
