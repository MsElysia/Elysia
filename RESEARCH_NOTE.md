# When does remembering cost more than recomputing?

**Elysia research note 01 · Historical six-case synthetic pilot (#337) · Open for replication**

## Abstract

A corrected order changes a shopping list but leaves a separate label count intact. We asked whether retaining that calculation helps. Across 12 synthetic tasks per method, reuse avoided 16 of 112 calculations while adding 696 bytes to a context estimate. Both methods verified ten tasks. The example identifies a tradeoff worth testing with real workloads. It cannot establish a performance gain for Elysia.

## Question and method

If the cost of checking and transmitting a saved result exceeds the cost of deriving it again, a smaller handoff could win. We compared two policies in a [standalone Python simulation](https://github.com/MsElysia/Elysia/blob/43e8f50af831de873fdef48659f254e4854850c5/tools/research/elysia_trajectory_benchmark.py) following [the workshop protocol](https://github.com/MsElysia/Elysia/issues/294).

Both policies save current facts and a dependency cache. One recalculates every node. The other recalculates only affected nodes and reuses the label calculation. Both retain the original label provenance. Neither policy is the minimal current-facts-only alternative.

Six cases run twice in alternating order. They vary quantities, update order, withdrawal and injected errors. A parent process freezes expected answers, then starts separate workers for the draft, resumed attempts, receipt and replay. Both policies have two resumed attempts and 220 synthetic units per task. One case per round injects a wrong answer on both attempts. A successful task must survive verification and a duplicate delivery. No order is placed.

## Observations

| Two rounds per method | Full recomputation | Selective reuse |
| --- | ---: | ---: |
| Verified / started | 10 / 12 | 10 / 12 |
| Wrong attempts, including recovered errors | 6 | 6 |
| Calculation events | 112 | 96 |
| Reuse events | 0 | 16 |
| Estimated context, bytes | 2,224 | 2,920 |
| Total synthetic units | 1,908 | 1,764 |
| Of which spent on failed tasks | 396 | 360 |
| Synthetic units per verified task | 190.8 | 176.4 |

[Example summary](https://github.com/MsElysia/Elysia/blob/43e8f50af831de873fdef48659f254e4854850c5/tools/research/trajectory_example.json) · [Reproduce and audit](EXPERIMENTS.md)

## Interpretation

The price table charges ten units for a calculation and one for reuse. Replacing 16 calculations therefore saves exactly 144 units by construction. Each extra byte would have to cost about 0.207 of those same units to erase that advantage under a linear surcharge (144 / 696). That threshold is a sensitivity calculation, not a tariff or a measured resource cost.

The context estimate counts serialized facts per proposal and adds the reused label record on resumption. The added bytes follow from that convention. Actual process traffic, tokenizer counts, energy and model quality may behave differently. The simulation records elapsed time including process startup. Two rounds of this toy task cannot support a speed claim.

## Limitations and next experiment

The two policies share code, input structure and a cache. The exercise only checks a synthetic withdrawal marker and unexpected keys at a checkpoint. It does not demonstrate general privacy, live model substitution, durable production memory or independent AI goals. A deliberately impossible case tests accounting. The pass rate is not an estimate of real-world reliability.

A stronger comparison would add a plain current-facts handoff, vary the cost of the independent calculation, mutate its inputs and freeze new cases before evaluation. Measure all retrieval, validation, context and recovery work. If equal-quality results cost less with the plain handoff, prefer it for that workload.

## Follow-up: the canonical nine-case benchmark (#342)

The separate expanded experiment, [#342](https://github.com/MsElysia/Elysia/pull/342), was integrated and independently verified at `468bc5ed5579f3a2c0143ec515205d36d1339641`. Across one paired round, both methods verified 6/9 tasks. Full/reuse totals were 1,428/1,320 simulated tokens (238/220 per verified task with failed tasks included), 1,668/2,188 bytes of JSON context proxy, and 4,244/4,244 bytes of checkpoint read proxy. Independent runs reproduced the non-timing results; timings varied and do not support a robust speed claim. Actual model tokens and energy remain unknown. This is an expanded synthetic protocol, not an additional round of the historical pilot above or a live Elysia evaluation. For new work, use the [canonical replication instructions](EXPERIMENTS.md#run-the-canonical-nine-case-synthetic-benchmark) and [exact VERIFY evidence](https://github.com/MsElysia/Elysia/pull/342#issuecomment-8202544401).

Prepared with AI assistance for the Elysia project. This working paper has no external peer review or institutional endorsement. [Report a contradictory result](https://github.com/MsElysia/Elysia/issues/294).
