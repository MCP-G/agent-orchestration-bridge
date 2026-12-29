"""Review rounds (follow_up_of) and discarding used worker branches."""

import asyncio
import dataclasses
import json

import pytest

from bridge import gitops
from bridge.orchestrator import Orchestrator
from tests.conftest import run


def go(orch, fake, *, repo="your-org/public", mode="read", follow_up_of=None):
    async def inner():
        started = await orch.delegate(repo=repo, title=f"test {fake}",
                                      instructions=f"FAKE:{fake}", mode=mode,
                                      follow_up_of=follow_up_of)
        if started["state"] == "queued":
            await orch.wait(started["task_id"])
        return started
    return asyncio.run(inner())


def test_read_round_gets_the_previous_report_and_counts_rounds(cfg, store):
    orch = Orchestrator(cfg, store)
    first = go(orch, "ok")["task_id"]
    second = go(orch, "argv", follow_up_of=first)
    assert second["round"] == 2 and second["rounds_left"] == 1
    prompt = json.loads(orch.collect(second["task_id"])["report"])
    prompt = prompt[prompt.index("-p") + 1]
    assert f"review round 2 of task {first}" in prompt
    assert "<<<PREVIOUS REPORT\nReport: did ok.\nPREVIOUS REPORT>>>" in prompt
    assert orch.status(second["task_id"])["parent_id"] == first


def test_a_round_too_many_is_refused_and_asks_for_a_person(cfg, store):
    orch = Orchestrator(cfg, store)
    task = go(orch, "ok")["task_id"]
    for _ in range(cfg.max_review_rounds):
        task = go(orch, "ok", follow_up_of=task)["task_id"]
    refused = go(orch, "ok", follow_up_of=task)
    assert refused["state"] == "refused"
    assert "a person has to decide" in refused["reason"]
    assert store.get(refused["task_id"])["parent_id"] == task


@pytest.mark.parametrize("change, words", [
    ({"repo": "your-org/readonly"}, "same repo"),
    ({"mode": "write"}, "same mode"),
])
def test_follow_up_must_match_repo_and_mode(cfg, store, change, words):
    orch = Orchestrator(dataclasses.replace(cfg, write_mode=True), store)
    first = go(orch, "ok")["task_id"]
    refused = go(orch, "ok", follow_up_of=first, **change)
    assert refused["state"] == "refused" and words in refused["reason"]


def test_follow_up_of_an_unknown_or_unfinished_task_is_refused(cfg, store):
    orch = Orchestrator(cfg, store)
    assert "no task" in go(orch, "ok", follow_up_of="nope")["reason"]
    # Private repos are refused in the test config, so this parent never ran.
    refused_parent = go(orch, "ok", repo="your-org/private")["task_id"]
    assert store.get(refused_parent)["state"] == "refused"
    again = go(orch, "ok", repo="your-org/private", follow_up_of=refused_parent)
    assert "not finished" in again["reason"]


def test_write_round_builds_on_the_previous_commit(cfg, store, repo):
    orch = Orchestrator(dataclasses.replace(cfg, write_mode=True), store)
    first = go(orch, "write", mode="write")["task_id"]
    (p1,) = orch.collect(first)["proposed_writes"]
    second = go(orch, "append", mode="write", follow_up_of=first)["task_id"]
    (p2,) = orch.collect(second)["proposed_writes"]

    assert p2["base"] == p1["commit"]                     # started from round 1's commit
    assert "+fixed in review" in p2["diff"] and "new_file.txt" not in p2["diff"]
    assert run(repo["work"], "merge-base", "--is-ancestor", p1["commit"], p2["commit"]) == ""
    readme = run(repo["work"], "show", f"{p2['branch']}:README.md")
    assert readme == "changed by the worker\nfixed in review\n"
    assert run(repo["work"], "show", "main:README.md") == "original\n"   # main untouched


def test_write_round_needs_a_commit_to_build_on(cfg, store):
    orch = Orchestrator(dataclasses.replace(cfg, write_mode=True), store)
    first = go(orch, "ok", mode="write")["task_id"]
    assert "nothing to build on" in go(orch, "ok", mode="write", follow_up_of=first)["reason"]


def test_discard_branch_removes_only_that_tasks_branch(cfg, store, repo):
    orch = Orchestrator(dataclasses.replace(cfg, write_mode=True), store)
    task = go(orch, "write", mode="write")["task_id"]
    branch = f"agent/gemini/{task}"
    assert branch in run(repo["work"], "branch", "--list", "agent/*")

    assert orch.discard_branch(task) == {"task_id": task, "branch": branch, "deleted": True}
    assert run(repo["work"], "branch", "--list", "agent/*").strip() == ""
    assert orch.discard_branch(task)["deleted"] is False          # already gone: no error
    assert run(repo["work"], "branch", "--list", "main").strip() == "* main"
    actions = [e["action"] for e in store.events(task)]
    assert actions.count("branch_discarded") == 2


def test_discard_branch_refuses_other_branch_names(repo):
    for name in ("main", "agent/someone/x", "agent/gemini/../main"):
        with pytest.raises(ValueError):
            gitops.delete_agent_branch(repo["work"], name)
