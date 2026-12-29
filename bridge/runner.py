"""The runner: one background process that takes worker jobs from the issues of a GitHub repo.

Every poll it:
  1. stops taking work if its code or config changed on disk (it finishes running tasks, then
     exits, and launchd starts it again on the new code);
  2. records the owner's marks: an accepted or rejected label counts only if the issue's events
     show the owner's own account applied it;
  3. checks the kill switches: config `enabled`, the STOP file, and an open issue by the owner
     carrying the stop label (the one that works from a phone);
  4. takes issues with the queue label, oldest first, up to the concurrency limit: checks who
     wrote, edited, renamed and queued the issue, reads its header, moves it to working, and
     hands it to the orchestrator, which applies the rest of the guards;
  5. posts each finished task's result on its issue and moves it to review.

It never pushes, merges or deploys, and the worker never sees the GitHub token.

Run: uv run python -m bridge.runner   (or as a service: see scripts/runner_service.py)
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

from . import gitops, icloud
from .clean import clean
from .config import DEFAULT_STATE_DIR, REPO_ROOT, Config, ConfigError, load_config
from .github import (
    COMMENT_LIMIT,
    GitHubClient,
    GitHubError,
    HistoryUnknown,
    plain,
    read_token,
)
from .guards import Refused, code_fingerprint, kill_switch_on
from .job import parse
from .orchestrator import UNTRUSTED_NOTE, Orchestrator
from .store import ACTIVE_STATES

UPDATE_SECONDS = 300
RUNNER_CLONE = (DEFAULT_STATE_DIR / "app").resolve()
MAX_ERRORS_IN_A_ROW = 5
MARK_WINDOW = timedelta(days=30)
# An issue whose task could not be started goes back to the queue and is tried again after 2, 4,
# 8 and 16 minutes. If the fifth try can't start either, it is posted as a result like any other.
NOT_STARTED_RETRIES = 4
RETRY_SECONDS = 120


def log(message: str) -> None:
    print(f"{datetime.now().isoformat(timespec='seconds')} {message}", flush=True)


def _has(labels: list[str], label: str) -> bool:
    return label.lower() in {name.lower() for name in labels}


class Runner:
    def __init__(self, cfg: Config, github: GitHubClient, login: str,
                 orch: Orchestrator | None = None):
        self.cfg, self.s, self.github = cfg, cfg.github, github
        self.login = login.lower()                       # the runner's own GitHub account
        self.orch = orch or Orchestrator(cfg)
        self.store = self.orch.store
        self.fingerprint = self.orch.fingerprint
        self.watchers: dict[int, asyncio.Task] = {}      # issue -> task that posts the result
        self.unposted: dict[int, str] = {}               # issue -> task id, to retry posting
        self.noted: set[tuple] = set()                   # things logged once per process
        self.not_before: dict[int, float] = {}           # issue -> when to try it again
        self.stop_reason: str | None = None

    def ref(self, number: int) -> str:
        """How the database names an issue."""
        return f"github:{self.s.queue_repo}#{number}"

    async def _gh(self, fn, *args, **kwargs):
        """GitHub calls block, so they run off the event loop."""
        return await asyncio.to_thread(fn, *args, **kwargs)

    # --- one poll ----------------------------------------------------------------------------

    async def poll_once(self) -> bool:
        """Returns False once the runner should stop taking work and exit (code changed)."""
        if code_fingerprint(self.cfg.path) != self.fingerprint:
            return False
        await self._retry_unposted()
        await self.sync_marks()
        reason = await self.stopped()
        if reason != self.stop_reason:
            log(f"new tasks stopped: {reason}" if reason else "new tasks allowed again")
            self.stop_reason = reason
        if reason:
            return True
        free = self.cfg.max_concurrent_tasks - self.store.count_active()
        if free <= 0:
            return True
        busy = {n for n, due in self.not_before.items() if due > time.monotonic()}
        busy |= self.watchers.keys() | self.unposted.keys()
        queue = await self._gh(self.github.issues, self.s.label_queue)
        for issue in [i for i in queue if i["number"] not in busy][:free]:
            self.not_before.pop(issue["number"], None)
            await self.take(issue["number"])
        return True

    async def stopped(self) -> str | None:
        if kill_switch_on(self.cfg):
            return "kill switch (config enabled = false, or the STOP file exists)"
        stops = await self._gh(self.github.issues, self.s.label_stop, creator=self.s.owner_login)
        if stops:
            return f"issue #{stops[0]['number']} is labelled {self.s.label_stop}"
        return None

    # --- taking an issue -----------------------------------------------------------------------

    async def vouched(self, number: int, issue: dict) -> str | None:
        """Why this issue may not run, or None. Anyone with write access to the queue repo can
        edit an issue somebody else wrote, so it isn't enough that an allowed person opened it:
        everyone who shaped what the worker will read must be allowed."""
        allowed = self.s.allowed_logins
        if issue["author"] not in allowed:
            return "it was opened by an account that may not give the worker jobs"
        if any(editor not in allowed for editor in issue["editors"]):
            return "its text was edited by an account that may not give the worker jobs"
        events = await self._gh(self.github.events, number)
        if any(e["event"] == "renamed" and e["actor"] not in allowed for e in events):
            return "its title was changed by an account that may not give the worker jobs"
        # The runner's own queue labels are skipped: it only puts an issue back after it passed
        # these checks, and whoever queued it before that still has to be allowed.
        queued_by = [e["actor"] for e in events
                     if e["event"] == "labeled" and _has([e["label"]], self.s.label_queue)
                     and e["actor"] != self.login]
        if not queued_by or queued_by[-1] not in allowed:
            return (f"the {self.s.label_queue} label was not applied by an account that may give "
                    "the worker jobs")
        return None

    async def take(self, number: int) -> None:
        try:
            issue = await self._gh(self.github.issue, number)
            if not _has(issue["labels"], self.s.label_queue):
                return                          # taken out of the queue since it was listed
            problem = await self.vouched(number, issue)
        except HistoryUnknown as exc:
            problem = f"its history can't be checked: {exc}. Open a new issue instead"
        if problem:
            await self.refuse(number, problem)
            return
        try:
            job = parse(issue["body"])
        except Refused as exc:
            await self.refuse(number, str(exc))
            return
        parent_task = None
        if job.follow_up_of:
            parent = self.store.latest_for(self.ref(job.follow_up_of))
            if parent is None:
                await self.refuse(number, f"no worker task has run for #{job.follow_up_of}")
                return
            parent_task = parent["id"]

        await self._gh(self.github.move, number, self.s.label_working)    # claim it first
        started = await self.orch.delegate(
            repo=job.repo, title=f"{issue['title']} (queue issue {number})",
            instructions=job.instructions, mode=job.mode, model=job.model,
            follow_up_of=parent_task, requested_by=self.ref(number))
        if started["state"] == "refused":
            await self.refuse(number, started["reason"])
            return
        task_id = started["task_id"]
        # Watch it before anything else can fail, so its result is always posted.
        self.watchers[number] = asyncio.create_task(self._finish(number, task_id))
        log(f"#{number}: started task {task_id} ({job.mode} on {job.repo})")
        try:    # informational only: a failure here must not abort the poll
            await self._gh(self.github.comment, number,
                           f"{self.orch.worker.LABEL} started task {task_id}: {job.mode} mode on "
                           f"{job.repo}, model {started['model']}.")
        except GitHubError as exc:
            log(f"#{number}: could not post the start comment: {exc}")

    async def refuse(self, number: int, reason: str) -> None:
        log(f"#{number}: refused: {reason}")
        # The reason can quote the issue's text, so it goes in a plain-text block.
        await self._gh(self.github.comment, number,
                       "Refused by the runner:\n" + plain(clean(reason, 1000)) +
                       f"\nPut the {self.s.label_queue} label back once that is fixed.")
        await self._gh(self.github.move, number, self.s.label_review)

    async def _finish(self, number: int, task_id: str) -> None:
        try:
            await self.orch.wait(task_id)
            await self.post_result(number, task_id)
        except (GitHubError, sqlite3.OperationalError) as exc:
            log(f"#{number}: could not post task {task_id}'s result, will retry: {exc}")
            self.unposted[number] = task_id
        finally:
            self.watchers.pop(number, None)

    async def post_result(self, number: int, task_id: str) -> None:
        """Comment then move. The comment is recorded as posted first, so a retry after a failed
        move doesn't post it twice."""
        task = self.store.get(task_id)
        if task["state"] == "not_started" and await self.try_again_later(number, task):
            return
        if not self._has_event(task_id, "result_commented"):
            await self._gh(self.github.comment, number,
                           result_comment(task, self.orch.worker.LABEL, self.cfg.currency_symbol))
            self.store.log(task_id, "runner", "result_commented", {"issue": number})
        await self._gh(self.github.move, number, self.s.label_review)
        self.store.log(task_id, "runner", "posted_to_github", {"issue": number})
        log(f"#{number}: task {task_id} finished ({task['state']}), posted")

    def _has_event(self, task_id: str, action: str) -> bool:
        return any(e["action"] == action for e in self.store.events(task_id))

    async def try_again_later(self, number: int, task: dict) -> bool:
        """A task the bridge could not start is not a result: nothing ran, nothing was spent and
        the issue is not at fault. It goes back to the queue, waits, and is taken again.
        Returns False when it has had its tries, or can't be moved back; it is then posted and
        moved to review like any finished task, so it never sits unseen."""
        tries = self.store.not_started_in_a_row(self.ref(number))
        if tries > NOT_STARTED_RETRIES:
            return False
        if self._has_event(task["id"], "sent_back_to_queue"):
            return True
        wait = RETRY_SECONDS * 2 ** (tries - 1)
        try:
            # One comment, not one a try.
            if tries == 1 and not self._has_event(task["id"], "retry_commented"):
                await self._gh(
                    self.github.comment, number,
                    f"Not started: task {task['id']} could not begin.\n" +
                    plain(clean(task["error"] or "", 1500)) +
                    f"\nNothing to fix in the issue. It is back in {self.s.label_queue} and the "
                    f"runner tries again by itself, up to {NOT_STARTED_RETRIES} more times over "
                    "about half an hour. This is not a review round.")
                self.store.log(task["id"], "runner", "retry_commented", {"issue": number})
            await self._gh(self.github.move, number, self.s.label_queue)
        except GitHubError as exc:
            log(f"#{number}: could not put task {task['id']} back in the queue ({exc}); posting "
                "it as a result instead")
            return False
        self.store.log(task["id"], "runner", "sent_back_to_queue",
                       {"issue": number, "try": tries, "wait_seconds": wait})
        self.not_before[number] = time.monotonic() + wait
        log(f"#{number}: task {task['id']} could not start (try {tries}); back in the queue, next "
            f"try in {wait}s")
        return True

    async def _retry_unposted(self) -> None:
        for number, task_id in list(self.unposted.items()):
            try:
                await self.post_result(number, task_id)
                del self.unposted[number]
            except (GitHubError, sqlite3.OperationalError) as exc:
                log(f"#{number}: retry failed: {exc}")

    async def recover(self) -> None:
        """At start-up: issues left in the working state by an earlier runner get their result if
        the task finished, or a note that it was lost."""
        for issue in await self._gh(self.github.issues, self.s.label_working):
            number = issue["number"]
            if _has(issue["labels"], self.s.label_queue):
                continue        # the runner stopped half-way through claiming it: still queued
            task = self.store.latest_for(self.ref(number))
            if task and task["state"] in ACTIVE_STATES:
                continue        # still running in another process
            if task:
                await self.post_result(number, task["id"])
            else:
                await self.refuse(number, "the runner restarted before this issue's task started")

    # --- marks -----------------------------------------------------------------------------

    async def sync_marks(self) -> None:
        marks = {self.s.label_accepted.lower(): "good", self.s.label_rejected.lower(): "bad"}
        since = (datetime.now(UTC) - MARK_WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")
        marked: dict[int, list[str]] = {}
        for label in marks:         # closed issues too: accepting one and closing it is natural
            for issue in await self._gh(self.github.issues, label, state="all", since=since,
                                        newest=True):
                marked[issue["number"]] = [n.lower() for n in issue["labels"]
                                           if n.lower() in marks]
        for number, labels in marked.items():
            task = self.store.latest_for(self.ref(number))
            # Only a result that has been posted can be marked. Posting it takes any older mark
            # off the issue, so a label left over from an earlier task can't count for this one.
            if (not task or task["state"] not in ("review", "collected")
                    or not self._has_event(task["id"], "posted_to_github")):
                continue
            if [task["review_mark"]] == [marks[label] for label in labels]:
                continue
            try:
                events = await self._gh(self.github.events, number)
            except HistoryUnknown as exc:
                self._ignore_mark(number, task, labels, None, str(exc))
                continue
            last = next((e for e in reversed(events) if e["event"] == "labeled"
                         and e["label"].lower() in marks), None)
            if last is None or last["label"].lower() not in labels:
                self._ignore_mark(number, task, labels, None, "no event shows who applied it")
            elif last["actor"] != self.s.owner_login:
                self._ignore_mark(number, task, labels, last["actor"],
                                  "only labels the owner applied count")
            elif task["review_mark"] != (want := marks[last["label"].lower()]):
                self.store.mark(task["id"], want, f"issue #{number}", "owner")
                log(f"#{number}: the owner marked task {task['id']} {want}; read results marked "
                    f"good so far: {self.store.good_read_results()}")

    def _ignore_mark(self, number: int, task: dict, labels: list[str], actor: str | None,
                     reason: str) -> None:
        seen = (number, task["id"], *labels, actor)
        if seen in self.noted:
            return
        self.noted.add(seen)
        self.store.log(task["id"], "runner", "mark_ignored",
                       {"issue": number, "labels": labels, "applied_by": actor, "reason": reason})
        log(f"#{number}: {' and '.join(labels)} not counted as a mark: {reason}")

    # --- the loop --------------------------------------------------------------------------

    async def serve(self, self_update: bool = False) -> None:
        next_update = 0.0
        errors = 0
        recovered = False
        while True:
            if self_update and time.monotonic() >= next_update:
                next_update = time.monotonic() + UPDATE_SECONDS
                await asyncio.to_thread(update_from_main)
            try:
                if not recovered:   # inside the retry loop: GitHub may be down at start-up
                    await self.recover()
                    recovered = True
                keep_going = await self.poll_once()
                errors = 0
            except (GitHubError, sqlite3.OperationalError) as exc:
                # One bad poll must not crash the runner: that would cut off a running worker.
                errors += 1
                log(f"GitHub or database error {errors} in a row, will try again: {exc}")
                keep_going = True
            if errors >= MAX_ERRORS_IN_A_ROW:
                # A long-lived process can stay unable to resolve names after a network change
                # while a fresh one is fine. Exiting lets launchd start a fresh one.
                log(f"{errors} errors in a row: finishing running tasks, then exiting to restart")
                break
            if not keep_going:
                log("code or config changed on disk: finishing running tasks, then exiting to "
                    "restart")
                break
            await asyncio.sleep(self.s.poll_seconds)
        await asyncio.gather(*self.watchers.values(), return_exceptions=True)


def result_comment(task: dict, label: str, currency: str) -> str:
    result = json.loads(task["result_json"] or "{}")
    ev = result.get("evidence", {})
    lines = [f"**{label} result**: task {task['id']}, {task['state']}, status "
             f"{result.get('status', '-')}",
             f"Model {task['model']}, {task['mode']} mode on {task['repo']}. "
             f"Cost {currency}{task['cost'] or '0'}."]
    usage = result.get("usage")
    if usage:
        # Cached input is the part the provider served from its cache in this run.
        lines.append(f"Tokens: {usage['tokens_in']:,} in ({usage['tokens_cached']:,} of them "
                     f"cached), {usage['tokens_out']:,} out.")
    base = result.get("base")
    if base:
        lines.append(f"Started from {base['from']} at {base['sha'][:12]}.")
    if task["error"]:
        lines.append("Error:\n" + plain(clean(task["error"], 2000)))
    if result.get("partial_report"):
        lines.append("(!) Partial report: the worker was stopped before it finished. What follows "
                     "is what it had written by then.")
    for flag in result.get("flags", []):
        lines.append(f"(!) {flag}")
    changed = ev.get("changed_files") or []
    # The worker chooses file names, so they are model output too.
    lines.append("Changed files: " + (plain(clean(", ".join(changed[:30]), 4000))
                                      if changed else "none"))
    for write in result.get("proposed_writes", []):
        lines.append(f"Local branch {write['branch']} at {write['commit'][:12]} "
                     f"(base {write['base'][:12]}). Nothing has been pushed; review it first.")
    tests = ev.get("tests")
    if tests:
        lines.append(f"Tests ({'sandboxed' if tests.get('sandboxed') else 'not run'}): exit "
                     f"{tests.get('exit_code')}")
    lines.append(UNTRUSTED_NOTE)
    head = "\n".join(lines) + "\n"
    report = result.get("report") or "(no report)"
    room = COMMENT_LIMIT - len(head) - 200
    if len(report) > room:
        report = report[:room] + "\n[REPORT CUT: the full text is in the bridge's database]"
    return head + plain(report)


def update_from_main() -> None:
    """In the runner's own clone, move to origin/main if it has moved forward. Off unless the
    service was installed with --self-update. Only commits that reached main run, never a branch
    someone has checked out.

    The checkout is forced and untracked files are removed, so a stray edit or extra file in the
    clone can't survive into what runs. Ignored files such as .venv stay. That only ever happens
    in the runner's own clone, never in a working checkout."""
    if REPO_ROOT != RUNNER_CLONE:
        log(f"self-update skipped: {REPO_ROOT} is not the runner's clone ({RUNNER_CLONE})")
        return
    try:
        gitops.git(REPO_ROOT, "fetch", "-q", "origin", "main")
        head = gitops.git(REPO_ROOT, "rev-parse", "HEAD").strip()
        new = gitops.git(REPO_ROOT, "rev-parse", "FETCH_HEAD").strip()
        if new == head:
            return
        ahead = subprocess.run(["git", *gitops.NO_HOOKS, "-C", str(REPO_ROOT), "merge-base",
                                "--is-ancestor", head, new], capture_output=True,
                               check=False, timeout=60).returncode == 0
        if not ahead:
            log(f"origin/main ({new[:12]}) doesn't build on {head[:12]}; not updating")
            return
        gitops.git(REPO_ROOT, "checkout", "-q", "-f", "--detach", new)
        gitops.git(REPO_ROOT, "clean", "-q", "-f", "-d")
        log(f"updated to origin/main {new[:12]}")
    except (RuntimeError, OSError) as exc:
        log(f"self-update failed, will try again: {exc}")


def check_identity(login: str, cfg: Config) -> None:
    """The runner needs a GitHub account of its own. Signed in as the owner, its labels would
    count as the owner's marks; as an allowed login, it could give itself work."""
    if login.lower() == cfg.github.owner_login:
        raise SystemExit(f"the runner is signed in as the owner ({login}); give it a GitHub "
                         "account of its own, or its labels would count as the owner's marks")
    if login.lower() in cfg.github.allowed_logins:
        raise SystemExit(f"the runner's own account ({login}) is in github.allowed_logins; take "
                         "it out, or the runner could give itself work")


def check_queue_repo(repo: dict, cfg: Config) -> None:
    """Results are posted in the queue repo, so it must be at least as private as the repos the
    worker reads."""
    if repo["name"].lower() != cfg.github.queue_repo.lower():
        raise SystemExit(f"github.queue_repo is now called {repo['name']}; update the config")
    private = [r.name for r in cfg.repos if r.visibility == "private"]
    if private and not repo["private"]:
        raise SystemExit(f"the queue repo {repo['name']} is public, so reports on private repos "
                         f"({', '.join(private)}) would be published; make it private")
    if not repo["private"]:
        log(f"warning: the queue repo {repo['name']} is public, so every report is too")


def main() -> None:
    try:
        cfg = load_config()
    except ConfigError as exc:
        sys.exit(str(exc))
    # Before any git call: the repos may be in iCloud-synced folders (see icloud.py).
    log(icloud.allow_downloads())
    try:
        client = GitHubClient(cfg.github, read_token(cfg.github))
        login = client.myself()
        check_identity(login, cfg)
        check_queue_repo(client.queue_repo(), cfg)
    except GitHubError as exc:
        sys.exit(str(exc))
    log(f"runner started as {login}, pid {os.getpid()}, code "
        f"{code_fingerprint(cfg.path)[:12]}")
    asyncio.run(Runner(cfg, client, login).serve(
        self_update=os.environ.get("BRIDGE_SELF_UPDATE") == "1"))


if __name__ == "__main__":
    main()
