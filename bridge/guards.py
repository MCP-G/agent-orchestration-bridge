"""Checks every task must pass before it starts. Enforced in code, not in a prompt."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

from .config import REPO_ROOT, Config
from .store import Store


class Refused(Exception):
    """A task was refused. The message says why, in plain English."""


def code_fingerprint(config: Path, root: Path = REPO_ROOT) -> str:
    """A hash of the bridge's code and config as they are on disk now."""
    digest = hashlib.sha256()
    for path in [*sorted((root / "bridge").glob("*.py")), config]:
        content = path.read_bytes() if path.exists() else b""
        digest.update(path.name.encode() + b"\0" + content + b"\0")
    return digest.hexdigest()


def check_fresh(loaded: str, config: Path) -> None:
    """Refuse tasks in a bridge process whose code or config has changed on disk since it started.

    A process keeps the code and config it loaded. Without this check, one left running since
    before a guard was tightened would go on using the loose one.
    """
    if code_fingerprint(config) != loaded:
        raise Refused("this bridge process started before its code or config last changed, so it "
                      "would run old guards; restart it and try again")


def kill_switch_on(cfg: Config) -> bool:
    return (not cfg.enabled) or cfg.stop_file.exists()


def check_task(cfg: Config, store: Store, *, repo: str, mode: str, model: str,
               today: date | None = None) -> None:
    if kill_switch_on(cfg):
        raise Refused("the kill switch is on (config enabled = false, or the STOP file exists)")

    entry = cfg.repo(repo)
    if entry is None:
        raise Refused(f"{repo} is not on the repo allowlist in the config")
    if entry.visibility != "public" and not cfg.terms_approved:
        raise Refused(
            f"{repo} is private, and the owner has not accepted the {cfg.worker_kind} worker's "
            "provider for private code (terms_approved is false in the config)"
        )
    if not (Path(entry.path) / ".git").exists():
        raise Refused(f"{entry.path} is not a git checkout")

    if mode not in ("read", "write"):
        raise Refused("mode must be 'read' or 'write'")
    if mode == "write" and not cfg.write_mode:
        raise Refused("write mode is off; the worker may only do read-only tasks")
    if mode not in entry.modes:
        raise Refused(f"{repo} allows only these modes: {', '.join(entry.modes)}")

    if model not in cfg.allowed_models:
        raise Refused(f"model {model} is not in allowed_models")
    # Gemini's cost is priced from the config's table, so a model must have a price. Claude Code
    # reports its own cost and stops itself at --max-budget-usd, so it needs none.
    if cfg.worker_kind == "gemini" and cfg.price_for(model, today or date.today()) is None:
        raise Refused(f"no price is configured for {model}, so its cost can't be capped")

    if store.count_active() >= cfg.max_concurrent_tasks:
        raise Refused(f"{cfg.max_concurrent_tasks} tasks are already active; try again later")

    spent = store.spent_on(today or date.today())
    held = cfg.reserve_per_task * (store.count_active() + 1)
    if spent + held > cfg.daily_cap:
        raise Refused(
            f"daily cap reached: {cfg.money(f'{spent:.2f}')} spent today, "
            f"{cfg.money(f'{held:.2f}')} needed in reserve, cap {cfg.money(f'{cfg.daily_cap:.2f}')}"
        )


def check_follow_up(cfg: Config, parent: dict | None, *, parent_id: str, repo: str,
                    mode: str, used: int) -> tuple[int, str | None]:
    """A review round: send specific problems back to the worker on top of an earlier task.

    Returns (round number, commit to build on). A write round builds on the earlier task's own
    commit; a read round starts from the repo's default branch again. After max_review_rounds
    follow-ups the bridge refuses: two agents that can't agree need a person, not a third try.

    `used` is how many follow-ups the whole job has already had (Store.follow_ups_in_job): every
    round that ran anywhere under the first task, not just the ones in a straight line above
    this one. Counting only the line above let any number of follow-ups through, as long as each
    named the first task.
    """
    if parent is None:
        raise Refused(f"there is no task {parent_id} to follow up")
    if parent["repo"] != repo:
        raise Refused(f"a follow-up must be on the same repo as task {parent_id} "
                      f"({parent['repo']})")
    if parent["mode"] != mode:
        raise Refused(f"a follow-up must use the same mode as task {parent_id} "
                      f"({parent['mode']})")
    if parent["state"] not in ("review", "collected"):
        raise Refused(f"task {parent_id} has not finished with a result (state {parent['state']})")
    round_no = used + 2
    if used >= cfg.max_review_rounds:
        raise Refused(f"the job task {parent_id} belongs to has already had "
                      f"{cfg.max_review_rounds} review rounds; a person has to decide how to go on")
    if mode == "read":
        return round_no, None
    result = json.loads(parent["result_json"] or "{}")
    commits = [p["commit"] for p in result.get("proposed_writes", [])
               if p.get("kind") == "local_branch"]
    if not commits:
        raise Refused(f"task {parent_id} made no commit, so there is nothing to build on")
    return round_no, commits[0]
