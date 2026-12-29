"""Which worker the runner starts, from `[worker] kind` in the config.

Both modules have the same surface: LABEL, AGENT, KEY_ENV, read_api_key, worker_env, run_worker,
leftover_transcripts and remove_transcripts.
"""

from __future__ import annotations

from types import ModuleType

from . import claude_worker, gemini
from .config import Config


def for_config(cfg: Config) -> ModuleType:
    return claude_worker if cfg.worker_kind == "claude" else gemini
