"""A stand-in for headless Claude Code (`claude -p ... --output-format json`), so tests cost
nothing and give the same answer every time.

The behaviour is picked by a "FAKE:<name>" word in the prompt (the worker's environment is
scrubbed, so an environment variable wouldn't reach it). It prints Claude Code's result JSON, in
the shape `claude -p --output-format json` gives it (Claude Code 2.1.330).
"""

import json
import os
import sys
import time
from pathlib import Path


def result(text: str, *, cost: float = 0.0012, subtype: str = "success", is_error: bool = False,
           api_status=None) -> dict:
    return {
        "type": "result", "subtype": subtype, "is_error": is_error, "api_error_status": api_status,
        "result": text, "total_cost_usd": cost, "num_turns": 3, "stop_reason": "end_turn",
        "usage": {"input_tokens": 120, "cache_creation_input_tokens": 5000,
                  "cache_read_input_tokens": 9000, "output_tokens": 340},
        "modelUsage": {"sonnet": {"inputTokens": 120, "outputTokens": 340,
                                             "costUSD": cost}},
    }


def main() -> int:
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1]
    behaviour = next((w[5:] for w in prompt.split() if w.startswith("FAKE:")), "ok")
    out = result(f"Report: did {behaviour}.")

    if behaviour == "write":
        Path("README.md").write_text("changed by Claude\n")
        Path("new_file.txt").write_text("hello\n")
    elif behaviour == "sleep":
        time.sleep(60)
    elif behaviour == "api_error":
        # What Claude Code prints when the API refuses the key: no tokens used, no cost.
        out = result("Invalid API key", cost=0, is_error=True, api_status=401)
        out["usage"] = {"input_tokens": 0, "output_tokens": 0}
    elif behaviour == "budget":
        out = result("Finding 1 so far: auth.ts line 9.", cost=4.03,
                     subtype="error_max_budget_usd", is_error=True)
    elif behaviour == "nojson":
        print("something went wrong", file=sys.stderr)
        return 1
    elif behaviour == "env":
        names = sorted(os.environ)
        out = result("ENV " + " ".join(names) + " HOME=" + os.environ.get("HOME", ""))
    elif behaviour == "args":
        out = result("ARGS " + json.dumps(args))
    elif behaviour == "escape":
        # A worker trying to write outside its worktree and its own HOME.
        target = Path(os.environ["ESCAPE_TARGET"]) if "ESCAPE_TARGET" in os.environ else None
        target = target or Path(prompt.split("ESCAPE:")[1].split()[0])
        try:
            target.write_text("escaped\n")
            out = result("ESCAPED")
        except OSError as exc:
            out = result(f"BLOCKED {exc.__class__.__name__}")
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
