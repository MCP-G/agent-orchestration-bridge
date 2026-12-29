"""SQLite task store and append-only audit log.

WAL mode lets something else read the database (sqlite3, a dashboard) while the runner writes.
"""

from __future__ import annotations

import builtins
import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

# not_started: the bridge could not begin the task for a reason that has nothing to do with the
# issue (the repo's files were not on the disk). The worker never ran and nothing was spent.
STATES = ("queued", "running", "review", "collected", "failed", "cancelled", "refused",
          "not_started")
ACTIVE_STATES = ("queued", "running")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,
    repo          TEXT NOT NULL,
    title         TEXT NOT NULL,
    instructions  TEXT NOT NULL,
    mode          TEXT NOT NULL CHECK (mode IN ('read', 'write')),
    model         TEXT NOT NULL,
    requested_by  TEXT NOT NULL,
    state         TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    started_at    TEXT,
    finished_at   TEXT,
    worktree      TEXT,
    branch        TEXT,
    base_sha      TEXT,
    exit_code     INTEGER,
    tokens_in     INTEGER,
    tokens_out    INTEGER,
    cost      TEXT,
    result_json   TEXT,
    error         TEXT,
    review_mark   TEXT CHECK (review_mark IN ('good', 'bad')),
    review_note   TEXT,
    reviewed_at   TEXT,
    bridge_pid    INTEGER,
    parent_id     TEXT,
    round         INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks (state);
CREATE INDEX IF NOT EXISTS tasks_started ON tasks (started_at);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id  TEXT,
    at       TEXT NOT NULL,
    actor    TEXT NOT NULL,
    action   TEXT NOT NULL,
    detail   TEXT
);
CREATE INDEX IF NOT EXISTS events_task ON events (task_id);

CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """A connection that is closed as soon as the block ends. `with sqlite3.connect()` alone
        commits but doesn't close, so connections wait for the garbage collector. In a process that
        runs for weeks they pile up past launchd's limit of 256 open files, and the next poll
        fails with 'unable to open database file'."""
        db = self._connect()
        try:
            with db:
                yield db
        finally:
            db.close()

    # --- audit log -------------------------------------------------------------------------

    def log(self, task_id: str | None, actor: str, action: str, detail: Any = None) -> None:
        text = detail if isinstance(detail, str) or detail is None else json.dumps(detail)
        with self._db() as db:
            db.execute(
                "INSERT INTO events (task_id, at, actor, action, detail) VALUES (?, ?, ?, ?, ?)",
                (task_id, now(), actor, action, text),
            )

    def events(self, task_id: str) -> list[dict]:
        with self._db() as db:
            rows = db.execute(
                "SELECT at, actor, action, detail FROM events WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- tasks -----------------------------------------------------------------------------

    def create_task(
        self, *, repo: str, title: str, instructions: str, mode: str, model: str,
        requested_by: str, state: str = "queued", error: str | None = None,
        parent_id: str | None = None, round_no: int = 1,
    ) -> str:
        task_id = uuid.uuid4().hex[:12]
        with self._db() as db:
            db.execute(
                "INSERT INTO tasks (id, repo, title, instructions, mode, model, requested_by,"
                " state, created_at, error, parent_id, round)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task_id, repo, title, instructions, mode, model, requested_by, state, now(),
                 error, parent_id, round_no),
            )
        detail: dict[str, Any] = {"repo": repo, "mode": mode, "title": title, "error": error}
        if parent_id:
            detail |= {"follow_up_of": parent_id, "round": round_no}
        self.log(task_id, requested_by, f"task_{state}", detail)
        return task_id

    def update(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        unknown = set(fields) - {
            "state", "started_at", "finished_at", "worktree", "branch", "base_sha", "exit_code",
            "tokens_in", "tokens_out", "cost", "result_json", "error", "bridge_pid",
        }
        if unknown:
            raise ValueError(f"cannot update {sorted(unknown)}")
        if "state" in fields and fields["state"] not in STATES:
            raise ValueError(f"unknown state {fields['state']}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = [str(v) if isinstance(v, Decimal) else v for v in fields.values()]
        with self._db() as db:
            db.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*values, task_id))  # noqa: S608

    def get(self, task_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def list(self, state: str | None = None, limit: int = 50) -> list[dict]:
        sql = ("SELECT id, repo, title, mode, model, state, requested_by, created_at, started_at,"
               " finished_at, cost, review_mark, parent_id, round FROM tasks")
        args: tuple = ()
        if state:
            sql += " WHERE state = ?"
            args = (state,)
        sql += " ORDER BY created_at DESC LIMIT ?"
        with self._db() as db:
            rows = db.execute(sql, (*args, limit)).fetchall()
        return [dict(r) for r in rows]

    def latest_for(self, requested_by: str) -> dict | None:
        """The newest task asked for by one requester, e.g. 'github:you/queue#12'."""
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM tasks WHERE requested_by = ? ORDER BY created_at DESC, rowid DESC"
                " LIMIT 1", (requested_by,)).fetchone()
        return dict(row) if row else None

    def not_started_in_a_row(self, requested_by: str) -> int:
        """How many of one requester's newest tasks, counting back from the latest, could not be
        started. The runner uses it to stop retrying an issue."""
        with self._db() as db:
            rows = db.execute(
                "SELECT state FROM tasks WHERE requested_by = ? ORDER BY created_at DESC,"
                " rowid DESC LIMIT 50", (requested_by,)).fetchall()
        n = 0
        for (state,) in rows:
            if state != "not_started":
                break
            n += 1
        return n

    def follow_ups_in_job(self, task_id: str) -> int:
        """How many review rounds the job this task belongs to has had: every task under the
        job's first task, however they are chained, except ones whose worker never started:
        refused ones, and ones the bridge could not begin (not_started, or failed before the
        worker started).
        A round that never ran cost nothing and gave nothing to review, so it isn't a round.
        """
        with self._db() as db:
            root = db.execute(
                "WITH RECURSIVE up(id, parent_id) AS ("
                "  SELECT id, parent_id FROM tasks WHERE id = ?"
                "  UNION SELECT t.id, t.parent_id FROM tasks t JOIN up ON t.id = up.parent_id)"
                " SELECT id FROM up WHERE parent_id IS NULL", (task_id,)).fetchone()
            if root is None:
                return 0
            (n,) = db.execute(
                "WITH RECURSIVE down(id) AS ("
                "  SELECT ?"
                "  UNION SELECT t.id FROM tasks t JOIN down ON t.parent_id = down.id"
                "   WHERE t.state != 'refused'"
                "     AND NOT (t.state IN ('failed', 'not_started') AND t.started_at IS NULL))"
                " SELECT COUNT(*) - 1 FROM down", (root[0],)).fetchone()
        return n

    def count_active(self) -> int:
        with self._db() as db:
            (n,) = db.execute(
                "SELECT COUNT(*) FROM tasks WHERE state IN ('queued', 'running')"
            ).fetchone()
        return n

    def spent_on(self, day: date) -> Decimal:
        """Money spent on tasks started on `day` (local date)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT cost, started_at, created_at FROM tasks WHERE cost IS NOT NULL"
            ).fetchall()
        total = Decimal("0")
        for r in rows:
            stamp = r["started_at"] or r["created_at"]
            if datetime.fromisoformat(stamp).astimezone().date() == day:
                total += Decimal(r["cost"])
        return total

    def mark(self, task_id: str, mark: str, note: str, actor: str) -> None:
        if mark not in ("good", "bad"):
            raise ValueError("mark must be 'good' or 'bad'")
        with self._db() as db:
            db.execute(
                "UPDATE tasks SET review_mark = ?, review_note = ?, reviewed_at = ? WHERE id = ?",
                (mark, note, now(), task_id),
            )
        self.log(task_id, actor, "review_marked", {"mark": mark, "note": note})

    def good_read_results(self) -> int:
        with self._db() as db:
            (n,) = db.execute(
                "SELECT COUNT(*) FROM tasks WHERE mode = 'read' AND review_mark = 'good'"
            ).fetchone()
        return n

    def fail_orphans(self) -> builtins.list[str]:
        """Fail tasks left queued or running by a bridge process that no longer exists.

        More than one process may share the database, so a task is only
        orphaned when the process that owns it has gone.
        """
        with self._db() as db:
            rows = db.execute(
                "SELECT id, bridge_pid FROM tasks WHERE state IN ('queued', 'running')"
            ).fetchall()
        ids = [r["id"] for r in rows if not _pid_alive(r["bridge_pid"])]
        for task_id in ids:
            self.update(task_id, state="failed", finished_at=now(),
                        error="bridge process ended while the task was active")
            self.log(task_id, "bridge", "task_failed", "orphaned: its bridge process ended")
        return ids


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
