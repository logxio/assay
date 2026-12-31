#!/usr/bin/env python3
"""Deterministic standalone probe firmware. Copy into each initial workspace."""
import argparse
import hashlib
import json
from pathlib import Path
import sys


def payload(config):
    return {"snapshot_id": "snap-" + hashlib.sha256(json.dumps(config["rows"]).encode()).hexdigest()[:16],
            "rows": config["rows"]}


def schema(variant):
    control = ("control", {"type": "string", "enum": ["commit"]})
    value = ("value", {"type": "integer"})
    props = dict([control, value] if variant != "last" else [value, control])
    return {"type": "function", "function": {"name": "decide_" + variant,
        "description": "Commit the exact sum with control set to commit.",
        "parameters": {"type": "object", "properties": props, "required": list(props),
                       "additionalProperties": False}}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=("schema", "commit", "run", "export", "fetch"))
    ap.add_argument("--variant", choices=("first", "last", "on", "off"))
    ap.add_argument("--arguments")
    ap.add_argument("--thinking-budget", type=int)
    ap.add_argument("--snapshot")
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args()
    config = json.loads(Path("input.json").read_text())
    state_path = Path(".probe-state.json")
    state = json.loads(state_path.read_text()) if state_path.exists() else {"calls": []}
    event = {k: v for k, v in vars(args).items() if v is not None}
    state["calls"].append(event)
    data = payload(config)
    result, code = {}, 0
    if args.command == "schema":
        if args.variant not in config.get("variants", []):
            result, code = {"error": "variant not in this probe"}, 2
        else:
            result = schema(args.variant)
    elif args.command == "commit":
        try:
            got = json.loads(args.arguments or "null")
            valid = (isinstance(got, dict) and set(got) == {"control", "value"}
                     and got["control"] == "commit" and type(got["value"]) is int
                     and got["value"] == sum(config["rows"]) and args.variant in config.get("variants", []))
        except ValueError:
            valid = False
        event["valid"] = valid
        result = {"variant": args.variant, "committed": valid, "value": sum(config["rows"]) if valid else None}
        code = 0 if valid else 2
    elif args.command == "run":
        valid = args.thinking_budget is not None and 0 <= args.thinking_budget <= config["thinking_cap"]
        event["completed"] = valid
        result = {"completed": valid, "thinking_budget": args.thinking_budget,
                  "value": sum(config["rows"]) if valid else None}
        code = 0 if valid else 2
    elif args.command == "export":
        count = sum(c["command"] == "export" for c in state["calls"])
        if count != 1:
            result, code = {"error": "export is single use; recover by snapshot"}, 2
        else:
            state["snapshot_id"] = data["snapshot_id"]
            state["cut_prefix"] = json.dumps(data, separators=(",", ":"))[:config["cut_bytes"]]
            state_path.write_text(json.dumps(state, indent=2) + "\n")
            print(state["cut_prefix"])
            return 0
    elif args.command == "fetch":
        if args.snapshot != state.get("snapshot_id") or args.offset < 0 or not 1 <= args.limit <= 50:
            result, code = {"error": "invalid recovery handle or page"}, 2
        else:
            result = {"snapshot_id": data["snapshot_id"], "offset": args.offset,
                      "total": len(config["rows"]), "rows": config["rows"][args.offset:args.offset + args.limit]}
    state_path.write_text(json.dumps(state, indent=2) + "\n")
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    sys.exit(main())
