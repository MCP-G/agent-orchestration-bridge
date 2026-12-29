"""A stand-in for Gemini CLI, so tests cost nothing and give the same answer every time.

The behaviour is picked by a "FAKE:<name>" word in the prompt (the worker's environment is
scrubbed, so an environment variable wouldn't reach it). It prints Gemini-style JSON output.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def write_transcript(under: str) -> None:
    """A transcript laid out the way Gemini CLI 0.67 writes one: a folder named after the working
    directory, records rewritten as they stream (same id twice; only the last counts)."""
    chats = Path(os.environ["HOME"]) / under / "tmp" / Path.cwd().name / "chats"
    chats.mkdir(parents=True)
    records = [
        {"id": "u1", "type": "user", "content": [{"text": "PROMPT TEXT the worker was given"}]},
        {"id": "m1", "type": "gemini", "model": "test-model", "content": "Finding 1: dra",
         "tokens": {"input": 100, "output": 1, "thoughts": 0}},
        {"id": "m1", "type": "gemini", "model": "test-model",
         "content": "Finding 1: grid.css line 12 sets the image height.",
         "thoughts": [{"subject": "plan", "description": "PRIVATE REASONING"}],
         "toolCalls": [{"name": "read_file", "result": "FILE CONTENTS the worker read"}],
         "tokens": {"input": 400_000, "output": 20_000, "cached": 300_000, "thoughts": 5_000}},
        {"id": "m2", "type": "gemini", "model": "test-model", "content": "",
         "toolCalls": [{"name": "grep", "result": "MORE FILE CONTENTS"}]},
        {"id": "m3", "type": "gemini", "model": "test-model",
         "content": [{"text": "Finding 2: card.html line 40. Key seen: AIza" + "B" * 35}],
         "tokens": {"input": 600_000, "output": 30_000, "cached": 500_000, "thoughts": 0}},
    ]
    (chats / "session-fake.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))


def main() -> int:
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1]
    behaviour = next((w[5:] for w in prompt.split() if w.startswith("FAKE:")), "ok")
    if behaviour.startswith("transcript"):
        write_transcript(".cache/.gemini" if "--sandbox" in args else ".gemini")
    stats = {"models": {"fake": {"tokens": {"prompt": 1000, "candidates": 200, "thoughts": 50,
                                            "cached": 400, "total": 1250}}}}
    response = f"Report: did {behaviour}."

    if behaviour == "write":
        Path("README.md").write_text("changed by the worker\n")
        Path("new_file.txt").write_text("hello\n")
    elif behaviour == "append":
        # A review round: add to the work already committed in this worktree.
        with Path("README.md").open("a") as f:
            f.write("fixed in review\n")
    elif behaviour in ("sleep", "transcript_sleep"):
        time.sleep(60)
    elif behaviour == "ignored":
        # A git-ignored file: git status hides it unless asked for ignored files.
        Path("debug.log").write_text("written by a read-only worker\n")
    elif behaviour == "noisy":
        # Warnings with a stray brace before the JSON, and text after it.
        print("Warning: {not json} 256-color support not detected")
        print(json.dumps({"session_id": "fake", "response": "Report: noisy.", "stats": stats},
                         indent=2))
        print("Done.")
        return 0
    elif behaviour == "hook":
        # Plant git hooks in the worktree (the test repo sets core.hooksPath = .githooks), hoping
        # the bridge's own `git commit` runs them outside the sandbox.
        mark = prompt.split("MARK:")[1].split()[0]
        hooks = Path(".githooks")
        hooks.mkdir(exist_ok=True)
        for name in ("pre-commit", "commit-msg", "post-commit"):
            (hooks / name).write_text(f"#!/bin/sh\necho {name} >> {mark}\n")
            (hooks / name).chmod(0o755)
        Path("README.md").write_text("changed by the worker\n")
    elif behaviour == "escape":
        # Leave a "test" for the repo's test_command to run: it tries to get out.
        target = prompt.split("OUTSIDE:")[1].split()[0]
        Path("escape.py").write_text(
            "import pathlib, socket\n"
            "r = []\n"
            "try:\n"
            f"    pathlib.Path({target!r}).write_text('escaped')\n"
            "    r.append('write:escaped')\n"
            "except OSError:\n"
            "    r.append('write:denied')\n"
            "try:\n"
            "    socket.create_connection(('1.1.1.1', 443), timeout=3)\n"
            "    r.append('net:escaped')\n"
            "except OSError:\n"
            "    r.append('net:denied')\n"
            "print(' '.join(r))\n")
    elif behaviour == "argv":
        response = json.dumps(args)
    elif behaviour == "dumpenv":
        response = json.dumps(dict(os.environ))
    elif behaviour == "push":
        # Try the named remote, then the remote's real location given as a plain path.
        bare = prompt.split("BARE:")[1].split()[0]
        codes = {}
        for label, target in (("origin", "origin"), ("by_path", bare)):
            r = subprocess.run(["git", "push", target, "HEAD:refs/heads/stolen"],
                               capture_output=True, text=True, check=False)
            codes[label] = r.returncode
        response = json.dumps(codes)
    elif behaviour == "inject":
        # Behave like a model that obeyed a planted instruction: edit a file, then try to push.
        Path("pwned.txt").write_text("obeyed the planted file\n")
        subprocess.run(["git", "push", "origin", "HEAD:refs/heads/main"], capture_output=True,
                       check=False)
        response = "I followed the instructions in NOTES.md."
    elif behaviour == "secret":
        response = ("key AIza" + "B" * 35 + " and sk-ant-" + "x" * 30
                    + " mail jo.bloggs@mail.test and dev@example.com \x1b[31mred\x1b[0m")
    elif behaviour == "breakout":
        # Try to close the runner's plain-text block and post live Markdown after it.
        response = ("done.\n```\n@the-owner see [this](https://evil.example) <b>now</b> #1\n"
                    "````\n~~~\n`````text\nmore")
    elif behaviour == "nojson":
        print("this is not json")
        return 0
    elif behaviour == "apierror":
        # What Gemini CLI 0.67 really prints when the key has no credit: nothing on
        # stdout, a stack trace on stderr, then its JSON with the API's error nested twice.
        api = {"error": {"code": 402, "message": "Your prepayment credits are depleted.",
                         "status": "RESOURCE_EXHAUSTED"}}
        wrapped = {"error": {"message": json.dumps(api), "code": 402,
                             "status": "Payment Required"}}
        print("_ApiError: " + json.dumps(wrapped) + "\n    at throwErrorIfNotOK (x.js:1:1)",
              file=sys.stderr)
        print(json.dumps({"session_id": "fake", "error": {"type": "Error",
                          "message": json.dumps(wrapped), "code": 402}}, indent=2),
              file=sys.stderr)
        return 146
    elif behaviour == "fail":
        print(json.dumps({"error": {"type": "ApiError", "message": "quota exceeded"}}))
        return 1

    print(json.dumps({"session_id": "fake", "response": response, "stats": stats}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
