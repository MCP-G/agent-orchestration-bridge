"""Guards that must hold before write mode is switched on."""

import dataclasses
import sys
from datetime import date
from decimal import Decimal

import pytest

from bridge import gemini, guards, sandbox
from bridge.orchestrator import Orchestrator
from tests.test_orchestrator import go


def write_cfg(cfg, **repo_changes):
    repos = tuple(dataclasses.replace(r, **repo_changes) for r in cfg.repos)
    return dataclasses.replace(cfg, write_mode=True, repos=repos)


# --- git hooks: worker code never runs through the bridge's own git calls -------------------

def test_hooks_planted_by_the_worker_never_run(cfg, store, tmp_path):
    mark = tmp_path / "hook-ran.txt"
    orch = Orchestrator(write_cfg(cfg), store)
    result = orch.collect(go(orch, "hook", mode="write", extra=f"MARK:{mark}")["task_id"])
    assert result["proposed_writes"], "the worker's change should still be committed"
    assert not mark.exists(), f"a planted hook ran: {mark.read_text()}"


# --- a repo's test_command runs in a sandbox ------------------------------------------

@pytest.mark.skipif(not sandbox.available(), reason="sandbox-exec is macOS only")
def test_test_command_cannot_write_outside_or_reach_the_internet(cfg, store, tmp_path):
    outside = tmp_path / "escaped.txt"
    orch = Orchestrator(write_cfg(cfg, test_command=(sys.executable, "escape.py")), store)
    result = orch.collect(go(orch, "escape", mode="write", extra=f"OUTSIDE:{outside}")["task_id"])
    tests = result["evidence"]["tests"]
    assert tests["sandboxed"] is True
    assert tests["exit_code"] == 0
    assert "write:denied" in tests["output_tail"] and "net:denied" in tests["output_tail"]
    assert not outside.exists()


def test_test_command_is_not_run_where_there_is_no_sandbox(cfg, store, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: False)
    outside = tmp_path / "escaped.txt"
    orch = Orchestrator(write_cfg(cfg, test_command=(sys.executable, "escape.py")), store)
    result = orch.collect(go(orch, "escape", mode="write", extra=f"OUTSIDE:{outside}")["task_id"])
    tests = result["evidence"]["tests"]
    assert (tests["sandboxed"], tests["exit_code"]) == (False, None)
    assert tests["output_tail"].startswith("not run")
    assert not outside.exists()


# --- a task can't spend more than its reserve -----------------------------------------

def test_task_is_stopped_once_it_spends_its_reserve(cfg, store, monkeypatch):
    monkeypatch.setattr(gemini, "BUDGET_POLL_SECONDS", 0.2)
    # A cap below what the fake transcript costs.
    cfg = dataclasses.replace(cfg, reserve_per_task=Decimal("0.50"))
    orch = Orchestrator(cfg, store)      # 20 s timeout: the budget check must stop it first
    task = store.get(go(orch, "transcript_sleep")["task_id"])
    assert task["error"] == "stopped: over_budget"
    assert Decimal(task["cost"]) >= cfg.reserve_per_task


def test_spent_so_far_is_nothing_before_the_transcript_exists(cfg):
    assert gemini.spent_so_far(cfg, "0123456789ab", "test-model", date.today()) == 0


# --- an out-of-date bridge process refuses tasks ------------------------------------------

def test_bridge_whose_code_changed_since_start_refuses_tasks(cfg, store):
    orch = Orchestrator(cfg, store)
    orch.fingerprint = "code from before the last change"
    started = go(orch, "ok")
    assert started["state"] == "refused"
    assert "restart it" in started["reason"]


def test_fingerprint_follows_code_and_config(tmp_path):
    (tmp_path / "bridge").mkdir()
    code, config = tmp_path / "bridge" / "guards.py", tmp_path / "bridge.toml"
    code.write_text("old = 1\n")
    config.write_text("write_mode = false\n")
    before = guards.code_fingerprint(config, tmp_path)
    assert guards.code_fingerprint(config, tmp_path) == before
    config.write_text("write_mode = true\n")
    assert guards.code_fingerprint(config, tmp_path) != before
    config.write_text("write_mode = false\n")
    code.write_text("old = 2\n")
    assert guards.code_fingerprint(config, tmp_path) != before
