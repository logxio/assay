#!/usr/bin/env python3
"""launch: run mini-SWE-agent for one Harness-Bench round with its model endpoint behind the tap.

Harness-Bench's generic_cli adapter starts this file once per prompt round with the process cwd at the task
workspace, which is where mini-SWE-agent's bash tool runs commands, so relative paths land where the oracle reads.
The launcher does three things, then replaces itself with the mini-SWE-agent CLI, so the process Harness-Bench
kills at the round timeout is the agent itself:

  route        When the Harness-Bench usage proxy is up (HARNESSBENCH_LLM_PROXY_URL and _ROUTES), register
               /mini-swe-agent/tap -> the tap and point LiteLLM's api_base at that route: mini-SWE-agent ->
               usage proxy -> tap -> model server, so both traces cover every call. Without the proxy, api_base
               is the tap.
  environment  Only PATH, locale, TERM, the user name, SHELL, TMPDIR and the HARNESSBENCH_* variables pass
               through. HOME is the sandbox, so the global config dir, LiteLLM caches and anything the model's
               commands write under ~ stay in the sandbox, and no provider key or base URL reaches LiteLLM or the
               model. MSWEA_CONFIGURED is what a finished first-run setup writes, MSWEA_COST_TRACKING=ignore_errors
               keeps a model without a price entry from ending the run, LITELLM_LOCAL_MODEL_COST_MAP keeps LiteLLM
               from fetching its price table over the network at import. NO_PROXY covers loopback: httpx, under
               LiteLLM's OpenAI client, takes a macOS system proxy from urllib but not its exception list, so
               without it the call to the loopback tap goes to the system proxy and comes back 502.
  command      The flags Harbor runs the Terminal-Bench leaderboard entry with
               (harbor-framework/harbor, src/harbor/agents/installed/mini_swe_agent.py): --yolo, --cost-limit 0,
               -c mini (the builtin config) followed by our overrides, --exit-immediately, stdin from /dev/null.
"""
import argparse
import json
import os
from pathlib import Path

ROUTE = "/mini-swe-agent/tap"
PASS_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME", "SHELL", "TMPDIR")


def main():
    ap = argparse.ArgumentParser(prog="launch")
    ap.add_argument("--mini", required=True, help="mini-swe-agent console script of the pinned environment")
    ap.add_argument("--config", required=True, help="mini-SWE-agent overrides layered on the builtin mini config")
    ap.add_argument("--tap-base", required=True, help="tap base URL with its version path")
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--sandbox", required=True)
    ap.add_argument("--trajectory-dir", required=True)
    args = ap.parse_args()

    api_base = args.tap_base
    proxy, routes = os.environ.get("HARNESSBENCH_LLM_PROXY_URL"), os.environ.get("HARNESSBENCH_LLM_PROXY_ROUTES")
    if proxy and routes:
        table = Path(routes)
        entries = json.loads(table.read_text(encoding="utf-8")) if table.is_file() else {}
        entries[ROUTE] = {"framework": "mini-swe-agent", "provider": "tap", "upstream": args.tap_base}
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text(json.dumps(entries, indent=2), encoding="utf-8")
        api_base = proxy.rstrip("/") + ROUTE

    env = {k: v for k, v in os.environ.items() if k in PASS_ENV or k.startswith("HARNESSBENCH_")}
    env.update(HOME=args.sandbox, MSWEA_CONFIGURED="true", MSWEA_COST_TRACKING="ignore_errors",
               LITELLM_LOCAL_MODEL_COST_MAP="True", NO_PROXY="127.0.0.1,localhost")

    prompt_file = Path(args.prompt_file)
    trajectory = Path(args.trajectory_dir) / (prompt_file.stem + ".traj.json")
    argv = [args.mini, "--yolo", "--task=" + prompt_file.read_text(encoding="utf-8"), "--output=" + str(trajectory),
            "--cost-limit", "0", "-c", "mini", "-c", args.config, "-c", "model.model_kwargs.api_base=" + api_base,
            "--exit-immediately"]
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.execve(args.mini, argv, env)


if __name__ == "__main__":
    main()
