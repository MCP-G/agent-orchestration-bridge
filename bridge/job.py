"""Reads the header at the top of a job issue. Strict on purpose: anything it doesn't recognise is
refused with the reason, never guessed at.

    Repo: your-org/your-repo
    Mode: read
    Model: sonnet            (optional)
    Follow-up of: #12        (optional: a review round of that issue's task)
    ---
    Instructions for the worker...

Test commands are not set from an issue: they come only from the config (`test_command`), so nobody
who can write an issue can choose what runs on the owner's Mac.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .guards import Refused

KEYS = {"repo": "repo", "mode": "mode", "model": "model", "follow-up of": "follow_up_of"}
ISSUE_REF = re.compile(r"^#(\d{1,9})$")
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_HEADER_LINES = 10
SEPARATOR = re.compile(r"^-{3,}$")          # three or more dashes: a Markdown horizontal rule


@dataclass(frozen=True)
class Job:
    repo: str
    mode: str
    instructions: str
    model: str | None = None
    follow_up_of: int | None = None


def parse(body: str | None) -> Job:
    text = (body or "").replace("\r\n", "\n").strip()
    lines = text.split("\n")
    try:
        cut = next(i for i, line in enumerate(lines) if SEPARATOR.match(line.strip()))
    except StopIteration:
        raise Refused("the issue has no header: it must start with 'Repo:' and 'Mode:' lines, "
                      "then a line with only '---', then the instructions") from None
    if cut > MAX_HEADER_LINES:
        raise Refused(f"the header is longer than {MAX_HEADER_LINES} lines")

    fields: dict[str, str] = {}
    for line in lines[:cut]:
        if not line.strip():
            continue
        name, sep, value = line.partition(":")
        key = KEYS.get(name.strip().lower())
        if not sep or key is None:
            raise Refused(f"unknown header line '{line.strip()[:60]}'; allowed: Repo, Mode, "
                          "Model, Follow-up of")
        if key in fields:
            raise Refused(f"'{name.strip()}' appears twice in the header")
        fields[key] = value.strip()

    for required in ("repo", "mode"):
        if not fields.get(required):
            raise Refused(f"the header has no '{required.capitalize()}:' line")
    if not REPO_NAME.match(fields["repo"]):
        raise Refused(f"'{fields['repo'][:60]}' is not a repo name like your-org/your-repo")
    if fields["mode"] not in ("read", "write"):
        raise Refused("Mode must be 'read' or 'write'")
    follow = fields.get("follow_up_of") or None
    ref = ISSUE_REF.match(follow) if follow else None
    if follow and not ref:
        raise Refused(f"'Follow-up of' must be an issue number like #12, not '{follow[:30]}'")

    instructions = "\n".join(lines[cut + 1:]).strip()
    if not instructions:
        raise Refused("there are no instructions after the '---' line")
    return Job(repo=fields["repo"], mode=fields["mode"], instructions=instructions,
               model=fields.get("model") or None, follow_up_of=int(ref[1]) if ref else None)
