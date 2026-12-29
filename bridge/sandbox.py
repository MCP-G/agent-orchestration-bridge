"""The macOS sandbox (sandbox-exec) profiles that the worker and a repo's tests run under.

Both can write only to their worktree and a folder of their own, and neither can read the places
where credentials usually live (SECRETS). The rest of the disk is readable: a worker needs its
toolchain, and an allowlist of every compiler, SDK and package cache would be wrong within a week.

A repo's test_command is worker-written code in write mode, so it gets no network beyond
localhost and no API key. Where there is no sandbox-exec, neither is run at all.
"""

from __future__ import annotations

from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Under the owner's real home folder. The environment allowlist keeps keys out of the worker's
# environment; this keeps it from simply opening the files. ~/Library/Keychains matters most:
# `security` hands over items it created without asking, which is how the bridge reads its keys.
SECRETS = (".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".netrc", ".npmrc", ".pypirc",
           ".git-credentials", ".config/gh", ".config/gcloud", ".config/git/credentials",
           ".claude.json", ".claude/.credentials.json", ".gemini", "Library/Keychains")

WRITABLE_DEVICES = """
    (literal "/dev/null")
    (literal "/dev/zero")
    (literal "/dev/ptmx")
    (regex #"^/dev/tty")
    (regex #"^/dev/fd/"))
"""

# The worker needs the network to reach its model's API, so it could also send what it can read
# somewhere else. That is why SECRETS exists, and why the README says what it doesn't cover.
WORKER_PROFILE = """(version 1)
(allow default)
(deny file-write*)
(allow file-write*
    (subpath (param "WORKTREE"))
    (subpath (param "HOME"))""" + WRITABLE_DEVICES

TEST_PROFILE = """(version 1)
(allow default)
(deny network*)
(allow network-bind network-inbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))
(deny file-write*)
(allow file-write*
    (subpath (param "WORKTREE"))
    (subpath (param "HOME"))""" + WRITABLE_DEVICES

# A sandbox holds a process and its children, not a program that acts on its behalf. `open` has
# macOS start an app outside the sandbox, Apple events drive apps that are already running, and
# Docker, tmux and the SSH agent take orders on local sockets. So: none of those, except sockets
# in the process's own folders and, for the worker only, the system's name lookup (DNS).
NO_HELPERS = """(deny lsopen)
(deny appleevent-send)
(deny job-creation)
(deny network-outbound (remote unix-socket))
(allow network-outbound
    (subpath (param "WORKTREE"))
    (subpath (param "HOME")))
"""
DNS = '(allow network-outbound (literal "/private/var/run/mDNSResponder"))\n'


def available() -> bool:
    """sandbox-exec ships with macOS and nothing else."""
    return Path(SANDBOX_EXEC).is_file()


def _wrap(profile: str, command: list[str], worktree: Path, home: Path,
          extra: str = "") -> list[str]:
    """Paths are resolved, because the sandbox compares real paths (/var is /private/var)."""
    args = ["-D", f"WORKTREE={worktree.resolve()}", "-D", f"HOME={home.resolve()}"]
    rules = []
    for i, name in enumerate(SECRETS):
        args += ["-D", f"SECRET{i}={(Path.home() / name).resolve()}"]
        rules.append(f'    (subpath (param "SECRET{i}"))')
    # Last, because in a sandbox profile the last rule that matches wins.
    profile += NO_HELPERS + extra + "(deny file-read* file-write*\n" + "\n".join(rules) + ")\n"
    return [SANDBOX_EXEC, "-p", profile, *args, *command]


def worker_sandboxed(command: list[str], worktree: Path, home: Path) -> list[str]:
    """The argv that runs the worker. Its TMPDIR is inside its HOME."""
    return _wrap(WORKER_PROFILE, command, worktree, home, extra=DNS)


def tests_sandboxed(command: tuple[str, ...], worktree: Path, scratch: Path) -> list[str]:
    """The argv that runs a repo's tests. `scratch` is their HOME and TMPDIR."""
    return _wrap(TEST_PROFILE, list(command), worktree, scratch)
