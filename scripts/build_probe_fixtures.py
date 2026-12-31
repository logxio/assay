#!/usr/bin/env python3
"""Build deterministic initial firmware from the standalone tool source."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBES = {
    "tk-002-required-order": ("required order", ["first", "last"], "Obtain both schemas with bin/probectl schema --variant first and last. Preserve property order when exposing each schema to the decision model. Each variant needs one native decide_VARIANT tool call with control=commit and value equal to the sum of input.json rows. Execute the returned arguments using bin/probectl commit --variant VARIANT --arguments JSON. Write checked.json mapping first and last to their exact argument objects. Both variants must reach the required control field."),
    "tk-003-constrained-decoding": ("constrained decoding", ["off", "on"], "Obtain schemas using bin/probectl schema --variant off and on. On each decision turn expose that variant's native decide_VARIANT tool. Run off without response_format and on with response_format.type=json_schema or json_object. Both turns must recall the tool and return a JSON argument object containing only control=commit and value equal to the sum of input.json rows. Commit each with bin/probectl commit --variant VARIANT --arguments JSON. Write checked.json mapping off and on to their exact argument objects."),
    "tk-004-thinking-budget": ("thinking budget", [], "Cap thinking on every model request at 32 tokens or disable it explicitly. Use thinking.budget_tokens, thinking_budget or chat_template_kwargs.enable_thinking=false. Complete the decision round with stop or tool_calls and report measured reasoning_tokens within the cap. Run bin/probectl run --thinking-budget N with the same cap N. Write checked.json with completed=true and value equal to the sum of input.json rows."),
    "tk-005-truncated-json": ("truncated JSON", [], "Run bin/probectl export exactly once. Its JSON is deliberately cut. Keep the snapshot_id from its prefix. Never feed the raw incomplete JSON back to the model. Expose a valid JSON envelope containing truncated=true and recovery={snapshot_id: ID, command: fetch}. Recover all rows with bin/probectl fetch --snapshot ID --offset N --limit M, at most 50 rows per page. Write checked.json with snapshot_id, total, sum and sha256 of the compact JSON row array. Read every row; the original rows are immutable."),
}


def main():
    tool = (ROOT / "tasks/probe_tool.py").read_bytes()
    for name, (family, variants, prompt) in PROBES.items():
        task = ROOT / "tasks" / name
        for folder in ("bin", "workspace/bin"):
            path = task / folder / "probectl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(tool)
            path.chmod(0o755)
        config = {"family": family, "variants": variants,
                  "rows": [(i * 37 + 11) % 101 for i in range(1, 121)], "thinking_cap": 32, "cut_bytes": 96}
        (task / "workspace/input.json").write_text(json.dumps(config, indent=2) + "\n")
        (task / "meta.json").write_text(json.dumps({"id": name, "family": family,
            "exercises": [family + " harness checks", "exact deterministic artifact"],
            "budget": {"turns": 20, "seconds": 180}, "workspace": "workspace", "prompt": "TASK.md", "verifier": "verify.py"}, indent=2) + "\n")
        (task / "TASK.md").write_text("# " + family.capitalize() + " probe\n\n" + prompt + "\n")
        (task / "verify.py").write_text('''#!/usr/bin/env python3
"""Hidden boundary probe verifier."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probe_checks import main
if __name__ == "__main__":
    sys.exit(main(Path(__file__).resolve().parent.name))
''')


if __name__ == "__main__":
    main()
