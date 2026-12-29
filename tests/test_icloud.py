"""Repos in iCloud-synced folders: files whose contents are only in the cloud (bridge/icloud.py).

Git then fails with "fatal: mmap failed: Resource deadlock avoided". These tests fake that error at
the exact git call, because offloading a real file needs iCloud itself.
"""

import asyncio
import importlib.util
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from bridge import gitops, icloud
from bridge.config import EXAMPLE_CONFIG
from bridge.orchestrator import Orchestrator
from bridge.runner import NOT_STARTED_RETRIES, Runner
from tests.conftest import run
from tests.fake_github import QUEUE, REVIEW, RUNNER, FakeGitHub

ICLOUD_ERROR = "fatal: mmap failed: Resource deadlock avoided\n"
GOOD = "Repo: your-org/public\nMode: read\n---\nFAKE:ok Look at the README."


def offload(monkeypatch, when, times=None):
    """Make git fail the way it does on an offloaded file, for calls whose arguments `when`
    accepts. The real command runs first, so whatever it leaves behind is really there.
    Returns a counter of how many calls were failed."""
    real = subprocess.run
    seen = {"failed": 0}

    def fake(cmd, *args, **kwargs):
        result = real(cmd, *args, **kwargs)
        if cmd and cmd[0] == "git" and when(cmd) and (times is None or seen["failed"] < times):
            seen["failed"] += 1
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr=ICLOUD_ERROR)
        return result

    monkeypatch.setattr(gitops.subprocess, "run", fake)
    return seen


def adding_a_worktree(cmd):
    return "worktree" in cmd and "add" in cmd


def go(orch, fake="ok", follow_up_of=None):
    async def inner():
        started = await orch.delegate(repo="your-org/public", title=f"test {fake}",
                                      instructions=f"FAKE:{fake}", follow_up_of=follow_up_of)
        if started["state"] == "queued":
            await orch.wait(started["task_id"])
        return started
    return asyncio.run(inner())


def cycle(runner):
    async def inner():
        await runner.poll_once()
        await asyncio.gather(*runner.watchers.values())
    asyncio.run(inner())


# --- the git layer -------------------------------------------------------------------------------

def test_an_offloaded_file_is_never_taken_for_a_no(repo, monkeypatch):
    # check=False means "a no is an answer". An offloaded file is not a no.
    offload(monkeypatch, lambda cmd: "rev-parse" in cmd)
    with pytest.raises(icloud.NotOnDisk, match="Resource deadlock avoided"):
        gitops.git(repo["work"], "rev-parse", "--verify", "--quiet", "nope", check=False)


def test_a_real_no_is_still_a_no(repo):
    assert gitops.git(repo["work"], "rev-parse", "--verify", "--quiet", "nope",
                      check=False) == ""


def test_job_does_not_fall_back_to_the_folders_head_when_origin_main_is_offloaded(
        repo, monkeypatch):
    # If "is there an origin/main?" came back empty, the bridge would go on to the folder's own
    # HEAD. It must stop instead: HEAD can be someone's unfinished branch.
    run(repo["work"], "push", "-q", "origin", "main")
    offload(monkeypatch, lambda cmd: "rev-parse" in cmd and "origin/main^{commit}" in cmd)
    with pytest.raises(icloud.NotOnDisk):
        gitops.default_base(repo["work"])


def test_a_start_that_fails_half_way_leaves_no_branch_and_no_folder(repo, tmp_path, monkeypatch):
    offload(monkeypatch, adding_a_worktree)
    with pytest.raises(icloud.NotOnDisk):
        gitops.create_worktree(repo["work"], tmp_path / "wt", "abc123")
    assert "agent/gemini" not in run(repo["work"], "branch", "--list", "agent/gemini/*")
    assert not (tmp_path / "wt" / "work" / "abc123").exists()
    assert "abc123" not in run(repo["work"], "worktree", "list")


def test_cleaning_up_never_raises(repo, tmp_path, monkeypatch):
    offload(monkeypatch, lambda cmd: True)
    gitops.remove_worktree(repo["work"], tmp_path / "gone", "agent/gemini/x", keep_branch=False)


# --- the task ------------------------------------------------------------------------------------

def test_task_whose_repo_is_offloaded_is_not_started_and_costs_nothing(cfg, store, repo,
                                                                       monkeypatch):
    offload(monkeypatch, adding_a_worktree)
    task = store.get(go(Orchestrator(cfg, store))["task_id"])
    assert task["state"] == "not_started"
    assert task["started_at"] is None and not task["cost"]
    assert "iCloud had offloaded them" in task["error"]
    assert "Resource deadlock avoided" in task["error"]       # git's own words are kept
    assert "worker_started" not in {e["action"] for e in store.events(task["id"])}
    assert "agent/gemini" not in run(repo["work"], "branch", "--list", "agent/gemini/*")


def test_any_other_git_failure_at_the_start_is_still_a_failed_task(cfg, store, monkeypatch):
    real = subprocess.run

    def fake(cmd, *args, **kwargs):
        if cmd and cmd[0] == "git" and adding_a_worktree(cmd):
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: disk full\n")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(gitops.subprocess, "run", fake)
    task = store.get(go(Orchestrator(cfg, store))["task_id"])
    assert task["state"] == "failed" and "disk full" in task["error"]


def test_a_round_that_never_started_is_not_a_review_round(cfg, store, monkeypatch):
    orch = Orchestrator(cfg, store)
    first = go(orch)["task_id"]
    monkeypatch.setattr(gitops.subprocess, "run", subprocess.run)   # a handle to undo below
    seen = offload(monkeypatch, adding_a_worktree, times=3)
    for _ in range(3):
        assert store.get(go(orch, follow_up_of=first)["task_id"])["state"] == "not_started"
    assert seen["failed"] == 3 and store.follow_ups_in_job(first) == 0
    second = go(orch, follow_up_of=first)
    assert second["round"] == 2 and store.get(second["task_id"])["state"] == "review"


def test_a_round_that_ran_and_failed_still_counts(cfg, store):
    orch = Orchestrator(cfg, store)
    first = go(orch)["task_id"]
    failed = go(orch, "fail", follow_up_of=first)["task_id"]
    assert store.get(failed)["state"] == "failed" and store.get(failed)["started_at"]
    assert store.follow_ups_in_job(first) == 1


def test_a_task_that_failed_before_its_worker_started_is_not_a_round(cfg, store):
    orch = Orchestrator(cfg, store)
    first = go(orch)["task_id"]
    old = store.create_task(repo="your-org/public", title="t", instructions="i", mode="read",
                            model=cfg.default_model, requested_by="github:your-org/agent-queue#1",
                            state="failed", error="bridge error: git worktree add failed: "
                            + ICLOUD_ERROR, parent_id=first, round_no=2)
    assert store.get(old)["started_at"] is None
    assert store.follow_ups_in_job(first) == 0


# --- the issue ----------------------------------------------------------------------------------

def test_issue_goes_back_to_the_queue_waits_and_then_runs(cfg, store, monkeypatch):
    gh = FakeGitHub()
    runner = Runner(cfg, gh.client(cfg.github), RUNNER, Orchestrator(cfg, store))
    key = gh.add("Review the README", GOOD)
    offload(monkeypatch, adding_a_worktree, times=1)

    cycle(runner)
    issue = gh.items[key]
    assert issue.status == QUEUE                 # not review: nothing to review
    notes = [c for c in issue.comments if c.startswith("Not started")]
    assert len(notes) == 1 and "not a review round" in notes[0]
    assert "iCloud" in notes[0] and "Gemini result" not in "".join(issue.comments)
    assert runner.not_before[key] > 0

    cycle(runner)                                        # too soon: it waits its turn
    assert len(store.list()) == 1 and issue.status == QUEUE

    runner.not_before[key] = 0                           # the wait is over
    cycle(runner)
    assert issue.status == REVIEW
    assert sorted(t["state"] for t in store.list()) == ["not_started", "review"]
    assert store.latest_for(runner.ref(key))["state"] == "review"
    assert len([c for c in issue.comments if c.startswith("Not started")]) == 1


def test_a_waiting_issue_does_not_hold_up_the_one_behind_it(cfg, store, monkeypatch):
    gh = FakeGitHub()
    runner = Runner(cfg, gh.client(cfg.github), RUNNER, Orchestrator(cfg, store))
    stuck = gh.add("First", GOOD)
    offload(monkeypatch, adding_a_worktree, times=1)
    cycle(runner)
    assert gh.items[stuck].status == QUEUE
    behind = gh.add("Second", GOOD)
    cycle(runner)
    assert gh.items[behind].status == REVIEW
    assert gh.items[stuck].status == QUEUE


def test_after_its_tries_the_issue_is_posted_so_it_never_sits_unseen(cfg, store, monkeypatch):
    gh = FakeGitHub()
    runner = Runner(cfg, gh.client(cfg.github), RUNNER, Orchestrator(cfg, store))
    key = gh.add("Review the README", GOOD)
    offload(monkeypatch, adding_a_worktree)
    for _ in range(NOT_STARTED_RETRIES + 1):
        runner.not_before.clear()
        cycle(runner)
    issue = gh.items[key]
    assert issue.status == REVIEW
    assert len(store.list()) == NOT_STARTED_RETRIES + 1
    assert len([c for c in issue.comments if c.startswith("Not started")]) == 1
    result = [c for c in issue.comments if "Gemini result" in c]
    assert len(result) == 1 and "not_started" in result[0] and "iCloud" in result[0]


def test_if_the_issue_cannot_go_back_it_is_posted_instead(cfg, store, monkeypatch):
    gh = FakeGitHub()
    runner = Runner(cfg, gh.client(cfg.github), RUNNER, Orchestrator(cfg, store))
    key = gh.add("Review the README", GOOD)
    offload(monkeypatch, adding_a_worktree)
    gh.fail = lambda method, path, body: 503 if body == {"labels": [QUEUE]} else None
    cycle(runner)
    assert gh.items[key].status == REVIEW
    assert any("Gemini result" in c for c in gh.items[key].comments)


# --- switching downloads on ----------------------------------------------------------------------

CHILD = """
import ctypes, subprocess, sys
from bridge import icloud
lib = ctypes.CDLL(None)
assert lib.setiopolicy_np(3, 0, 1) == 0                      # start with downloads off
print(icloud.downloads_allowed())
print(icloud.allow_downloads())
print(icloud.downloads_allowed())
print(subprocess.run([sys.executable, "-c",                  # a process it starts
      "import ctypes; print(ctypes.CDLL(None).getiopolicy_np(3, 0))"],
      capture_output=True, text=True).stdout.strip())
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="iCloud is macOS only")
def test_runner_switches_downloads_on_and_its_children_inherit_it():
    out = subprocess.run([sys.executable, "-c", CHILD], capture_output=True, text=True,
                         cwd=Path(__file__).parents[1], check=True).stdout.splitlines()
    assert out[0] == "False"
    assert out[1] == ("iCloud downloads: on for the runner and the git commands it starts "
                      "(was off)")
    assert out[2] == "True"
    assert out[3] == "2"                                     # IOPOL_MATERIALIZE_DATALESS_FILES_ON


def test_runner_switches_downloads_on_before_it_touches_github(monkeypatch):
    from bridge import runner as runner_mod
    order = []
    monkeypatch.setattr(runner_mod.icloud, "allow_downloads",
                        lambda: order.append("icloud") or "iCloud downloads: on")
    monkeypatch.setattr(runner_mod, "read_token", lambda settings: order.append("token") or "t")

    class Stop(Exception):
        pass

    def client(*a, **k):
        raise Stop

    monkeypatch.setattr(runner_mod, "GitHubClient", client)
    monkeypatch.setenv("BRIDGE_CONFIG", str(EXAMPLE_CONFIG))
    with pytest.raises(Stop):
        runner_mod.main()
    assert order == ["icloud", "token"]


def test_the_service_is_installed_with_downloads_on():
    spec = importlib.util.spec_from_file_location(
        "runner_service", Path(__file__).parents[1] / "scripts" / "runner_service.py")
    service = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(service)
    plist = service.service_plist("/opt/homebrew/bin/uv", "/usr/bin:/bin", Path("/x/bridge.toml"))
    assert plist["MaterializeDatalessFiles"] is True
    assert plistlib.loads(plistlib.dumps(plist)) == plist       # launchd can read it
