"""Install, remove or check the runner as a macOS background service (launchd, starts at login).

    uv run python scripts/runner_service.py install [--self-update] | uninstall | status

install:
  - clones this checkout into ~/.agent-orchestration-bridge/app, at its current commit. The runner
    runs from that clone, never from here, so switching branch in this checkout can't change what
    runs. Uncommitted changes are not included. Run install again to move it to a newer commit;
  - uses this checkout's config/bridge.toml (or $BRIDGE_CONFIG) where it is, so editing it takes
    effect: the runner notices and restarts;
  - writes ~/Library/LaunchAgents/agent-orchestration-bridge.runner.plist and loads it.

--self-update: the clone follows the main branch of this checkout's origin by itself. Whoever can
push to that branch then decides what runs on this Mac, so only use it with a repo you control and
a protected main branch. Off by default.

The log is ~/.agent-orchestration-bridge/runner.log.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CHECKOUT))

from bridge.config import DEFAULT_STATE_DIR as STATE  # noqa: E402
from bridge.config import ConfigError, load_config  # noqa: E402
from bridge.gitops import NO_HOOKS  # noqa: E402

LABEL = "agent-orchestration-bridge.runner"
APP = STATE / "app"
PLIST = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()


def sh(*args: str) -> str:
    return subprocess.run(list(args), capture_output=True, text=True, check=True).stdout


def service_plist(uv: str, path: str, config: Path, self_update: bool = False) -> dict:
    """What launchd is told about the runner."""
    env = {"PATH": path, "BRIDGE_CONFIG": str(config)}
    if self_update:
        env["BRIDGE_SELF_UPDATE"] = "1"
    return {
        "Label": LABEL,
        "ProgramArguments": [uv, "run", "--no-dev", "--directory", str(APP),
                             "python", "-m", "bridge.runner"],
        "WorkingDirectory": str(APP),
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 60,
        # Let the service download files iCloud has offloaded (see bridge/icloud.py).
        "MaterializeDatalessFiles": True,
        "StandardOutPath": str(STATE / "runner.log"),
        "StandardErrorPath": str(STATE / "runner.log"),
    }


def update_clone(self_update: bool) -> str:
    """Make or move the runner's clone. Returns the commit it is at."""
    git = ["git", *NO_HOOKS]
    source, ref = str(CHECKOUT), "HEAD"
    if self_update:
        source, ref = sh(*git, "-C", str(CHECKOUT), "remote", "get-url", "origin").strip(), "main"
    if not (APP / ".git").exists():
        sh(*git, "clone", "-q", "--no-checkout", source, str(APP))
    sh(*git, "-C", str(APP), "remote", "set-url", "origin", source)
    sh(*git, "-C", str(APP), "fetch", "-q", "origin", ref)
    sh(*git, "-C", str(APP), "checkout", "-q", "-f", "--detach", "FETCH_HEAD")
    return sh(*git, "-C", str(APP), "rev-parse", "--short", "HEAD").strip()


def install(self_update: bool = False) -> None:
    try:
        cfg = load_config()
    except ConfigError as exc:
        sys.exit(str(exc))
    command = (cfg.claude_command if cfg.worker_kind == "claude" else cfg.gemini_command)[0]
    uv, worker = shutil.which("uv"), shutil.which(command)
    if not uv or not worker:
        sys.exit(f"need uv and {command} on PATH (uv: {uv}, {command}: {worker})")
    STATE.mkdir(parents=True, exist_ok=True)
    head = update_clone(self_update)
    # launchd starts with almost no PATH. Some workers are Node scripts, so node goes on it too.
    tools = [str(Path(p).parent) for p in (worker, uv, shutil.which("node")) if p]
    path = os.pathsep.join(dict.fromkeys([*tools, "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True, check=False)
    PLIST.write_bytes(plistlib.dumps(service_plist(uv, path, cfg.path.resolve(), self_update)))
    sh("launchctl", "bootstrap", domain, str(PLIST))
    print(f"installed: the runner runs from {APP} at {head}")
    print(f"log: {STATE / 'runner.log'}")


def uninstall() -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True,
                   check=False)
    PLIST.unlink(missing_ok=True)
    print("removed the service (the clone, the database and the log are kept)")


def status() -> None:
    out = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"],
                         capture_output=True, text=True, check=False)
    if out.returncode != 0:
        print("not installed")
        return
    wanted = ("state =", "pid =", "last exit code")
    print("\n".join(line.strip() for line in out.stdout.splitlines()
                    if line.strip().startswith(wanted)))
    log = STATE / "runner.log"
    if log.exists():
        print("--- last log lines")
        print("\n".join(log.read_text(errors="replace").splitlines()[-10:]))


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["install"]:
            install()
        case ["install", "--self-update"]:
            install(self_update=True)
        case ["uninstall"]:
            uninstall()
        case ["status"]:
            status()
        case _:
            sys.exit(__doc__)
