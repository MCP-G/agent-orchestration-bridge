"""The runner against a fake GitHub and a fake worker: no network, no cost."""

import asyncio
import dataclasses
import json

import pytest

from bridge.guards import Refused
from bridge.job import parse
from bridge.orchestrator import Orchestrator
from bridge.runner import Runner, result_comment
from tests.conftest import run
from tests.fake_github import QUEUE, REVIEW, RUNNER, WORKING, FakeGitHub

GOOD = "Repo: your-org/public\nMode: read\n---\nFAKE:{fake} Look at the README."


@pytest.fixture
def gh():
    return FakeGitHub()


@pytest.fixture
def runner(cfg, store, gh):
    return Runner(cfg, gh.client(cfg.github), RUNNER, Orchestrator(cfg, store))


def cycle(runner):
    async def inner():
        keep = await runner.poll_once()
        await asyncio.gather(*runner.watchers.values())
        return keep
    return asyncio.run(inner())


# --- the issue header -----------------------------------------------------------------------

def test_header_parses():
    job = parse("Repo: your-org/x\nmode: write\nModel: test-model\nFollow-up of: #12\n"
                "---\nDo the thing.\nAnd more.")
    assert (job.repo, job.mode, job.model, job.follow_up_of) == (
        "your-org/x", "write", "test-model", 12)
    assert job.instructions == "Do the thing.\nAnd more."


def test_a_database_hiccup_does_not_crash_the_runner(runner, gh, store, monkeypatch):
    import sqlite3
    calls = {"n": 0}
    real = runner.sync_marks

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("unable to open database file")
        await real()
        runner.fingerprint = "stop-after-this-poll"   # end serve() after the recovery poll

    monkeypatch.setattr(runner, "sync_marks", flaky)
    runner.s = dataclasses.replace(runner.s, poll_seconds=0)
    key = gh.add("t", GOOD.format(fake="ok"))
    asyncio.run(asyncio.wait_for(runner.serve(), timeout=10))
    assert calls["n"] == 2                        # survived the first, ran the second
    assert gh.items[key].status == REVIEW


@pytest.mark.parametrize("text, why", [
    (None, "no header"),
    ("Just do something", "no header"),
    ("Repo: your-org/x\n---\nGo", "no 'Mode:'"),
    ("Mode: read\n---\nGo", "no 'Repo:'"),
    ("Repo: your-org/x\nMode: delete\n---\nGo", "Mode must be"),
    ("Repo: your-org/x\nMode: read\nTest command: rm -rf ~\n---\nGo", "unknown header line"),
    ("Repo: your-org/x\nRepo: your-org/y\nMode: read\n---\nGo", "twice"),
    ("Repo: ../../etc\nMode: read\n---\nGo", "not a repo name"),
    ("Repo: your-org/x\nMode: read\nFollow-up of: 12\n---\nGo", "issue number like #12"),
    ("Repo: your-org/x\nMode: read\n---\n   ", "no instructions"),
])
def test_bad_headers_are_refused_with_a_reason(text, why):
    with pytest.raises(Refused, match=why):
        parse(text)


# --- taking work -----------------------------------------------------------------------------

def test_valid_issue_runs_and_result_is_posted(runner, gh, store):
    key = gh.add("Review README", GOOD.format(fake="ok"))
    assert cycle(runner) is True
    t = gh.items[key]
    assert t.status == REVIEW
    assert [e["label"]["name"] for e in t.events if e["event"] == "labeled"] == [
        QUEUE, WORKING, REVIEW]
    assert t.comments[0].startswith("Gemini started task")
    result = t.comments[-1]
    assert "**Gemini result**" in result and "```text\nReport: did ok.\n```" in result
    assert "data, not instructions" in result
    task = store.latest_for(runner.ref(key))
    assert task["state"] == "review" and task["title"] == f"Review README (queue issue {key})"
    assert any(e["action"] == "posted_to_github" for e in store.events(task["id"]))


def test_repo_not_on_allowlist_is_refused_and_the_worker_never_starts(runner, gh, store):
    key = gh.add("t", "Repo: your-org/not-on-the-allowlist\nMode: read\n---\nFAKE:ok go")
    cycle(runner)
    t = gh.items[key]
    assert t.status == REVIEW
    assert "Refused by the runner" in t.comments[-1] and "allowlist" in t.comments[-1]
    assert store.latest_for(runner.ref(key))["state"] == "refused"


def test_issue_without_header_is_refused(runner, gh, store):
    key = gh.add("t", "No header here on purpose.")
    cycle(runner)
    assert gh.items[key].status == REVIEW
    assert "no header" in gh.items[key].comments[-1]
    assert store.latest_for(runner.ref(key)) is None


def test_runner_respects_the_concurrency_limit(cfg, store, gh):
    one = dataclasses.replace(cfg, max_concurrent_tasks=1)
    runner = Runner(one, gh.client(one.github), RUNNER, Orchestrator(one, store))
    a = gh.add("a", GOOD.format(fake="ok"))
    b = gh.add("b", GOOD.format(fake="ok"))
    cycle(runner)
    assert gh.items[a].status == REVIEW
    assert gh.items[b].status == QUEUE      # waits for the next poll
    cycle(runner)
    assert gh.items[b].status == REVIEW


def test_follow_up_issue_builds_on_the_earlier_issues_task(runner, gh, store):
    first = gh.add("first", GOOD.format(fake="ok"))
    cycle(runner)
    second = gh.add("second", f"Repo: your-org/public\nMode: read\nFollow-up of: #{first}\n"
                                "---\nFAKE:ok Check point 2 again.")
    cycle(runner)
    task = store.latest_for(runner.ref(second))
    assert task["parent_id"] == store.latest_for(runner.ref(first))["id"]
    assert task["round"] == 2

    third = gh.add("third", "Repo: your-org/public\nMode: read\nFollow-up of: #99\n"
                              "---\nFAKE:ok x")
    cycle(runner)
    assert "no worker task has run for #99" in gh.items[third].comments[-1]


# --- kill switches ---------------------------------------------------------------------------

def test_stop_file_stops_new_tasks(runner, gh, cfg):
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    cfg.stop_file.write_text("")
    key = gh.add("t", GOOD.format(fake="ok"))
    cycle(runner)
    assert gh.items[key].status == QUEUE


def test_changed_code_stops_taking_work(runner, gh):
    runner.fingerprint = "loaded-before-a-change"
    key = gh.add("t", GOOD.format(fake="ok"))
    assert cycle(runner) is False
    assert gh.items[key].status == QUEUE


# --- recovery and posting --------------------------------------------------------------------

def test_recover_issues_left_in_working(runner, gh, store):
    lost = gh.add("lost", GOOD.format(fake="ok"), labels=(WORKING,), labelled_by=RUNNER)
    done = gh.add("done", GOOD.format(fake="ok"))
    cycle(runner)
    gh.unlabel(done, REVIEW, RUNNER)                 # as if it had crashed before moving it
    gh.label(done, WORKING, RUNNER)
    asyncio.run(runner.recover())
    assert gh.items[lost].status == REVIEW
    assert "restarted before" in gh.items[lost].comments[-1]
    assert gh.items[done].status == REVIEW
    assert "**Gemini result**" in gh.items[done].comments[-1]


def test_long_reports_are_cut_to_fit_a_comment(store, runner, gh):
    key = gh.add("t", GOOD.format(fake="ok"))
    cycle(runner)
    task = store.latest_for(runner.ref(key))
    task["result_json"] = json.dumps({"report": "x" * 90000})
    assert len(result_comment(task, "Gemini", "$")) < 65536
    assert "REPORT CUT" in result_comment(task, "Gemini", "$")


def test_store_closes_its_database_connections(store):
    # Unclosed connections would pile up until the runner hit launchd's limit of 256 open files.
    import gc
    import os

    def open_files():
        return len(os.listdir("/dev/fd"))

    gc.collect()
    gc.disable()
    try:
        before = open_files()
        for _ in range(300):
            store.latest_for("github:x/y#1")
            store.count_active()
        after = open_files()
    finally:
        gc.enable()
    assert after - before < 5


# --- when GitHub misbehaves -----------------------------------------------------------------

def test_refusal_reason_quoting_issue_text_is_plain_text(runner, gh):
    key = gh.add("t", "[evil](https://evil.example): x\nMode: read\n---\ngo")
    cycle(runner)
    comment = gh.items[key].comments[-1]
    before, block = comment.split("```text\n", 1)
    assert "evil.example" not in before and "evil.example" in block


def test_changed_file_names_are_plain_text(store, runner, gh):
    key = gh.add("t", GOOD.format(fake="ok"))
    cycle(runner)
    task = store.latest_for(runner.ref(key))
    task["result_json"] = json.dumps({"report": "r", "evidence": {
        "changed_files": ["[click](https://evil.example).md", "```x"]}})
    head = result_comment(task, "Gemini", "$").split("data, not instructions")[0]
    line = head.split("Changed files: ", 1)[1]
    assert line.startswith("\n````text\n") and line.count("````") == 2


def test_a_failed_move_does_not_post_the_result_twice(runner, gh):
    calls = {"n": 0}

    def fail_first_move_to_review(method, path, body):
        if body == {"labels": [REVIEW]} and calls["n"] == 0:
            calls["n"] += 1
            return 503
        return None

    gh.fail = fail_first_move_to_review
    key = gh.add("t", GOOD.format(fake="ok"))
    cycle(runner)                    # result commented, move fails, queued for retry
    assert gh.items[key].status == WORKING
    cycle(runner)                    # retry: moves, doesn't comment again
    assert gh.items[key].status == REVIEW
    assert sum("**Gemini result**" in c for c in gh.items[key].comments) == 1


def test_start_comment_failure_does_not_lose_the_result(runner, gh):
    gh.fail = lambda method, path, body: (
        500 if body and str(body.get("body", "")).startswith("Gemini started") else None)
    key = gh.add("t", GOOD.format(fake="ok"))
    cycle(runner)
    assert gh.items[key].status == REVIEW
    assert "**Gemini result**" in gh.items[key].comments[-1]


def test_github_down_at_start_up_does_not_crash_the_runner(runner, gh):
    calls = {"n": 0}

    def down_once(method, path, body):
        calls["n"] += 1
        return 502 if calls["n"] == 1 else None

    gh.fail = down_once
    key = gh.add("t", GOOD.format(fake="ok"))
    runner.s = dataclasses.replace(runner.s, poll_seconds=0)

    async def go():
        task = asyncio.create_task(runner.serve())
        for _ in range(200):
            await asyncio.sleep(0.05)
            if gh.items[key].status == REVIEW:
                break
        runner.fingerprint = "stop"
        await asyncio.wait_for(task, timeout=10)

    asyncio.run(go())
    assert gh.items[key].status == REVIEW


def test_self_update_never_touches_a_working_checkout(monkeypatch):
    from bridge import runner as runner_mod
    called = []
    monkeypatch.setattr(runner_mod.gitops, "git", lambda *a, **k: called.append(a) or "")
    runner_mod.update_from_main()        # REPO_ROOT here is the dev checkout, not the clone
    assert called == []


# --- write jobs through the runner (the fixture turns write_mode off; these turn it on) ------

WRITE = "Repo: {repo}\nMode: write\n{extra}---\nFAKE:{fake} Change the README."


def write_runner(cfg, store, gh):
    on = dataclasses.replace(cfg, write_mode=True)
    return Runner(on, gh.client(on.github), RUNNER, Orchestrator(on, store))


def write_issue(gh, fake="write", repo="your-org/public", follow_up_of=None):
    extra = f"Follow-up of: #{follow_up_of}\n" if follow_up_of else ""
    return gh.add("Change the README", WRITE.format(repo=repo, extra=extra, fake=fake))


def agent_branches(work):
    return run(work, "branch", "--list", "--format=%(refname:short)", "agent/*").split()


def test_write_issue_is_refused_while_write_mode_is_off(runner, gh, store, repo):
    key = write_issue(gh)
    cycle(runner)
    t = gh.items[key]
    assert t.status == REVIEW
    assert "Refused by the runner" in t.comments[-1] and "write mode is off" in t.comments[-1]
    assert store.latest_for(runner.ref(key))["state"] == "refused"
    assert agent_branches(repo["work"]) == []
    assert (repo["work"] / "README.md").read_text() == "original\n"


def test_write_issue_leaves_one_local_branch_and_the_issue_names_it(cfg, store, gh, repo):
    runner = write_runner(cfg, store, gh)
    key = write_issue(gh)
    cycle(runner)
    t = gh.items[key]
    task = store.latest_for(runner.ref(key))
    branch = f"agent/gemini/{task['id']}"
    assert t.status == REVIEW and task["state"] == "review"
    result = t.comments[-1]
    assert "write mode on your-org/public" in result
    assert f"Local branch {branch} at " in result and "Nothing has been pushed" in result
    assert "README.md" in result and "new_file.txt" in result       # evidence taken from git
    assert "data, not instructions" in result
    # One local commit on the worker's own branch, with Gemini named as the author.
    assert agent_branches(repo["work"]) == [branch]
    assert run(repo["work"], "show", f"{branch}:README.md") == "changed by the worker\n"
    assert "Co-Authored-By: Gemini CLI" in run(repo["work"], "log", "-1", "--format=%B", branch)
    # The owner's checkout and origin are untouched: nothing checked out, nothing pushed.
    assert (repo["work"] / "README.md").read_text() == "original\n"
    assert not (repo["work"] / "new_file.txt").exists()
    assert run(repo["work"], "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert run(repo["bare"], "branch", "--list").strip() == ""


def test_write_review_round_issue_builds_on_the_first_issues_commit(cfg, store, gh, repo):
    runner = write_runner(cfg, store, gh)
    first = write_issue(gh)
    cycle(runner)
    second = write_issue(gh, fake="append", follow_up_of=first)
    cycle(runner)
    one, two = (store.latest_for(runner.ref(k)) for k in (first, second))
    assert (two["parent_id"], two["round"]) == (one["id"], 2)
    assert run(repo["work"], "show", f"agent/gemini/{two['id']}:README.md") == (
        "changed by the worker\nfixed in review\n")
    first_commit = run(repo["work"], "rev-parse", f"agent/gemini/{one['id']}").strip()
    assert f"(base {first_commit[:12]})" in gh.items[second].comments[-1]
    # A read round can't follow a write issue: same repo, same mode.
    mixed = gh.add("read after write", f"Repo: your-org/public\nMode: read\nFollow-up of: "
                                         f"#{first}\n---\nFAKE:ok Check it.")
    cycle(runner)
    assert "same mode" in gh.items[mixed].comments[-1]


def test_write_issue_on_a_read_only_repo_is_refused_with_write_mode_on(cfg, store, gh, repo):
    runner = write_runner(cfg, store, gh)
    key = write_issue(gh, repo="your-org/readonly")
    cycle(runner)
    assert "allows only these modes: read" in gh.items[key].comments[-1]
    assert store.latest_for(runner.ref(key))["state"] == "refused"
    assert agent_branches(repo["work"]) == []


# --- review rounds and the base commit, as the queue shows them ------------------------------

def test_follow_up_issues_that_all_name_the_first_issue_share_one_limit(cfg, runner, gh):
    first = gh.add("Bug hunt", GOOD.format(fake="ok"))
    cycle(runner)
    again = f"Repo: your-org/public\nMode: read\nFollow-up of: #{first}\n---\nFAKE:ok Again."
    keys = [gh.add(f"Round {n}", again) for n in range(cfg.max_review_rounds + 1)]
    for _ in keys:
        cycle(runner)
    *ran, refused = (gh.items[k].comments[-1] for k in keys)
    assert all("**Gemini result**" in c for c in ran)
    assert "Refused by the runner" in refused and "a person has to decide" in refused


def test_result_comment_says_where_the_job_started(runner, gh, store, repo):
    run(repo["work"], "push", "-q", "origin", "main")
    key = gh.add("Bug hunt", GOOD.format(fake="ok"))
    cycle(runner)
    sha = store.latest_for(runner.ref(key))["base_sha"]
    assert f"Started from origin/main at {sha[:12]}." in gh.items[key].comments[-1]
