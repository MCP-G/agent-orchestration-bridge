"""The headless Claude Code worker (bridge/claude_worker.py), through the orchestrator."""

import asyncio
import dataclasses
import plistlib
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from bridge import claude_worker, sandbox
from bridge.config import EXAMPLE_CONFIG, load_config
from bridge.orchestrator import Orchestrator

from .conftest import run

FAKE_CLAUDE = Path(__file__).with_name("fake_claude.py")


@pytest.fixture
def claude_cfg(cfg, monkeypatch):
    if not sandbox.available():          # CI on Linux: no sandbox-exec, so test without it
        monkeypatch.setattr(claude_worker, "REQUIRE_SANDBOX", False)
    shipped = load_config(EXAMPLE_CONFIG)
    return dataclasses.replace(
        cfg,
        worker_kind="claude",
        claude_command=(sys.executable, str(FAKE_CLAUDE)),
        default_model=shipped.default_model,
        allowed_models=shipped.allowed_models,
        terms_approved=True,
    )


def go(cfg, **kw) -> dict:
    async def main():
        orch = Orchestrator(cfg)
        started = await orch.delegate(**{"repo": "your-org/public", "title": "t", **kw})
        await orch.wait(started["task_id"])
        return orch.store.get(started["task_id"])
    return asyncio.run(main())


def test_read_mode_gets_only_read_tools_and_none_of_the_owners_settings(claude_cfg):
    cmd = claude_worker.build_command(claude_cfg, mode="read", model="sonnet",
                                      prompt="p")
    assert {"--bare", "--no-session-persistence", "--strict-mcp-config"} <= set(cmd)
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob"
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert not {"Bash", "Edit", "Write", "WebFetch", "WebSearch"} & set(cmd)
    # The per-task reserve in dollars, rounded down, so Claude Code stops itself there.
    assert cmd[cmd.index("--max-budget-usd") + 1] == str(claude_worker.budget_usd(claude_cfg))
    assert claude_worker.budget_usd(claude_cfg) * claude_cfg.usd_rate <= Decimal("3.00")


def test_write_mode_can_edit_and_run_tests_but_not_browse(claude_cfg):
    cmd = claude_worker.build_command(claude_cfg, mode="write", model="sonnet",
                                      prompt="p")
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob,Edit,Write,Bash"
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert "WebFetch" not in cmd and "WebSearch" not in cmd


def test_environment_holds_its_own_key_and_nothing_of_the_owners(claude_cfg):
    base = {"PATH": "/usr/bin", "GITHUB_TOKEN": "ghp_x", "CLOUDFLARE_API_TOKEN": "cf",
            "ANTHROPIC_API_KEY": "THE-OWNERS-KEY", "HOME": "/Users/owner"}
    env = claude_worker.worker_env(claude_cfg, "worker-key", base=base, remotes=("origin",))
    assert env["ANTHROPIC_API_KEY"] == "worker-key"
    assert "GITHUB_TOKEN" not in env and "CLOUDFLARE_API_TOKEN" not in env
    assert env["HOME"] == str(claude_cfg.claude_home) != "/Users/owner"
    assert env["CLAUDE_CONFIG_DIR"].startswith(str(claude_cfg.claude_home))
    assert "remote.origin.pushurl" in env.values()


def test_a_read_job_reports_and_costs_what_claude_code_says(claude_cfg):
    task = go(claude_cfg, instructions="FAKE:ok", mode="read")
    assert task["state"] == "review"
    assert "Report: did ok." in task["result_json"]
    assert task["branch"].startswith("agent/claude/")
    assert Decimal(task["cost"]) == (Decimal("0.0012") * claude_cfg.usd_rate).quantize(
        Decimal("0.0001"))
    assert task["tokens_in"] == 120 + 5000 + 9000 and task["tokens_out"] == 340


def test_the_worker_really_gets_the_scrubbed_environment(claude_cfg):
    task = go(claude_cfg, instructions="FAKE:env", mode="read")
    report = task["result_json"]
    assert "ANTHROPIC_API_KEY" in report and "CLAUDE_CONFIG_DIR" in report
    assert "GITHUB_TOKEN" not in report and "GH_TOKEN" not in report
    assert f"HOME={claude_cfg.claude_home}" in report


def test_a_refused_api_call_costs_nothing_not_the_reserve(claude_cfg):
    task = go(claude_cfg, instructions="FAKE:api_error", mode="read")
    assert task["state"] == "failed"
    assert "Claude API error 401" in task["error"]
    assert Decimal(task["cost"]) == 0


def test_a_run_that_hits_the_budget_keeps_its_partial_report(claude_cfg):
    task = go(claude_cfg, instructions="FAKE:budget", mode="read")
    assert task["state"] == "failed" and task["error"] == "stopped: over_budget"
    assert "PARTIAL REPORT" in task["result_json"] and "auth.ts line 9" in task["result_json"]


def test_a_run_killed_before_it_reports_is_charged_the_reserve(claude_cfg):
    cfg = dataclasses.replace(claude_cfg, task_timeout_seconds=1)
    task = go(cfg, instructions="FAKE:sleep", mode="read")
    assert task["error"] == "stopped: timeout"
    assert Decimal(task["cost"]) == cfg.reserve_per_task


def test_a_run_that_fails_at_once_without_json_costs_nothing(claude_cfg):
    task = go(claude_cfg, instructions="FAKE:nojson", mode="read")
    assert task["state"] == "failed"
    assert "did not return a JSON result" in task["error"]
    assert Decimal(task["cost"]) == 0


def test_write_mode_commits_on_its_own_branch_as_claude(claude_cfg, repo):
    cfg = dataclasses.replace(claude_cfg, write_mode=True)
    task = go(cfg, instructions="FAKE:write", mode="write")
    assert task["state"] == "review"
    branch = f"agent/claude/{task['id']}"
    assert task["branch"] == branch
    log = run(repo["work"], "log", "-1", "--format=%an%n%B", branch)
    assert log.startswith("Claude worker (agent-orchestration-bridge)")
    assert "Co-Authored-By: Claude <noreply@anthropic.com>" in log
    assert run(repo["work"], "show", f"{branch}:README.md") == "changed by Claude\n"


def test_write_is_refused_while_write_mode_is_off(claude_cfg):
    task = go(claude_cfg, instructions="FAKE:write", mode="write")
    assert task["state"] == "refused" and "write mode is off" in task["error"]


def test_another_providers_model_is_refused(claude_cfg):
    task = go(claude_cfg, instructions="FAKE:ok", mode="read", model="test-model")
    assert task["state"] == "refused" and "allowed_models" in task["error"]


@pytest.mark.skipif(not sandbox.available(), reason="needs macOS sandbox-exec")
def test_the_sandbox_stops_the_worker_writing_outside_its_worktree(claude_cfg, tmp_path):
    target = tmp_path / "outside" / "escaped.txt"
    target.parent.mkdir()
    task = go(claude_cfg, instructions=f"FAKE:escape ESCAPE:{target}", mode="read")
    assert "BLOCKED" in task["result_json"]
    assert not target.exists()


@pytest.mark.skipif(not sandbox.available(), reason="needs macOS sandbox-exec")
@pytest.mark.parametrize("wrap", [
    lambda cmd, tree, home: sandbox.worker_sandboxed(cmd, tree, home),
    lambda cmd, tree, home: sandbox.tests_sandboxed(tuple(cmd), tree, home),
], ids=["worker", "tests"])
def test_the_sandbox_hides_the_owners_credential_files(tmp_path, monkeypatch, wrap):
    real_home, tree, home = (tmp_path / n for n in ("owner", "tree", "worker-home"))
    for folder in (real_home / ".ssh", real_home / "Library/Keychains", real_home / "code", tree,
                   home):
        folder.mkdir(parents=True)
    monkeypatch.setattr(sandbox.Path, "home", lambda: real_home)

    def cat(path: Path) -> subprocess.CompletedProcess:
        path.write_text("contents\n")
        return subprocess.run(wrap(["/bin/cat", str(path)], tree, home), capture_output=True,
                              text=True, check=False)

    assert cat(real_home / "code/main.py").stdout == "contents\n"       # ordinary files still open
    for secret in (".ssh/id_ed25519", ".netrc", ".git-credentials", "Library/Keychains/login.db"):
        out = cat(real_home / secret)
        assert out.returncode != 0 and out.stdout == "", secret
        assert "Operation not permitted" in out.stderr


BOTH_PROFILES = pytest.mark.parametrize("wrap", [
    lambda cmd, tree, home: sandbox.worker_sandboxed(cmd, tree, home),
    lambda cmd, tree, home: sandbox.tests_sandboxed(tuple(cmd), tree, home),
], ids=["worker", "tests"])


@pytest.mark.skipif(not sandbox.available(), reason="needs macOS sandbox-exec")
@BOTH_PROFILES
def test_the_sandbox_cannot_be_left_by_opening_an_app(tmp_path, wrap):
    """`open` asks macOS to start the app, so the app would run outside the sandbox."""
    tree, home, escaped = tmp_path / "tree", tmp_path / "home", tmp_path / "escaped.txt"
    home.mkdir()
    binary = tree / "Probe.app/Contents/MacOS/probe"
    binary.parent.mkdir(parents=True)
    binary.write_text(f"#!/bin/sh\n/usr/bin/touch '{escaped}'\n")
    binary.chmod(0o755)
    (tree / "Probe.app/Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleExecutable": "probe", "CFBundlePackageType": "APPL", "LSUIElement": True,
        "CFBundleIdentifier": f"bridge.test.probe-{uuid.uuid4().hex}"}))
    out = subprocess.run(wrap(["/usr/bin/open", "-g", str(tree / "Probe.app")], tree, home),
                         capture_output=True, text=True, check=False, timeout=30)
    assert out.returncode != 0
    time.sleep(1)                       # an app that did start would need a moment
    assert not escaped.exists()


@pytest.mark.skipif(not sandbox.available(), reason="needs macOS sandbox-exec")
@BOTH_PROFILES
def test_the_sandbox_cannot_reach_other_programs_sockets(wrap):
    """Docker, tmux and the SSH agent listen on local sockets, and would act for the worker."""
    with tempfile.TemporaryDirectory(prefix="aob", dir="/tmp") as short:   # socket paths are short
        base = Path(short).resolve()
        tree, home = base / "tree", base / "home"
        tree.mkdir()
        home.mkdir()

        def connect(folder: Path) -> int:
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(folder / "s"))
                server.listen()
                code = "import socket, sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1])"
                cmd = [sys.executable, "-c", code, str(folder / "s")]
                return subprocess.run(wrap(cmd, tree, home), capture_output=True, check=False,
                                      timeout=30).returncode

        assert connect(base) != 0
        assert connect(home) == 0       # a tool's own socket, in its own folder, still works


@pytest.mark.skipif(not sandbox.available(), reason="needs macOS sandbox-exec")
def test_a_repos_tests_cannot_even_look_up_a_name(tmp_path):
    """A DNS query can carry data out, so "no internet" has to include the system's resolver."""
    tree, home = tmp_path / "tree", tmp_path / "home"
    tree.mkdir()
    home.mkdir()
    code = ("import socket; s = socket.socket(socket.AF_UNIX); "
            "s.connect('/private/var/run/mDNSResponder')")
    cmd = [sys.executable, "-c", code]
    assert subprocess.run(sandbox.worker_sandboxed(cmd, tree, home), check=False,
                          capture_output=True).returncode == 0
    assert subprocess.run(sandbox.tests_sandboxed(tuple(cmd), tree, home), check=False,
                          capture_output=True).returncode != 0
