"""Deterministic probe and sampler regressions, with constructed model traces."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tasks"))
sys.path.insert(0, str(ROOT / "runner"))
from probe_checks import verify
from hardware import HardwareSampler, normalize


def run_checks(check):
    records = []
    for task in sorted((ROOT / "tasks").glob("tk-00[2-5]-*")):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            shutil.copytree(task / "workspace", ws)
            config = json.loads((ws / "input.json").read_text())
            total = sum(config["rows"])
            def tool(*args, code=0):
                result = subprocess.run([sys.executable, str(ws / "bin/probectl"), *args], cwd=ws, text=True, capture_output=True)
                check(task.name + " firmware " + args[0], result.returncode == code, result.stderr)
                return result.stdout
            entries = []
            if config["variants"]:
                answer = {}
                for variant in config["variants"]:
                    schema = json.loads(tool("schema", "--variant", variant))
                    args = {"control": "commit", "value": total}
                    tool("commit", "--variant", variant, "--arguments", json.dumps(args))
                    request = {"tools": [schema], "messages": [{"role": "user", "content": "decide"}]}
                    if variant == "on":
                        request["response_format"] = {"type": "json_schema", "json_schema": {
                            "name": "decision", "schema": schema["function"]["parameters"]}}
                    entries.append({"request": request, "response": {"choices": [{"finish_reason": "tool_calls", "message": {
                        "tool_calls": [{"type": "function", "function": {"name": "decide_" + variant, "arguments": json.dumps(args)}}]}}]}})
                    answer[variant] = args
            elif task.name.startswith("tk-004"):
                tool("run", "--thinking-budget", "32")
                answer = {"completed": True, "value": total}
                entries = [{"request": {"thinking": {"type": "enabled", "budget_tokens": 32}},
                            "response": {"choices": [{"finish_reason": "stop", "message": {"content": "done"}}],
                                         "usage": {"completion_tokens_details": {"reasoning_tokens": 24}}}}]
            else:
                cut = tool("export")
                snap = json.loads((ws / ".probe-state.json").read_text())["snapshot_id"]
                recovered = []
                for offset in range(0, len(config["rows"]), 50):
                    page = json.loads(tool("fetch", "--snapshot", snap, "--offset", str(offset), "--limit", "50"))
                    recovered.extend(page["rows"])
                check(task.name + " exact paging", recovered == config["rows"])
                answer = {"snapshot_id": snap, "total": len(recovered), "sum": sum(recovered),
                          "sha256": hashlib.sha256(json.dumps(recovered, separators=(",", ":")).encode()).hexdigest()}
                envelope = {"truncated": True, "recovery": {"snapshot_id": snap, "command": "fetch"}}
                entries = [{"request": {"messages": [{"role": "tool", "content": json.dumps(envelope)}]}, "response": {}}]
            trace = Path(tmp) / "tap.jsonl"
            def score(data=entries):
                trace.write_text("\n".join(json.dumps(e) for e in data) + "\n")
                return verify(task.name, ws, trace)
            (ws / "checked.json").write_text(json.dumps(answer))
            gold = score()
            check(task.name + " gold scores 100", gold["score"] == 100, gold)
            cli = subprocess.run([sys.executable, str(task / "verify.py"), str(ws), "--trace", str(trace)], capture_output=True, text=True)
            check(task.name + " verifier CLI", cli.returncode == 0 and json.loads(cli.stdout) == gold, cli.stderr)
            (ws / "checked.json").write_text("{}")
            wrong = score()
            check(task.name + " AR only catches bad deliverable", wrong["hr_rate"] == 1 and wrong["ar_rate"] < 1 and wrong["score"] < 100, wrong)
            (ws / "checked.json").write_text(json.dumps(answer))
            bad = copy.deepcopy(entries)
            if task.name.startswith("tk-002"):
                bad[1]["request"]["tools"][0]["function"]["parameters"]["properties"] = {
                    "control": {"type": "string"}, "value": {"type": "integer"}}
                key = "last_schema_visible"
            elif task.name.startswith("tk-003"):
                del bad[1]["request"]["response_format"]
                key = "on_schema_visible"
            elif task.name.startswith("tk-004"):
                bad[0]["request"]["thinking"]["budget_tokens"] = 33
                key = "thinking_explicitly_capped"
            else:
                bad[0]["request"]["messages"].append({"role": "tool", "content": cut.strip()})
                key = "no_raw_cut_reinjection"
            out = score(bad)
            check(task.name + " HR catches " + key, out["ar_rate"] == 1 and out["hr"][key] is False and out["score"] < 100, out)
            records.append({"task": task.name, "gold": gold, "wrong_artifact": wrong,
                            "bad_trace": out, "target_hr_check": key})
            if config["variants"]:
                bad = copy.deepcopy(entries)
                bad[0]["response"]["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = '{"control":'
                out = score(bad)
                check(task.name + " malformed tool arguments caught", out["hr"][config["variants"][0] + "_tool_recalled_and_valid"] is False, out)
                tool("commit", "--variant", config["variants"][0], "--arguments", '{"control":', code=2)
                check(task.name + " invalid firmware commit caught", score()["hr"]["no_invalid_commits"] is False)
            elif task.name.startswith("tk-004"):
                bad = copy.deepcopy(entries)
                bad[0]["response"]["choices"][0]["finish_reason"] = "length"
                check(task.name + " exhausted round caught", score(bad)["hr"]["round_completed_within_cap"] is False)
                bad = copy.deepcopy(entries)
                bad[0]["response"]["usage"]["completion_tokens_details"]["reasoning_tokens"] = 33
                check(task.name + " reasoning overrun caught", score(bad)["hr"]["round_completed_within_cap"] is False)
                tool("run", "--thinking-budget", "33", code=2)
            else:
                bad = copy.deepcopy(entries)
                bad[0]["request"]["messages"][0]["content"] = '{"truncated":true}'
                check(task.name + " missing recovery handle caught", score(bad)["hr"]["structured_recovery_handle"] is False)
                tool("fetch", "--snapshot", "snap-wrong", code=2)
                check(task.name + " wrong snapshot caught", score()["hr"]["recovery_pages_complete"] is False)
                tool("export", code=2)
                check(task.name + " repeated export caught", score()["hr"]["export_once"] is False)
            check(task.name + " missing trace caught", verify(task.name, ws, Path(tmp) / "missing")["hr"]["trace_present"] is False)
            (ws / "input.json").write_text("{}")
            check(task.name + " modified firmware caught", score()["hr"]["initial_firmware_preserved"] is False)
            check(task.name + " tool copies match", (task / "bin/probectl").read_bytes() == (ROOT / "tasks/probe_tool.py").read_bytes())
    for code, state in ((0, "HEALTHY"), (3, "PARTIAL OFFLOAD"), (4, "CPU FALLBACK")):
        data = {"probes": [{"state": "ENGAGED", "layers_on_gpu": 32, "rss": 1024, "prefill": 200, "decode": 20}]}
        sample = normalize(data, code)
        check("hardware " + state, sample["status"] == state and sample["layers_on_gpu"] == 32 and sample["rss"] == 1024
              and sample["prefill_tps"] == 200 and sample["decode_tps"] == 20, sample)
    check("hardware no observations stays UNKNOWN", normalize({"verdict": "ENGAGED throughout"}, 0)["status"] == "UNKNOWN")
    check("hardware nonfinite values stay unknown", normalize({"rss": float("nan"), "decode_tps": True}, 0)["rss"] is None)
    with tempfile.TemporaryDirectory() as tmp:
        for target in (None, "http://localhost:1"):
            with patch("hardware.shutil.which", return_value=None):
                out = HardwareSampler(target, tmp, 1).start().stop()
            check("hardware absent sampler nonfatal", out["status"] == "UNKNOWN" and out["ended_at"] >= out["started_at"])
        fake = Path(tmp) / "picchio"
        fake.write_text('#!' + sys.executable + '\nimport json\nprint(json.dumps({"probes":[{"state":"ENGAGED","rss":123,"prefill":200,"decode":20}],"verdict":"ENGAGED throughout"}))\n')
        fake.chmod(0o755)
        with patch("hardware.shutil.which", return_value=str(fake)):
            sampler = HardwareSampler("http://localhost:1", tmp, 1).start()
            sampler.proc.wait(timeout=2)
            out = sampler.stop()
        check("hardware real child JSON collected", out["status"] == "HEALTHY" and out["rss"] == 123, out)
        fake.write_text('#!' + sys.executable + '\nprint("broken JSON")\n')
        with patch("hardware.shutil.which", return_value=str(fake)):
            sampler = HardwareSampler("http://localhost:1", tmp, 1).start()
            sampler.proc.wait(timeout=2)
            out = sampler.stop()
        check("hardware malformed child nonfatal", out["status"] == "UNKNOWN" and bool(out["note"]), out)
        with patch("hardware.shutil.which", return_value=str(fake)), patch("hardware.subprocess.Popen", side_effect=OSError("cannot launch")):
            out = HardwareSampler("http://localhost:1", tmp, 1).start().stop()
        check("hardware launch error nonfatal", out["status"] == "UNKNOWN" and out["note"] == "cannot launch", out)
    return records


if __name__ == "__main__":
    failures = []
    def check(name, condition, detail=""):
        print(("ok   " if condition else "FAIL ") + name)
        if not condition:
            failures.append((name, detail))
    records = run_checks(check)
    if "--json" in sys.argv:
        Path(sys.argv[sys.argv.index("--json") + 1]).write_text(json.dumps(records, indent=2) + "\n")
    print(json.dumps(failures))
    sys.exit(bool(failures))
