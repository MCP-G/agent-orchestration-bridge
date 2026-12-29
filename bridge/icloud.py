"""Files that iCloud keeps on this Mac in name only.

If a repo sits in ~/Documents or ~/Desktop and iCloud syncs them with "Optimise Mac Storage" on,
iCloud can leave a file's name on the disk and keep its contents in the cloud (macOS calls such
a file "dataless"). A foreground app that opens one gets it downloaded. A background process can be
told not to download, and gets an error instead, which git reports as

    fatal: mmap failed: Resource deadlock avoided

It is easy to misread: the same error on a yes-or-no git question looks like a "no".

allow_downloads() switches downloads on for this process. Processes it starts inherit the
setting, so the bridge's git calls get it too. offloaded() recognises the error if it still
happens (no network, or a macOS that ignores the setting).
"""

from __future__ import annotations

import ctypes
import os
import sys

# From <sys/resource.h>, for setiopolicy_np(3).
IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES = 3
IOPOL_SCOPE_PROCESS = 0
POLICY_NAMES = {0: "the system default", 1: "off", 2: "on"}
ON = 2

# What git prints when macOS won't hand it an offloaded file.
SIGNS = ("Resource deadlock avoided",)


class NotOnDisk(RuntimeError):
    """A git command failed because a file it needed was offloaded and not downloaded."""


NOT_ON_DISK = ("the repo's git files were not on this Mac: iCloud had offloaded them and macOS "
               "would not download them for the runner. Nothing ran and nothing was spent.")


def allow_downloads() -> str:
    """Tell macOS to download offloaded files when this process, or one it starts, opens them.
    Returns a line for the log, which also records what the setting was before."""
    if sys.platform != "darwin":
        return "iCloud downloads: not macOS, nothing to set"
    try:
        lib = ctypes.CDLL(None, use_errno=True)
        kind, scope = IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_PROCESS
        before = lib.getiopolicy_np(kind, scope)
        if lib.setiopolicy_np(kind, scope, ON) != 0:
            return ("iCloud downloads: could NOT be switched on "
                    f"({os.strerror(ctypes.get_errno())}); was {POLICY_NAMES.get(before, before)}")
        after = lib.getiopolicy_np(kind, scope)
    except (OSError, AttributeError) as exc:
        return f"iCloud downloads: could NOT be switched on ({exc})"
    return (f"iCloud downloads: {POLICY_NAMES.get(after, after)} for the runner and the git "
            f"commands it starts (was {POLICY_NAMES.get(before, before)})")


def downloads_allowed() -> bool | None:
    """True or False on macOS, None where the question doesn't apply or can't be answered."""
    if sys.platform != "darwin":
        return None
    try:
        return ctypes.CDLL(None).getiopolicy_np(
            IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_PROCESS) == ON
    except (OSError, AttributeError):
        return None


def offloaded(error_text: str) -> bool:
    """Is this git error the one macOS gives for a file whose contents are only in iCloud?"""
    return any(sign in error_text for sign in SIGNS)
