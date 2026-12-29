"""Where a job starts, and how many review rounds one job may have.

A job must not start from whatever the repo folder has checked out, and the review-round limit must
not be dodged by follow-ups that all name the first task.
"""

import asyncio
import dataclasses
import json
import subprocess

from bridge.orchestrator import Orchestrator
from tests.conftest import run


def go(orch, fake, *, mode="read", follow_up_of=None):
    async def inner():
        started = await orch.delegate(repo="your-org/public", title=f"test {fake}",
                                      instructions=f"FAKE:{fake}", mode=mode,
                                      follow_up_of=follow_up_of)
        if started["state"] == "queued":
            await orch.wait(started["task_id"])
        return started
    return asyncio.run(inner())


def commit(work, text, message):
    (work / "README.md").write_text(text)
    run(work, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-am",
        message)
    return run(work, "rev-parse", "HEAD").strip()


def on_a_feature_branch(repo):
    """Main is on origin; the folder then moves to an unfinished feature branch, as people's do."""
    work = repo["work"]
    run(work, "push", "-q", "origin", "main")
    main_sha = run(work, "rev-parse", "main").strip()
    run(work, "checkout", "-q", "-b", "feature/half-done")
    feature_sha = commit(work, "half-done feature\n", "wip")
    return main_sha, feature_sha


# --- the base commit ---------------------------------------------------------------------------

def test_read_job_starts_from_origin_main_not_the_folders_branch(cfg, store, repo):
    main_sha, feature_sha = on_a_feature_branch(repo)
    task = store.get(go(Orchestrator(cfg, store), "ok")["task_id"])
    assert task["base_sha"] == main_sha != feature_sha
    assert json.loads(task["result_json"])["base"] == {"sha": main_sha, "from": "origin/main"}
    # The folder itself is exactly as it was: same branch, same files, nothing staged.
    work = repo["work"]
    assert run(work, "rev-parse", "--abbrev-ref", "HEAD").strip() == "feature/half-done"
    assert (work / "README.md").read_text() == "half-done feature\n"
    assert run(work, "status", "--porcelain").strip() == ""


def test_write_job_builds_on_origin_main_not_on_unfinished_work(cfg, store, repo):
    main_sha, feature_sha = on_a_feature_branch(repo)
    orch = Orchestrator(dataclasses.replace(cfg, write_mode=True), store)
    task = store.get(go(orch, "write", mode="write")["task_id"])
    branch = f"agent/gemini/{task['id']}"
    work = repo["work"]
    assert run(work, "rev-parse", f"{branch}^").strip() == main_sha
    # The worker's commit doesn't contain the half-done feature.
    in_branch = subprocess.run(["git", "-C", str(work), "merge-base", "--is-ancestor",
                                feature_sha, branch], check=False)
    assert in_branch.returncode == 1


def test_job_fetches_first_so_a_stale_folder_still_gets_todays_main(cfg, store, repo, tmp_path):
    run(repo["work"], "push", "-q", "origin", "main")
    stale = run(repo["work"], "rev-parse", "origin/main").strip()
    # Someone else merges to main on GitHub; this folder hasn't fetched since.
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(repo["bare"]), str(other)],
                   check=True)
    merged = commit(other, "merged by someone else\n", "merged elsewhere")
    run(other, "push", "-q", "origin", "main")
    task = store.get(go(Orchestrator(cfg, store), "ok")["task_id"])
    assert task["base_sha"] == merged != stale


def test_origin_out_of_reach_uses_the_last_fetched_main_and_says_so(cfg, store, repo, tmp_path):
    main_sha, _ = on_a_feature_branch(repo)
    run(repo["work"], "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    task = store.get(go(Orchestrator(cfg, store), "ok")["task_id"])
    base = json.loads(task["result_json"])["base"]
    assert base["sha"] == main_sha
    assert base["from"] == "origin/main as last fetched (the refresh from origin failed)"


def test_folder_with_nothing_on_origin_starts_from_its_own_commit(cfg, store, repo):
    # The fixture's origin is empty (nothing was ever pushed), like a brand-new local repo.
    head = run(repo["work"], "rev-parse", "HEAD").strip()
    task = store.get(go(Orchestrator(cfg, store), "ok")["task_id"])
    base = json.loads(task["result_json"])["base"]
    assert base["sha"] == head and "the folder's current commit" in base["from"]


# --- review rounds are counted per job, not per chain ------------------------------------------

def test_follow_ups_that_all_name_the_first_task_share_one_limit(cfg, store):
    orch = Orchestrator(cfg, store)
    first = go(orch, "ok")["task_id"]
    rounds = [go(orch, "ok", follow_up_of=first) for _ in range(cfg.max_review_rounds)]
    assert [r["round"] for r in rounds] == [2, 3]
    assert [r["rounds_left"] for r in rounds] == [1, 0]
    refused = go(orch, "ok", follow_up_of=first)
    assert refused["state"] == "refused" and "a person has to decide" in refused["reason"]


def test_a_mix_of_chained_and_sideways_follow_ups_is_still_one_job(cfg, store):
    orch = Orchestrator(cfg, store)
    first = go(orch, "ok")["task_id"]
    second = go(orch, "ok", follow_up_of=first)["task_id"]      # round 2, chained
    go(orch, "ok", follow_up_of=first)                          # round 3, sideways
    for parent in (first, second):
        assert go(orch, "ok", follow_up_of=parent)["state"] == "refused"


def test_a_refused_follow_up_does_not_use_up_a_round(cfg, store):
    orch = Orchestrator(dataclasses.replace(cfg, write_mode=True), store)
    first = go(orch, "ok")["task_id"]
    assert go(orch, "ok", mode="write", follow_up_of=first)["state"] == "refused"   # wrong mode
    assert store.follow_ups_in_job(first) == 0
    assert go(orch, "ok", follow_up_of=first)["round"] == 2
