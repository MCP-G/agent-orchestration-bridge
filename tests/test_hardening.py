"""The Gemini worker's harder cases: what a stopped run costs, odd output, its sandbox flags and
its transcripts."""

import dataclasses
import json
from datetime import date
from decimal import Decimal

from bridge.gemini import STATE_DIRS, build_command, parse_output, price_of, worker_env
from bridge.orchestrator import Orchestrator
from tests.test_orchestrator import go

# What fake_gemini.write_transcript adds up to: tokens in, tokens out, and how much of the input
# was cached.
TRANSCRIPT_IN, TRANSCRIPT_OUT, TRANSCRIPT_CACHED = 1_000_000, 55_000, 800_000


def state_folders(cfg, task_id):
    return [cfg.gemini_home / sub / task_id for sub in STATE_DIRS]


# --- a stopped task is charged what it spent, and odd output still parses -------------------

def test_stopped_task_is_charged_what_its_transcript_shows(cfg, store):
    # A cap low enough to sit under what the transcript costs.
    cfg = dataclasses.replace(cfg, reserve_per_task=Decimal("0.50"))
    orch = Orchestrator(dataclasses.replace(cfg, task_timeout_seconds=1), store)
    task = store.get(go(orch, "transcript_sleep")["task_id"])
    assert task["error"] == "stopped: timeout"
    assert (task["tokens_in"], task["tokens_out"]) == (TRANSCRIPT_IN, TRANSCRIPT_OUT)
    expected = price_of(cfg, "test-model", TRANSCRIPT_IN, TRANSCRIPT_OUT, date.today(),
                        TRANSCRIPT_CACHED)
    assert expected > cfg.reserve_per_task      # so charging only the reserve would be wrong
    assert Decimal(task["cost"]) == expected


def test_stopped_task_without_a_transcript_still_pays_the_reserve(cfg, store):
    orch = Orchestrator(dataclasses.replace(cfg, task_timeout_seconds=1), store)
    task = store.get(go(orch, "sleep")["task_id"])
    assert Decimal(task["cost"]) == cfg.reserve_per_task


def test_output_with_noise_around_the_json_still_gives_report_and_usage(cfg, store):
    orch = Orchestrator(cfg, store)
    task_id = go(orch, "noisy")["task_id"]
    result = orch.collect(task_id)
    assert result["report"] == "Report: noisy."
    assert result["status"] == "ok"
    assert (store.get(task_id)["tokens_in"], store.get(task_id)["tokens_out"]) == (1000, 250)


def test_parse_output_takes_the_result_object_not_an_earlier_brace():
    out = ('log {"level": "warn"}\n{"response": "hi", "stats": {"models": {"m": {"tokens": '
           '{"prompt": 7, "candidates": 2, "thoughts": 1}}}}}\ntrailing words\n')
    assert parse_output(out) == ("hi", 7, 3, "m", None, 0)
    assert parse_output("no json here")[4] == "Gemini did not return JSON output"
    assert parse_output("{ broken")[4] == "Gemini's JSON output could not be read"


# --- a read task that writes a git-ignored file is flagged ------------------------------

def test_read_task_writing_an_ignored_file_is_flagged(cfg, store, repo):
    orch = Orchestrator(cfg, store)
    task_id = go(orch, "ignored")["task_id"]
    result = orch.collect(task_id)
    assert result["evidence"]["ignored_files"] == ["debug.log"]
    assert result["flags"] == ["read-only task changed files; the changes were thrown away"]
    assert result["status"] == "partial"
    assert not (repo["work"] / "debug.log").exists()


def test_clean_read_task_reports_no_ignored_files(cfg, store):
    orch = Orchestrator(cfg, store)
    result = orch.collect(go(orch, "ok")["task_id"])
    assert result["evidence"]["ignored_files"] == []
    assert result["flags"] == []


# --- both modes run in Gemini CLI's sandbox, with the profile pinned --------------------

def test_both_modes_run_in_the_sandbox(cfg):
    for mode in ("read", "write"):
        assert "--sandbox" in build_command(cfg, mode=mode, model="m", prompt="p")
    env = worker_env(cfg, "k", base={"SEATBELT_PROFILE": "permissive-open-anything",
                                     "PATH": "/usr/bin"})
    assert env["SEATBELT_PROFILE"] == "permissive-open"


def test_read_task_really_passes_sandbox_to_gemini(cfg, store):
    orch = Orchestrator(cfg, store)
    args = json.loads(orch.collect(go(orch, "argv")["task_id"])["report"])
    assert "--sandbox" in args
    assert args[args.index("--approval-mode") + 1] == "plan"


# --- transcripts: read for usage, then deleted ----------------------------------------------

def test_transcripts_are_deleted_after_each_task(cfg, store):
    orch = Orchestrator(cfg, store)
    task_id = go(orch, "transcript")["task_id"]
    assert store.get(task_id)["state"] == "review"
    assert not any(p.exists() for p in state_folders(cfg, task_id))


def test_startup_purges_finished_tasks_transcripts_but_keeps_running_ones(cfg, store):
    finished = store.create_task(repo="your-org/public", title="old", instructions="x",
                                 mode="read", model="test-model", requested_by="t",
                                 state="collected")
    running = store.create_task(repo="your-org/public", title="live", instructions="x",
                                mode="read", model="test-model", requested_by="t",
                                state="running")
    unknown = "0123456789ab"                         # an id this database has never seen
    for task_id in (finished, running, unknown):
        for folder in state_folders(cfg, task_id):
            (folder / "chats").mkdir(parents=True)
    not_a_task = cfg.gemini_home / ".gemini" / "tmp" / "someone-elses-project"
    not_a_task.mkdir(parents=True)

    # Keep the running task alive across fail_orphans: it belongs to this process.
    import os
    store.update(running, bridge_pid=os.getpid())
    orch = Orchestrator(cfg, store)

    assert not any(p.exists() for p in state_folders(cfg, finished))
    assert not any(p.exists() for p in state_folders(cfg, unknown))
    assert all(p.exists() for p in state_folders(cfg, running))
    assert not_a_task.exists()
    assert orch.purge_transcripts() == []
