"""Git worktrees and the evidence taken from them. Status comes from git, not from the worker.

The bridge never pushes or merges. It creates a worktree, reads what changed, and (in write mode)
makes one local commit on an agent/<worker>/<task> branch (agent/claude/ or agent/gemini/).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import icloud

AGENTS = {
    # agent: (commit author name, author email, trailer)
    "claude": ("Claude worker (agent-orchestration-bridge)", "noreply@anthropic.com",
               "Co-Authored-By: Claude <noreply@anthropic.com>"),
    "gemini": ("Gemini worker (agent-orchestration-bridge)", "noreply@google.com",
               "Co-Authored-By: Gemini CLI <noreply@google.com>"),
}

# Every git call the bridge makes runs no hooks and no fsmonitor. A repo may set core.hooksPath
# to a folder inside the repo (.githooks is common), and a worker can edit that folder in
# its worktree: without this, the bridge's own `git commit` would run the worker's code outside
# the sandbox, with the bridge's environment.
NO_HOOKS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


def git(cwd: Path, *args: str, check: bool = True, env: dict | None = None) -> str:
    result = subprocess.run(
        ["git", *NO_HOOKS, "-C", str(cwd), *args],
        capture_output=True, text=True, check=False, env=env, timeout=120,
    )
    if result.returncode != 0:
        error = result.stderr.strip()
        if icloud.offloaded(error):
            # Never an answer, even for a caller that takes "no" for one (check=False):
            # otherwise "is there an origin/main?" comes back empty, and the job goes on to
            # start from the folder's own HEAD, which may be someone's unfinished branch.
            raise icloud.NotOnDisk(f"git {' '.join(args)} failed: {error}")
        if check:
            raise RuntimeError(f"git {' '.join(args)} failed: {error}")
    return result.stdout


def default_base(repo_path: Path) -> tuple[str, str]:
    """Where a new job starts: the default branch as GitHub has it, never whatever the folder
    happens to have checked out. People work in these folders, so a folder is often on a feature
    branch or weeks behind; a job started from there would review stale code, or (in write mode)
    build its commit on someone's unfinished branch.

    Returns (what to start from, where that came from in plain words). The fetch only updates
    the folder's record of origin; it changes no branch, no file and no tag. If origin can't be
    refreshed, the last fetched state is used and the result says so. A folder whose origin has
    no default branch (or that has no origin at all) falls back to its own current commit.
    """
    if "origin" not in git(repo_path, "remote", check=False).split():
        return "HEAD", "the folder's current commit (it has no origin remote)"
    named = git(repo_path, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD",
                check=False).strip()
    for ref in ([named] if named else ["origin/main", "origin/master"]):
        try:
            # No prompt: the runner is a background service, so a credential prompt would hang.
            git(repo_path, "fetch", "-q", "--no-tags", "origin", ref.split("/", 1)[1],
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
            fresh = True
        except (RuntimeError, subprocess.TimeoutExpired):
            fresh = False
        if git(repo_path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}",
               check=False).strip():
            return ref, ref if fresh else f"{ref} as last fetched (the refresh from origin failed)"
    return "HEAD", "the folder's current commit (origin has no main or master branch)"


def create_worktree(repo_path: Path, root: Path, task_id: str,
                    base: str | None = None, agent: str = "claude") -> tuple[Path, str, str, str]:
    """Add a worktree at the default branch as origin has it (default_base), or at `base` (a
    commit) for a review round that builds on an earlier task's work. Returns (path, branch,
    base_sha, where the base came from)."""
    base_from = "the earlier round's commit"
    if base is None:
        base, base_from = default_base(repo_path)
    base_sha = git(repo_path, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    if agent not in AGENTS:
        raise ValueError(f"unknown agent {agent!r}")
    branch = f"agent/{agent}/{task_id}"
    path = root / repo_path.name / task_id
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        git(repo_path, "worktree", "add", "-b", branch, str(path), base_sha)
    except RuntimeError:
        # A start that fails half-way leaves the new branch behind, and sometimes part of the
        # folder.
        remove_worktree(repo_path, path, branch, keep_branch=False)
        raise
    return path, branch, base_sha, base_from


def remove_worktree(repo_path: Path, path: Path, branch: str, keep_branch: bool) -> None:
    """Clean up after a task. Best effort: a step that can't be done is skipped, never raised,
    because this runs after the task's result is already decided."""
    steps = [("worktree", "remove", "--force", str(path)), ("worktree", "prune")]
    if not keep_branch:
        steps.append(("branch", "-D", branch))
    for step in steps:
        try:
            git(repo_path, *step, check=False)
        except (icloud.NotOnDisk, subprocess.TimeoutExpired):
            pass


def delete_agent_branch(repo_path: Path, branch: str) -> bool:
    """Delete one agent/<worker>/<task> branch. Returns False if it was already gone. Any other
    branch name is refused, so this can never remove a person's own work."""
    if not any(branch.startswith(f"agent/{a}/") for a in AGENTS) or ".." in branch:
        raise ValueError(f"{branch} is not an agent/claude/ or agent/gemini/ branch")
    ref = f"refs/heads/{branch}"
    if git(repo_path, "rev-parse", "--verify", "--quiet", ref, check=False).strip() == "":
        return False
    git(repo_path, "branch", "-D", branch)
    return True


def evidence(path: Path, base_sha: str) -> dict:
    """What actually changed in the worktree since the base commit.

    ignored_files lists files git ignores (a fresh worktree has none). They are never committed,
    but a read task that creates one has still broken the rule, so the caller flags it."""
    status = git(path, "status", "--porcelain=v1", "--untracked-files=all")
    ignored = [line[3:] for line in git(path, "status", "--porcelain=v1", "--ignored=matching",
                                        "--untracked-files=all").splitlines()
               if line.startswith("!! ")]
    commits = git(path, "rev-list", f"{base_sha}..HEAD").split()
    git(path, "add", "-A", "--intent-to-add", check=False)
    diff_stat = git(path, "diff", "--stat", base_sha)
    changed = sorted(
        set(git(path, "diff", "--name-only", base_sha).split())
        | {line[3:] for line in status.splitlines() if line}
    )
    return {
        "changed_files": changed,
        "diff_stat": diff_stat.strip(),
        "ignored_files": sorted(ignored)[:200],
        "commits_by_worker": len(commits),
        "dirty": bool(status.strip()) or bool(commits),
    }


def commit_all(path: Path, task_id: str, title: str, agent: str = "claude") -> str | None:
    """Make one local commit of the worker's changes. Returns the new sha, or None if nothing."""
    git(path, "add", "-A")
    if not git(path, "status", "--porcelain").strip():
        return None
    name, email, trailer = AGENTS[agent]
    message = (f"agent({agent}): {title}\n\nTask {task_id} via agent-orchestration-bridge.\n\n"
               f"{trailer}")
    git(path, "-c", f"user.name={name}", "-c", f"user.email={email}",
        "commit", "-q", "-m", message)
    return git(path, "rev-parse", "HEAD").strip()


def diff(path: Path, base_sha: str, max_chars: int) -> str:
    text = git(path, "diff", base_sha)
    return text if len(text) <= max_chars else text[:max_chars] + "\n[DIFF TRUNCATED]"
