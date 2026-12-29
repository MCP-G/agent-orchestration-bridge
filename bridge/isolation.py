"""The locked-down environment every worker runs in, whichever model is behind it.

- The environment is an allowlist: only PATH, locale and TMPDIR come from the bridge's own, then a
  separate HOME. No cloud, GitHub or other tokens from the owner's shell reach the worker; the
  worker's own API key is added by the worker module, and nothing else.
- Git ignores the system config (where macOS sets the Keychain credential helper), has no
  credential helper or hooks, and every remote's push URL points nowhere. A worker cannot push,
  even if told to.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TMPDIR")
NO_PUSH_URL = "no-push://agent-orchestration-bridge-blocks-pushes"


def locked_env(home: Path, base: Mapping[str, str] | None = None,
               remotes: tuple[str, ...] = ()) -> dict:
    base = os.environ if base is None else base
    env = {k: base[k] for k in ENV_PASSTHROUGH if k in base}
    env.update({
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/usr/bin/false",
        "SSH_ASKPASS": "/usr/bin/false",
        "GIT_SSH_COMMAND": "/usr/bin/false",
    })
    git_config = [
        ("credential.helper", ""),
        ("core.hooksPath", os.devnull),
        # A push to any URL typed on the command line is rewritten to a scheme git can't use.
        (f"url.{NO_PUSH_URL}/.pushInsteadOf", ""),
    ]
    # Every remote the repo already has gets a push URL that goes nowhere.
    git_config += [(f"remote.{name}.pushurl", NO_PUSH_URL) for name in remotes]
    env["GIT_CONFIG_COUNT"] = str(len(git_config))
    for i, (key, value) in enumerate(git_config):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env
