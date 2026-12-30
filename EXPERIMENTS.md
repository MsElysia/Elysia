# Replicate the workshop comparison

## No software needed

Start with twelve kits at three brackets each. Five brackets are on hand and a pack holds four. The shortage is 31, so buy eight packs in the draft. After a correction to nine kits, the shortage is 22. Six packs cover it with two spare. Four bins still need two labels each.

Now reject the correct number if it cites the old order, exposes a withdrawn note or creates another order on replay. Can your design detect each error? [Describe it here](https://github.com/MsElysia/Elysia/issues/294).

## Run the canonical nine-case synthetic benchmark

For new comparisons, use [the canonical script](scripts/benchmark_handoff_accounting.py), independently tested and verified in [#342](https://github.com/MsElysia/Elysia/pull/342) at revision `468bc5ed5579f3a2c0143ec515205d36d1339641` ([verification evidence](https://github.com/MsElysia/Elysia/pull/342#issuecomment-8202544401)). Review the exact revision first. In an authorized disposable checkout without credentials, private data or network access, run with Python 3.9+ (standard library only) from the repository root:

```sh
python -I -B scripts/benchmark_handoff_accounting.py --test
python -I -B scripts/benchmark_handoff_accounting.py --rounds 1 --json new-run.json
```

Use a fresh output filename. The second command runs 15 embedded tests and one paired round (18 task records: nine per method). The default without `--rounds 1` is two rounds, so do not compare the raw totals from that run against the one-round table.

| One verified synthetic round | Full recomputation | Selective reuse |
| --- | ---: | ---: |
| Verified / started | 6 / 9 | 6 / 9 |
| Simulated tokens, including failed tasks | 1,428 | 1,320 |
| Simulated tokens per verified task | 238 | 220 |
| Context JSON payload proxy, bytes | 1,668 | 2,188 |
| Checkpoint read proxy, bytes | 4,244 | 4,244 |

The three terminal failures per method are intentional rejection cases. Check each task's expected outcome, revision, receipt and event-cost totals, including the failed tasks; actual model tokens and energy are unknown. Timings include local subprocess startup and do not demonstrate a robust speed advantage. The benchmark uses local worker stand-ins, not Elysia's installed runtime or live models. The independently verified scope and limitations are recorded in #342.

## Historical six-case research pilot (#337)

The [script](https://github.com/MsElysia/Elysia/blob/43e8f50af831de873fdef48659f254e4854850c5/tools/research/elysia_trajectory_benchmark.py) and [trimmed example output](https://github.com/MsElysia/Elysia/blob/43e8f50af831de873fdef48659f254e4854850c5/tools/research/trajectory_example.json) are pinned to research candidate [#337](https://github.com/MsElysia/Elysia/pull/337), revision `43e8f50af831de873fdef48659f254e4854850c5`. This older simulation is separate from the canonical nine-case benchmark and the installed application. Review the source before running it in an authorized, disposable directory with no credentials, private data or network access. Use Python 3.9 or later, standard library only. No installation is needed.

From the candidate root, use a fresh output filename. The script refuses to overwrite it.

```sh
python -I -B tools/research/elysia_trajectory_benchmark.py --test
python -I -B tools/research/elysia_trajectory_benchmark.py --json new-run.json
```

The second command also runs the eight checks. Expect 24 task records across both policies. Compare the summary with the [paper](RESEARCH_NOTE.md). Timing and platform fields vary. A zero exit means the pattern of successes matched expectations, including the forced failures.

1. Find both workshop records for round one. Draft values are 8 and 8, corrected values 6 and 8. Confirm the revised source, unchanged label origin and single receipt.
2. Inspect the retry case. The first answer is wrong. Its cost remains in the trace.
3. Inspect both rounds of forced failure. There must be two bad attempts per failed task and no committed receipt.
4. Sum all task costs per method, then divide by verified tasks. Count failures in the sum. With no successes report the ratio as undefined. Unknown measurements stay unknown.
5. Recheck the accounting separately. A 3-second start plus a 5-second recovery succeeds using 70 tokens. A 4-second failure uses 30. The two starts yield one success, 12 seconds and 100 tokens per success.

The workers use temporary local files. Synthetic token prices measure assigned event weights. Context bytes are a JSON estimate. Checkpoint bytes count completed attempt restores only, excluding coordinator inspection and incomplete attempts. No real token, energy or live provider measurements are available.

## Other evidence has a different scope

- [Adapter portability test](https://github.com/MsElysia/Elysia/blob/6606ea7696008ddd682d538daf8a7036ed951156/tests/test_ea11a_offline_adapter_portability.py) exercises two interfaces with simulated transports.
- [Research exchange #295](https://github.com/MsElysia/Elysia/pull/295) is a separate open draft for checking proposal format and correspondence, not part of the canonical application. A valid submission can still be wrong.
- [ASTRA checkpoint 61](https://github.com/MsElysia/Elysia/pull/260) reports nine verified drafts in twelve synthetic tasks. Six used host recovery. Model successes were three in ten observations. Keep the denominators separate.

[Submit a replication or failure](https://github.com/MsElysia/Elysia/issues/new/choose). Name the revision, method, assumptions and any differences. Share sanitized evidence only.
