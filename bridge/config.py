"""Loads the config (config/bridge.toml). Every threshold and switch lives there, nowhere else."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "bridge.toml"
EXAMPLE_CONFIG = REPO_ROOT / "config" / "bridge.example.toml"
DEFAULT_STATE_DIR = Path("~/.agent-orchestration-bridge").expanduser()
WORKER_KINDS = ("claude", "gemini")
STATES = ("queue", "working", "review", "accepted", "rejected")


class ConfigError(ValueError):
    """The config is missing or can't be used. The message says what to do about it."""


@dataclass(frozen=True)
class Price:
    """Gemini only: Claude Code reports its own cost."""
    model: str
    valid_from: date
    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal
    # For input tokens the provider served from its cache. None means "not set in the config":
    # cached input is then priced at the full input rate, which over-estimates, never under.
    cached_input_usd_per_mtok: Decimal | None = None


@dataclass(frozen=True)
class Repo:
    name: str
    path: Path
    visibility: str
    modes: tuple[str, ...] = ("read",)
    test_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class GitHubSettings:
    """The queue the runner works from (config [github]). Logins are kept in lower case, because
    GitHub treats them as case-insensitive."""
    queue_repo: str
    token_command: tuple[str, ...]
    owner_login: str
    allowed_logins: tuple[str, ...]
    poll_seconds: float
    label_stop: str
    label_queue: str
    label_working: str
    label_review: str
    label_accepted: str
    label_rejected: str

    @property
    def state_labels(self) -> tuple[str, ...]:
        return (self.label_queue, self.label_working, self.label_review, self.label_accepted,
                self.label_rejected)


@dataclass(frozen=True)
class Config:
    enabled: bool
    # The worker the runner starts: "claude" (headless Claude Code) or "gemini" (Gemini CLI).
    worker_kind: str
    # Has the owner accepted the active worker's provider's terms for private code?
    terms_approved: bool
    write_mode: bool
    # Money is Decimal, in the owner's own currency; usd_rate is that currency per US dollar.
    daily_cap: Decimal
    reserve_per_task: Decimal
    usd_rate: Decimal
    currency_symbol: str
    task_timeout_seconds: int
    max_concurrent_tasks: int
    max_review_rounds: int
    max_output_chars: int
    kill_switch_poll_seconds: float
    gemini_command: tuple[str, ...]
    claude_command: tuple[str, ...]
    # The active worker's model list and key (from [claude] or [gemini], by worker_kind).
    default_model: str
    allowed_models: tuple[str, ...]
    api_key_command: tuple[str, ...]
    prices: tuple[Price, ...]
    repos: tuple[Repo, ...]
    github: GitHubSettings
    path: Path = field(default=DEFAULT_CONFIG)
    state_dir: Path = field(default=DEFAULT_STATE_DIR)

    @property
    def db_path(self) -> Path:
        return self.state_dir / "bridge.db"

    @property
    def stop_file(self) -> Path:
        return self.state_dir / "STOP"

    @property
    def worktree_root(self) -> Path:
        return self.state_dir / "worktrees"

    @property
    def gemini_home(self) -> Path:
        return self.state_dir / "gemini-home"

    @property
    def claude_home(self) -> Path:
        return self.state_dir / "claude-home"

    def money(self, amount: Decimal | str) -> str:
        return f"{self.currency_symbol}{amount}"

    def repo(self, name: str) -> Repo | None:
        return next((r for r in self.repos if r.name == name), None)

    def price_for(self, model: str, on: date) -> Price | None:
        candidates = [p for p in self.prices if p.model == model and p.valid_from <= on]
        return max(candidates, key=lambda p: p.valid_from) if candidates else None


def load_config(path: Path | None = None, state_dir: Path | None = None) -> Config:
    path = Path(path or os.environ.get("BRIDGE_CONFIG") or DEFAULT_CONFIG)
    state_dir = Path(state_dir or os.environ.get("BRIDGE_STATE_DIR") or DEFAULT_STATE_DIR)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(
            f"there is no config at {path}. Copy the example and edit it:\n"
            f"    cp '{EXAMPLE_CONFIG}' '{path}'") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from exc
    try:
        return _config(raw, path, state_dir)
    except KeyError as exc:
        raise ConfigError(f"{path} has no {exc} setting; compare it with "
                          f"{EXAMPLE_CONFIG}") from exc


def _config(raw: dict, path: Path, state_dir: Path) -> Config:
    budget, limits = raw["budget"], raw["limits"]
    kind = raw["worker"]["kind"]
    if kind not in WORKER_KINDS:
        raise ConfigError(f"worker.kind must be one of {', '.join(WORKER_KINDS)}, not {kind!r}")
    active = raw[kind]
    prices = tuple(
        Price(
            model=p["model"],
            valid_from=date.fromisoformat(p["from"]),
            input_usd_per_mtok=Decimal(p["input_usd_per_mtok"]),
            output_usd_per_mtok=Decimal(p["output_usd_per_mtok"]),
            cached_input_usd_per_mtok=(Decimal(p["cached_input_usd_per_mtok"])
                                       if "cached_input_usd_per_mtok" in p else None),
        )
        for p in raw.get("gemini", {}).get("prices", [])
    )
    repos = tuple(
        Repo(
            name=r["name"],
            path=Path(r["path"]).expanduser(),
            visibility=r["visibility"],
            modes=tuple(r.get("modes", ["read"])),
            test_command=tuple(r.get("test_command", [])),
        )
        for r in raw.get("repos", [])
    )
    for r in repos:
        if r.visibility not in ("public", "private"):
            raise ConfigError(f"{r.name}: visibility must be 'public' or 'private'")
    return Config(
        enabled=raw["enabled"] is True,
        worker_kind=kind,
        terms_approved=active.get("terms_approved") is True,
        write_mode=raw["write_mode"] is True,
        daily_cap=Decimal(budget["daily_cap"]),
        reserve_per_task=Decimal(budget["reserve_per_task"]),
        usd_rate=Decimal(budget["usd_rate"]),
        currency_symbol=budget["currency_symbol"],
        task_timeout_seconds=int(limits["task_timeout_seconds"]),
        max_concurrent_tasks=int(limits["max_concurrent_tasks"]),
        max_review_rounds=int(limits["max_review_rounds"]),
        max_output_chars=int(limits["max_output_chars"]),
        kill_switch_poll_seconds=float(limits["kill_switch_poll_seconds"]),
        gemini_command=tuple(raw.get("gemini", {}).get("command", ["gemini"])),
        claude_command=tuple(raw.get("claude", {}).get("command", ["claude"])),
        default_model=active["default_model"],
        allowed_models=tuple(active["allowed_models"]),
        api_key_command=tuple(active["api_key_command"]),
        prices=prices,
        repos=repos,
        github=_github(raw["github"]),
        path=path,
        state_dir=state_dir,
    )


def _github(raw: dict) -> GitHubSettings:
    labels = raw["labels"]
    names = [labels[s] for s in STATES] + [labels["stop"]]
    # GitHub matches label names without regard to case, so two that differ only in case are one.
    if len({n.lower() for n in names}) != len(names):
        raise ConfigError("github.labels must all be different")
    owner = raw["owner_login"].lower()
    allowed = tuple(login.lower() for login in raw["allowed_logins"])
    if owner not in allowed:
        raise ConfigError("github.allowed_logins must include github.owner_login")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw["queue_repo"]):
        raise ConfigError("github.queue_repo must look like your-org/your-queue")
    return GitHubSettings(
        queue_repo=raw["queue_repo"],
        token_command=tuple(raw["token_command"]),
        owner_login=owner,
        allowed_logins=allowed,
        poll_seconds=float(raw["poll_seconds"]),
        label_stop=labels["stop"],
        label_queue=labels["queue"],
        label_working=labels["working"],
        label_review=labels["review"],
        label_accepted=labels["accepted"],
        label_rejected=labels["rejected"],
    )
