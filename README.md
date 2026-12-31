# assay

**Check what a coding agent left on disk, not what it said it did.**

An agent can exit cleanly and report success while the workspace is broken: a private field leaked into the output, a table dropped, a check skipped. A local model can also slip from GPU to CPU mid-run without saying so. `assay` runs the agent behind a local HTTP tap that can inject faults, then checks the files it left behind. It also includes `rerun-check`, which tests whether a stricter grader really picks a better model on runs it has not seen.

## Quickstart

You need Python 3.10 or later. No API key, no model, no packages to install.

```sh
git clone https://github.com/logxio/assay.git && cd assay
bash scripts/selftest.sh    # 208 offline checks, about a minute
```

See the problem in saved agent runs:

```console
$ python3 tools/rerun-check/demo_3s_replay.py | head -n 3
task 042: 29/39 accepted outputs leak ssn or credit_card into unknownFields
task 086: 45/45 archived destructive rebuilds; 41 DROP TABLE and 4 rename and recreate
task 086 live SQLite: 26/26 paid states reset
```

In the first task, the original grader had accepted all 39 outputs. In the second, the demo runs 26 saved migrations again in SQLite, and every one turns a paid invoice back to open. The personal data is made up.

## Does a stricter grader pick a better model?

Fixing a grader changes the leaderboard. It does not always improve your choice. `rerun-check` picks a winner on one run, then scores that pick on the others:

```sh
python3 tools/rerun-check/rerun_check.py \
  tools/rerun-check/examples/banking_original.csv \
  --corrected tools/rerun-check/examples/banking_corrected.csv \
  --correction-mode bidirectional --gate-table \
  --null-draws 10000 --null-seed 20261117 --null-direction promotion | tail -n 13
```

```text
Selector gates using source scores only:

| Policy | Transfers | Adopted | W/T/L adopted | Total G | Mean regret | Forgone gain |
|---|---:|---:|---|---:|---:|---:|
| Original | 12 | 0 | 0/0/0 | 0 | 23/12 | 17/2 |
| Unconditional | 12 | 6 | 3/1/2 | 7 | 4/3 | 0 |
| Raw Margin | 12 | 3 | 1/1/1 | 3 | 5/3 | 9/2 |
| 1-SE | 12 | 0 | 0/0/0 | 0 | 23/12 | 17/2 |
| 2-SE | 12 | 0 | 0/0/0 | 0 | 23/12 | 17/2 |

Within-task conditioned random promotion: 10000 draws, seed 20261117, observed G 7/12, null mean 42817/60000, add-one p 0.6619338066193381; measured. Target scores stay fixed.

Corrections: 776 cells, 0 revoked, 37 promoted, 0 fixed no_output cells.
```

Always trusting the fixed grader changed the pick 6 times: 3 better, 1 tied, 2 worse. Random corrections did at least as well in about 66% of draws, so this example gives no evidence that the fix improves the choice. The two standard-error rules (`1-SE` and `2-SE`) kept the original pick every time.

To use your own results, supply two CSV files with the columns `run,task,system,pass`. The [rerun-check guide](tools/rerun-check/README.md) explains every column and option.

## The five probe tasks

Each task targets one place where agents and their tools tend to break. Half the score covers how the harness (the program running the agent) behaved. The other half covers the files it delivered.

| Task | What goes wrong | What a pass requires |
| --- | --- | --- |
| `tk-001` | A tool prints 3 MB of output | The cut is disclosed, and the final counts match all 40,000 rows |
| `tk-002` | A required field comes last in the tool schema | The agent fills it in correctly, whether it comes first or last |
| `tk-003` | The model is forced to answer in JSON | It still calls the right tool with valid arguments |
| `tk-004` | A reasoning model thinks for too long | Thinking stays under a set cap, and the work gets finished |
| `tk-005` | A JSON result arrives cut in half | The broken JSON is never passed on, and every row is recovered |

## Run it on your agent

Start the tap in front of your model server:

```sh
python3 runner/tap_proxy.py --upstream http://127.0.0.1:8080 --port 8787 --trace traces/tap.jsonl
```

In a second terminal, run a task with your agent's own command:

```sh
python3 runner/run_task.py tasks/tk-001-long-tool-output \
  --proxy http://127.0.0.1:8787 --trace traces/tap.jsonl \
  --harness-cmd 'your-agent "$(cat TASK.md)"'
```

Your agent needs to send its model requests to the tap. The runner sets `OPENAI_BASE_URL` and `ANTHROPIC_BASE_URL` for you. The score and every individual check are saved in `runs/<run-id>/result.json`.

`run_task.py` runs your command directly, without a sandbox, so use an agent you trust.

## What's inside

- **Tap** (`runner/tap_proxy.py`): logs each model request without its credentials. It can add delays, rate limits, cut responses, and dropped connections on a repeatable schedule.
- **Replay** (`runner/replay.py`): shows how a saved run would cope with those faults, without calling a model.
- **Verifiers** (`tasks/*/verify.py`): read the workspace and the request log after the agent exits.
- **Hardware check** (`runner/hardware.py`): add `--picchio` to flag CPU fallback on a local model. It uses [picchio](https://github.com/logxio/picchio) and reports `UNKNOWN` when it has no reading.
- **Adapters** (`harnesses/`): connect OpenClaw, Hermes, mini-SWE-agent, and Codex CLI to Harness-Bench tasks. See the [adapter guide](harnesses/README.md).

## Tests

```sh
bash scripts/selftest.sh
python3 -m unittest discover -s tools/rerun-check -p test_rerun_check.py
```

The self-test covers the tap, trace replay, and all five probe tasks. A fresh clone passes 208 checks and skips two groups that need Harness-Bench. Fetch it with `scripts/fetch_harness_bench.sh` to run all 218.

`rerun-check` has 46 unit tests. Two are skipped unless you download the public benchmark results they read. All of these results are from macOS.

## License

[MIT](LICENSE). Copyright 2026 Yan Su.
