# Does a second local model help?

This operator-run pilot tests corrected memory and blind numerical checks for #234. It does not change the dashboard, production routing or permissions. Use an isolated development checkout with the existing Guardian dependencies. No changes to the installed release are needed.

## Start offline

From the repository root, run the following in PowerShell.

```powershell
python -m tools.local_comparison
python -m pytest -q tests/test_local_comparison.py tests/test_offline_prompt_formats.py tests/test_destination_context_contract.py tests/test_local_memory_chat_pilot.py tests/test_memory_diagnostics.py
```

The first command checks ten disposable save, correction, reopen and retrieval cases with no model calls. The tests use simulated model output, including fabricated citations, stale data, agreement on a wrong answer, disagreement and missing local models. Two test-only renderers measure message and content-block formats. No remote endpoint receives either.

## Optional installed-model experiment

Use only with operator approval for a local run and both models already installed and running through local Ollama. No download, model setup, cloud use, tool grant or access to the operator's memory is needed. Run from a reviewed checkout. The following writes a new JSON report in the Windows temporary folder.

```powershell
$report = Join-Path $env:TEMP ("elysia-comparison-" + [guid]::NewGuid() + ".json")
python -m tools.local_comparison --run-installed-local-models | Out-File -Encoding utf8 -FilePath $report
if ($LASTEXITCODE -ne 0) { throw "Comparison incomplete" }
$result = Get-Content -Raw $report | ConvertFrom-Json
$result.model_digests
$result.all_trials_comparable
$result.matched_results | Format-Table
$result.review_effects
$result.scores
$result.costs
$report
```

Allow time for up to 120 generations. Progress goes to stderr. The report contains synthetic answers and source IDs, scores and measurements. The host discards raw replies. No learned setting is applied. A missing or remote-only model stops preflight. An unavailable attempt is a failed trial with no substitute. Stop with Ctrl+C and discard incomplete reports.

## Design

Model 0 is llama3.2:3b and model 1 is qwen3:4b. Every case uses one corrected fact, a superseded fact revision and an unrelated canary. The existing restricted adapter reopens the disposable primary before each generation. The host checks current evidence before sending and before accepting output. The local policy is applied for each call. Only the selected current statement, identifier, revision, unit and full request go to the local model with formatting instructions. Every attempt starts without conversation history.

| Arm | Work | Maximum generated tokens |
| --- | --- | --- |
| raw-0 / raw-1 | Direct question with the same factual input and answer schema | 512 |
| prepared-0 / prepared-1 | Add explicit instructions for exclusions, units and current evidence | 512 |
| repeat-0 / repeat-1 | One model solves and then independently recomputes without seeing its first answer | 256 + 256 |
| pair-01 / pair-10 | Different models solve and independently recompute in each order | 256 + 256 |

Raw controls still receive the same facts. This isolates instruction preparation from retrieval. All arms have equal output ceilings. Compare actual prompt bytes, reported tokens, attempts and elapsed time separately. Input costs, tokenizers, model loading, caching and wall time may differ. Unknown token counts stay null. A repeated pass can be correlated with the first.

Calibration uses five tasks. Freeze the configuration with the most correct answers, preferring fewer calls then lexical order on ties. Exclude configurations with unavailable or over-budget calibration attempts. No qualifying correct result means no suggestion. Evaluate all arms on five different tasks in construction, business, research, math and household planning. Order rotates between tasks. These public fixtures are a smoke test. They cannot establish general intelligence, cross-profession transfer or statistical superiority.

Each evaluated arm has five trials. Count correct results out of all five. A valid answer must carry the exact unit, source, revision and integer. Two-pass answers must agree. A separate known answer checks correctness. Host comparison supplies no replacement answer. An invalid response, unavailable model, budget overrun, disagreement or joint error never earns credit. Compare pair scores against both prepared and both repeat controls. Compare each raw arm with its own prepared arm. Inspect failures and costs before considering a larger study.

## Reading the comparison

The runner records a distinct digest for each fixed local model. It checks both names at preflight, in each worker inventory and at each phase boundary. A detected identity conflict stops the comparison. Observations cannot lock the model server between checks. A correction or a second matching record discovered at dispatch or return makes that trial unavailable. The pilot checks each current fact identity in a detached verified primary snapshot before cross-source deduplication, then checks the complete ranked context from those rows. Even identical text from a second current source invalidates the experiment; normal chat deduplication is unchanged.

Start with `all_trials_comparable`. Every planned generation must have a positive reported output count within its limit and the trial must finish without an availability error. Missing output measurements keep descriptive scores visible but cannot qualify an arm for selection. A missing input count leaves input cost unknown. The output ceiling alone does not equalize total computation. Attempts and prompt bytes count generation request attempts, including failures during send. Inventory, connection setup and refusals before send add no generation bytes. Delivery is not guaranteed.

Read `matched_results` by task. Compare pair-01 with repeat-0 and pair-10 with repeat-1 to isolate changing the checker. Compare prepared with raw for each model to assess prompting. The result counts cases where only the candidate, only the control, both or neither were correct. Unverified comparisons are separate. Absent count fields mean zero.

The second answer can only confirm or veto the first. In `review_effects`, `error_caught` means a correct second calculation blocked a wrong first one. It earns no correct answer. `correct_rejected` counts the reverse. `different_errors` means two different wrong answers and `same_error` means both agreed on a wrong answer. Inspect invalid and unavailable trials separately. Use all five held-out cases as the denominator. These are arithmetic controls and do not evaluate the dashboard's quotation selection or drafting workflows.

## Next review

Run on the same Windows host with fixed model versions, record the Git SHA and model digests separately, and retain unsuccessful runs. Before changing routing, use a larger unseen set with counterbalanced order, ambiguous and insufficient evidence, longer requests, non-numeric synthesis and new professions. Separate host recovery from model success. This pilot does not test the optional plan-review UI, live provider switching or distributed operation.

## Explicit formula experiment

Run `python -m tools.local_comparison --equations` for a separate calculator-only control. Ten synthetic corrected records contain an explicit integer expression, a label and a unit. This command uses zero model calls. It reports `host_correct`, `host_incorrect` and `host_unavailable` against all ten fixtures. The shared direct-control path checks the unique current source and exact revision/text again after calculation. A rejected or unreadable record or invalid formula is unavailable, not a wrong calculation or a credited answer. Unrelated writes do not invalidate it. For example, the saved record `Porch tiles [tiles] = 8 * 6` gives 48 tiles. Prefer this direct calculation whenever it already solves the problem.

For a separately approved installed-model experiment, add `--equations` to the existing local-run command. This replaces the prose fixtures for that run. It keeps the same eight arms and at most 120 generation attempts. The additional review reuses each arm's proposals and reports its effects separately. The per-phase `host_control` also computes each fixture directly before any model attempt using the same post-calculation evidence check. Its correct, incorrect and unavailable counts sum to all five cases per phase; none are dropped. These checks are verified observations, not atomic guarantees across processes. No change to the normal dashboard, model prompts outside this suite, tool access or selection policy.

After checking identity, source, revision, unit, output limits and the latest stored record, the host independently computes the formula. It only selects an existing proposal that equals the result. A first proposal of 55 followed by 48 yields a recovery. Two proposals of 55 yield no selection. Missing or excessive output token measurements, malformed answers and stale records block review; unknown input token counts remain unknown cost, not a verified input budget. Recheck the primary after the host calculation; a late evidence change invalidates the entire trial including original answer credit. The expected test label scores the selection and never chooses it.

Read `equation_effects` alongside the original `scores`. Recovered means only the second proposal matched. Retained means only the first matched. Confirmed means both matched. Single verified means a single proposal matched. Withheld means neither available proposal matched. Ineligible means a prerequisite failed. Each row records the selected value, unit, source and revision when available. Recovery counts as host assistance. The original model scores stay unchanged.

This experiment supports explicit integer addition, subtraction, multiplication and parentheses. It cannot infer a formula from prose, adjudicate factual disagreements or establish a model-quality benefit.

## Offline nonnumeric dashboard fact-review comparison

The arithmetic pilot above is separate from this controlled measurement of the
existing dashboard route. From an isolated checkout, with the existing test
dependencies, run in PowerShell:

```powershell
$env:PYTHONPATH = "$PWD;$PWD/tests"
python -B -m pytest --noconftest -q -s tests/test_coordinated_fact_review_comparison.py
```

On Linux, use `PYTHONPATH=.:tests python -B -m pytest --noconftest -q -s tests/test_coordinated_fact_review_comparison.py`.
The command uses the contained authenticated Flask route, actual memory save,
correction, retrieval, projection, generation invocation, receipt and reopen
logic, and the existing inert local-model test rig. It needs neither running
Ollama nor credentials, and is a separate focused test, not a full RC run.

Ten declared fictional cases span civic geography, exhibit records and event
logistics. Each has four separate disposable stores and fresh conversations
with identical questions, constraints and initial current fact contents (the
durable source IDs naturally differ by store). Ordinary single and both repeat
passes use the same primary model tag; in coordinated mode the existing
select/cross_check roles use different synthetic model identities. Order
reverses across cases. Responses are intentionally scripted, not sampled model
behavior. Both repeat passes are scored individually; there is no new repeat
routing, voting or authorization mechanism.

Read `FACT_COMPARISON` for each matched case and `FACT_COMPARISON_SUMMARY`
for all ten planned trials per arm. Correct means exact expected current
quotation **and** source ID, revision and statement digest; a wrong quoted
source remains incorrect even if both workers agree. Withheld is not a
correct answer: appropriate abstention on ambiguous/insufficient evidence is
counted separately from an answerable disagreement, omitted/stale citation or
freshness refusal. Unavailable counts as a failed trial; no attempted
generation is also reported, not silently dropped. Late correction occurs
after the initially current record was dispatched; no superseded answer is
published or persisted. A separate unrelated insertion must not cancel
correct recall. No private canary or already superseded revision appears in
a generation prompt. Only synthetic fixture writes are permitted.

Example observed scripted run (10 planned cases per arm):

| Arm | Correct | Incorrect | Withheld | Unavailable | Generation attempts | Prompt bytes | Attempted output ceiling |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single | 3 | 2 | 5 | 0 | 10/10 | 109289 | 5120 |
| Repeat first | 3 | 2 | 5 | 0 | 10/10 | 109289 | 5120 |
| Repeat second | 6 | 1 | 3 | 0 | 10/10 | 109289 | 5120 |
| Coordinated | 3 | 1 | 5 | 1 | 15/20 | 10795 | 7680 |

The repeat pair has 3/10 both-correct cases, 1/10 both-incorrect (shared
wrong), 3/10 both-withheld, and 3/10 mixed; 20 calls, 218578 prompt bytes and
10240 attempted output ceiling. Two appropriate abstentions per individual
arm are not credited as correct. The coordinated path also demonstrates
shared wrong selection, disagreement withholding, and refusal with a missing
peer. The source-agreement receipt does not assert factual truth.

Prompt bytes are actual serialized message representation bytes captured at
the inert request boundary, not tokenizer counts or actual HTTP delivery.
The full ordinary prompt has a larger context/continuity envelope; coordinated
review renders compact indexed quotation records. Each attempted generation
has a 512 output-token ceiling; two passes may therefore spend up to twice the
single-pass output ceiling. No actual input/output token count, model latency
or monetary cost was observed; those measures are unknown, not zero.
Fixture scripts determine these outcomes and may deliberately disagree;
this is neither an equal-budget experiment nor evidence of quality,
speed, cost superiority or live-model independence. Do not change routing
or release settings based on these numbers.
