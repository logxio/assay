# rerun-check

Test whether choosing with repaired pass/fail scores helps on another execution. Both choices are scored against the same repaired target on held-out runs. One file, Python standard library only, exact rational arithmetic, zero model calls.

```bash
python3 rerun_check.py original.csv --corrected checked.csv --gate-table --null-draws 10000 --json comparison.json
```

The report prints the downstream gain or loss (`delta = L_OC - L_CC`) from switching to repaired-score selection. It also prints complete leader sets with equal-weight tie breaking, revoked or promoted verdicts, pairwise margin changes, gated selection tables, and conditioned random null tests. Markdown goes to stdout; `--json` writes exact rationals (`{value, numerator, denominator}`).

## Compare a grader repair across runs

Both CSVs use the `run,task,system,pass` schema on the same grid of systems, runs, and tasks. Any missing or duplicate cell raises an error. `no_output` must stay `no_output` in both files because an empty run has no verdict an audit can flip.

Default mode (`--correction-mode revocation`) accepts pass revocations (`1` to `0`) and unchanged verdicts while rejecting `0` to `1` promotions. Passing `--correction-mode bidirectional` enables controlled `0` to `1` promotions alongside revocations:

```bash
python3 rerun_check.py examples/banking_original.csv \
  --corrected examples/banking_corrected.csv \
  --correction-mode bidirectional \
  --gate-table \
  --null-draws 10000 \
  --null-seed 20261117 \
  --null-direction promotion
```

For every ordered pair of distinct runs `(i, j)`:
1. Freeze the full leader set on source run `i` under the original grader (`w_O`) and under the repaired grader (`w_C`) with equal weight on ties.
2. Score both frozen choices against the same repaired target on held-out run `j`.
3. Compute `L_OC` (original selector regret on `j`), `L_CC` (repaired selector regret on `j`), and `G = delta = L_OC - L_CC`. Positive `G` means the repaired grader picked a better system on run `j`; negative `G` means it switched to a worse system.

## Selection gating and conditioned random nulls

When narrow source gaps meet task sampling variance across runs, unconditional switching under a repaired grader can pick worse systems. Passing `--gate-table` compares four source-only decision rules before reading held-out run `j`:
1. `Unconditional Repaired`: always adopt the repaired leader set `w_C`.
2. `Raw Margin` (`>= 1` task, `>= 2` tasks): adopt `w_C` only when the source repaired gap between `w_C` and `w_O` meets the task threshold.
3. `1-SE Gated Repair` ($z_{\text{source}} \ge 1.0$): adopt `w_C` only when the source repaired gap divided by its paired per-task standard error is at least `1.0`.
4. `2-SE Safe Repair` ($z_{\text{source}} \ge 2.0$): adopt `w_C` only when the paired source signal-to-noise ratio is at least `2.0`; otherwise keep `w_O`.

Passing `--null-draws N` runs a within-task conditioned Monte Carlo permutation test (`--null-direction removal`, `promotion`, or `bidirectional`). On each source run and task, it randomly flips the exact same count of changeable verdicts across systems while holding the target run's repaired scores fixed. The output reports empirical and add-one $p$-values.

## Inspect a single score table

For a single input file, `rerun-check` reports each pair's gap, fragility `k` (fewest changeable-cell flips that reverse or tie the leader set), re-execution movement across runs, and complete leader sets.

```bash
python3 rerun_check.py verdicts.csv --pair retry continue
python3 rerun_check.py verdicts.csv
python3 rerun_check.py --tau-bench model_a_airline.json model_b_airline.json
python3 rerun_check.py --tau2-bench data/tau2/results/final/
```

Example, two policies executed three times on eight tasks:

```csv
run,task,system,pass
r1,t1,retry,1
r1,t2,retry,1
r1,t3,retry,1
r1,t4,retry,1
r1,t5,retry,1
r1,t6,retry,0
r1,t7,retry,0
r1,t8,retry,0
r1,t1,continue,1
r1,t2,continue,1
r1,t3,continue,1
r1,t4,continue,0
r1,t5,continue,0
r1,t6,continue,0
r1,t7,continue,0
r1,t8,continue,0
r2,t1,retry,1
r2,t2,retry,1
r2,t3,retry,1
r2,t4,retry,1
r2,t5,retry,0
r2,t6,retry,0
r2,t7,retry,0
r2,t8,retry,0
r2,t1,continue,1
r2,t2,continue,1
r2,t3,continue,1
r2,t4,continue,1
r2,t5,continue,0
r2,t6,continue,0
r2,t7,continue,0
r2,t8,continue,0
r3,t1,retry,1
r3,t2,retry,1
r3,t3,retry,1
r3,t4,retry,1
r3,t5,retry,1
r3,t6,retry,1
r3,t7,retry,0
r3,t8,retry,0
r3,t1,continue,1
r3,t2,continue,1
r3,t3,continue,1
r3,t4,continue,0
r3,t5,continue,0
r3,t6,continue,0
r3,t7,continue,0
r3,t8,continue,no_output
```

`python3 rerun_check.py example.csv --pair retry continue` prints:

```text
## rerun-check: example.csv

- retry: 3 run(s), 8 tasks, passes per run 5, 4, 6, own re-execution spread 2
- continue: 3 run(s), 8 tasks, passes per run 3, 4, 3, own re-execution spread 1

| # | A vs B | Runs (A, B; pairing) | Gap | Numerator per run | k per run | Movement | Inside | Zone | Movement over all pairings |
|---:|---|---|---:|---|---|---:|---:|---|---|
| 1 | retry vs continue | 3, 3; by run id | 1.67 | +2, 0, +3 | 2, 1, 3 | 3 | 3/3 | confirm | 1-3 (median 2), n=6 |

Leader per run (equal weight; k = fewest flips that change the leader set):

| Run | Passes | Leader | Margin | k |
|---|---|---|---:|---:|
| r1 | retry 5, continue 3 | retry | 2 | 2 |
| r2 | retry 4, continue 4 | retry, continue | 0 | 1 |
| r3 | retry 6, continue 3 | retry | 3 | 3 |

Leader set changed across runs: yes.
```

## Tests

```bash
python3 -m unittest discover -s . -p test_rerun_check.py
```

44 self-contained unit tests pass offline using the Python standard library. Two optional release-table checks require external per-trial datasets and are skipped when those files are absent.
