"""A Gemini job that reaches the per-task cap must not cost the whole cap and return nothing.

Every request sends everything read so far again, so input grows with the square of the number of
tool calls. Three things follow, each tested here:
- a stopped run keeps what the worker had written;
- the worker is told how cost grows and how many tool calls to plan for;
- cached input tokens are counted, and priced at a cached rate once the config gives one.
"""

import dataclasses
import json
from datetime import date
from decimal import Decimal

from bridge import gemini
from bridge.config import EXAMPLE_CONFIG, Price, load_config
from bridge.gemini import full_prompt, price_of, tool_call_guide
from bridge.orchestrator import Orchestrator
from bridge.runner import result_comment
from tests.test_orchestrator import go

ON = date(2026, 11, 22)
PRICES = (Price("test-model", date(2026, 1, 1), Decimal("2.00"), Decimal("10.00")),
         Price("test-model", date(2026, 12, 1), Decimal("4.00"), Decimal("20.00")))
WITH_CACHED_PRICE = (dataclasses.replace(PRICES[0], cached_input_usd_per_mtok=Decimal("0.10")),)
FAKE_KEY = "AIza" + "B" * 35     # the key-shaped text fake_gemini puts in its transcript


def fixed(cfg, **changes):
    """Prices, exchange rate and cap set here, so a change to the example config can't change
    what these tests mean."""
    defaults = {"prices": PRICES, "usd_rate": Decimal("0.7430"),
                "reserve_per_task": Decimal("3.00")}
    return dataclasses.replace(cfg, **(defaults | changes))


def stopped_task(cfg, store, fake):
    orch = Orchestrator(dataclasses.replace(cfg, task_timeout_seconds=1), store)
    task = store.get(go(orch, fake)["task_id"])
    return task, json.loads(task["result_json"])


# --- a stopped run keeps what the worker had written -------------------------------------------

def test_stopped_run_keeps_what_the_worker_had_written(cfg, store):
    task, result = stopped_task(cfg, store, "transcript_sleep")
    report = result["report"]
    assert (task["state"], task["error"]) == ("failed", "stopped: timeout")
    assert (result["status"], result["partial_report"]) == ("failed", True)
    assert report.startswith("PARTIAL REPORT. The worker was stopped (timeout)")
    assert "Finding 1: grid.css line 12 sets the image height." in report
    assert "Finding 2: card.html line 40." in report
    assert report.index("Finding 1") < report.index("Finding 2")
    assert report.count("Finding 1") == 1      # the half-streamed copy of the message is dropped


def test_partial_report_holds_only_the_workers_own_words_and_is_cleaned(cfg, store):
    _, result = stopped_task(cfg, store, "transcript_sleep")
    report = result["report"]
    for not_the_workers_words in ("PROMPT TEXT", "PRIVATE REASONING", "FILE CONTENTS"):
        assert not_the_workers_words not in report
    assert FAKE_KEY not in report              # redacted like any other report


def test_stopped_run_with_nothing_written_still_has_no_report(cfg, store):
    task, result = stopped_task(cfg, store, "sleep")
    assert task["state"] == "failed"
    assert (result["report"], result["partial_report"]) == ("", False)
    assert "Partial report" not in result_comment(task, "Gemini", "$")


def test_run_stopped_for_cost_posts_its_partial_report_and_token_counts(cfg, store, monkeypatch):
    monkeypatch.setattr(gemini, "BUDGET_POLL_SECONDS", 0.2)
    orch = Orchestrator(fixed(cfg, reserve_per_task=Decimal("1.50")), store)
    task = store.get(go(orch, "transcript_sleep")["task_id"])
    assert (task["state"], task["error"]) == ("failed", "stopped: over_budget")
    comment = result_comment(task, "Gemini", "$")
    assert "Tokens: 1,000,000 in (800,000 of them cached), 55,000 out." in comment
    assert "(!) Partial report: the worker was stopped before it finished." in comment
    assert "PARTIAL REPORT. The worker was stopped (over_budget)" in comment
    assert "Finding 2: card.html line 40." in comment


def test_finished_run_records_cached_tokens_and_is_not_partial(cfg, store):
    orch = Orchestrator(cfg, store)
    task = store.get(go(orch, "ok")["task_id"])
    result = json.loads(task["result_json"])
    assert result["usage"] == {"tokens_in": 1000, "tokens_out": 250, "tokens_cached": 400}
    assert result["partial_report"] is False
    assert result["report"] == "Report: did ok."
    comment = result_comment(task, "Gemini", "$")
    assert "Tokens: 1,000 in (400 of them cached), 250 out." in comment
    assert "Partial report" not in comment


# --- the worker is told how cost grows -------------------------------------------------------

def test_worker_is_told_how_many_tool_calls_to_plan_for(cfg, store):
    orch = Orchestrator(cfg, store)
    prompt = orch.collect(go(orch, "argv")["task_id"])["report"]
    calls = tool_call_guide(cfg, cfg.default_model, date.today())
    assert "Cost: this run has a spending cap." in prompt
    assert f"After about {calls} tool calls, stop and write your report" in prompt
    assert "Say each finding in your reply as soon as you have it" in prompt
    assert "Cost:" not in full_prompt("read", "t", "do it")     # only when a number is given


def test_tool_call_guide_follows_the_cap_and_the_price(cfg):
    cfg = fixed(cfg)
    assert tool_call_guide(cfg, "test-model", ON) == 15
    assert tool_call_guide(cfg, "test-model", date(2026, 12, 1)) == 10      # price doubles
    halved = dataclasses.replace(cfg, reserve_per_task=Decimal("1.50"))
    assert tool_call_guide(halved, "test-model", ON) == 10
    assert tool_call_guide(cfg, "no-such-model", ON) == gemini.MIN_TOOL_CALLS
    tiny = dataclasses.replace(cfg, reserve_per_task=Decimal("0.01"))
    assert tool_call_guide(tiny, "test-model", ON) == gemini.MIN_TOOL_CALLS
    huge = dataclasses.replace(cfg, reserve_per_task=Decimal("500"))
    assert tool_call_guide(huge, "test-model", ON) == gemini.MAX_TOOL_CALLS


# --- cached input: counted always, priced lower only when the config says so -------------------

def test_cached_input_costs_the_full_rate_until_the_config_gives_a_cached_price(cfg):
    cfg = fixed(cfg)
    full = price_of(cfg, "test-model", 2_000_000, 4_000, ON)
    assert full == Decimal("3.0017")
    assert price_of(cfg, "test-model", 2_000_000, 4_000, ON, 1_700_000) == full


def test_cached_input_costs_the_cached_rate_once_the_config_gives_one(cfg):
    cfg = fixed(cfg, prices=WITH_CACHED_PRICE)
    # 300k at $2.00 + 1.7m at $0.10 + 4k out at $10.00 = $0.81, times 0.7430.
    assert price_of(cfg, "test-model", 2_000_000, 4_000, ON, 1_700_000) == Decimal("0.6018")
    assert price_of(cfg, "test-model", 2_000_000, 4_000, ON) == Decimal("3.0017")
    # A cached count above the input count, or below nothing, can't push the cost down further.
    assert (price_of(cfg, "test-model", 1000, 0, ON, 5000)
            == price_of(cfg, "test-model", 1000, 0, ON, 1000))
    assert (price_of(cfg, "test-model", 1000, 0, ON, -5)
            == price_of(cfg, "test-model", 1000, 0, ON))


def test_budget_check_prices_cached_input_the_same_way_as_the_final_cost(cfg):
    name = "0123456789ab"
    chats = cfg.gemini_home / ".gemini" / "tmp" / name / "chats"
    chats.mkdir(parents=True)
    record = {"id": "m1", "type": "gemini", "model": "test-model",
              "tokens": {"input": 2_000_000, "output": 4_000, "cached": 1_700_000}}
    (chats / "session.jsonl").write_text(json.dumps(record) + "\n")
    assert gemini.transcript_usage(cfg, name) == (2_000_000, 4_000, 1_700_000, "test-model")
    assert gemini.spent_so_far(fixed(cfg), name, "test-model", ON) == Decimal("3.0017")
    assert (gemini.spent_so_far(fixed(cfg, prices=WITH_CACHED_PRICE), name, "test-model", ON)
            == Decimal("0.6018"))


def test_config_reads_a_cached_price_only_where_one_is_set(tmp_path):
    path = tmp_path / "bridge.toml"
    path.write_text(EXAMPLE_CONFIG.read_text("utf-8") + """
[[gemini.prices]]
model = "test-model-with-cached-price"
from = "2026-01-01"
input_usd_per_mtok = "1.00"
output_usd_per_mtok = "2.00"
cached_input_usd_per_mtok = "0.05"

[[gemini.prices]]
model = "test-model-without"
from = "2026-01-01"
input_usd_per_mtok = "1.00"
output_usd_per_mtok = "2.00"
""", "utf-8")
    cfg = load_config(path)
    with_price = cfg.price_for("test-model-with-cached-price", ON)
    assert with_price.cached_input_usd_per_mtok == Decimal("0.05")
    assert cfg.price_for("test-model-without", ON).cached_input_usd_per_mtok is None
