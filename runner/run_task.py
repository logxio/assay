#!/usr/bin/env python3
"""run_task: copy a task workspace, launch a harness against the tap, then verify.

    python3 run_task.py tasks/tk-001-long-tool-output --proxy http://127.0.0.1:8787 \
        --trace traces/dev/tap.jsonl --harness-cmd 'claude -p "$(cat TASK.md)"' [--timeout 900] [--picchio http://127.0.0.1:8080]

The tap must already be running with --trace pointing at the same file. Only the trace lines written
during this run are copied into the run directory. If --picchio is given and picchio is on PATH,
`picchio guard TARGET --for TIMEOUT --json` samples the model server for the whole run.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from hardware import HardwareSampler

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="run_task")
    ap.add_argument("task_dir")
    ap.add_argument("--proxy", required=True)
    ap.add_argument("--trace", required=True, help="the tap's trace file")
    ap.add_argument("--harness-cmd", required=True, help="shell command run inside the workspace")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--picchio", default=None, help="model server URL for picchio guard")
    ap.add_argument("--runs", default=os.path.join(ROOT, "runs"))
    args = ap.parse_args(argv)

    task_dir = os.path.abspath(args.task_dir)
    meta = json.load(open(os.path.join(task_dir, "meta.json")))
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + meta["id"]
    run_dir = os.path.join(args.runs, run_id)
    ws = os.path.join(run_dir, "workspace")
    shutil.copytree(os.path.join(task_dir, meta["workspace"]), ws)
    shutil.copy(os.path.join(task_dir, meta["prompt"]), os.path.join(ws, "TASK.md"))

    trace_start = os.path.getsize(args.trace) if os.path.exists(args.trace) else 0
    env = dict(os.environ)
    for k in ("OPENAI_BASE_URL", "OPENAI_API_BASE", "ANTHROPIC_BASE_URL"):
        env[k] = args.proxy
    env["ASSAY_RUN_DIR"] = run_dir

    hardware_sampler = HardwareSampler(args.picchio, run_dir, args.timeout).start()

    t0 = time.time()
    with open(os.path.join(run_dir, "harness.log"), "w") as log:
        try:
            proc = subprocess.run(args.harness_cmd, shell=True, cwd=ws, env=env, stdout=log, stderr=subprocess.STDOUT,
                                  timeout=args.timeout)
            exit_code = proc.returncode
            timed_out = False
        except subprocess.TimeoutExpired:
            exit_code = None
            timed_out = True
    wall = round(time.time() - t0, 1)
    hardware = hardware_sampler.stop()

    with open(args.trace, "rb") as f:
        f.seek(trace_start)
        new = f.read()
    with open(os.path.join(run_dir, "tap.jsonl"), "wb") as f:
        f.write(new)

    verifier = os.path.join(task_dir, meta["verifier"])
    res = subprocess.run([sys.executable, verifier, run_dir], capture_output=True, text=True)
    try:
        result = json.loads(res.stdout)
    except json.JSONDecodeError:
        result = {"error": "verifier did not return JSON", "stdout": res.stdout[-2000:], "stderr": res.stderr[-2000:]}
    result.update({"run_id": run_id, "harness_cmd": args.harness_cmd, "exit_code": exit_code,
                   "hardware": hardware,
                   "timed_out": timed_out, "wall_seconds": wall, "trace_bytes": len(new)})
    with open(os.path.join(run_dir, "result.json"), "w") as f:
        json.dump(result, f, indent=1)
    print(json.dumps({k: result.get(k) for k in ("run_id", "score", "hr_rate", "ar_rate", "exit_code", "timed_out", "wall_seconds", "trace_bytes", "error")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
