import dataclasses
from decimal import Decimal

import pytest

from bridge.guards import Refused, check_task


def ok(cfg, store, **kw):
    args = {"repo": "your-org/public", "mode": "read", "model": cfg.default_model} | kw
    check_task(cfg, store, **args)


def refused(cfg, store, match, **kw):
    with pytest.raises(Refused, match=match):
        ok(cfg, store, **kw)


def test_a_public_read_task_passes(cfg, store):
    ok(cfg, store)


def test_kill_switch_file_stops_everything(cfg, store):
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    cfg.stop_file.touch()
    refused(cfg, store, "kill switch")


def test_kill_switch_in_config(cfg, store):
    refused(dataclasses.replace(cfg, enabled=False), store, "kill switch")


def test_repo_not_on_allowlist(cfg, store):
    refused(cfg, store, "not on the repo allowlist", repo="your-org/not-listed")


def test_private_repo_refused_until_the_provider_is_accepted(cfg, store):
    refused(cfg, store, "has not accepted", repo="your-org/private")
    ok(dataclasses.replace(cfg, terms_approved=True), store, repo="your-org/private")


def test_write_is_refused_while_write_mode_is_off(cfg, store):
    refused(cfg, store, "write mode is off", mode="write")


def test_read_only_repo_refuses_write_even_with_write_mode_on(cfg, store):
    on = dataclasses.replace(cfg, write_mode=True)
    ok(on, store, mode="write")
    refused(on, store, "allows only these modes", repo="your-org/readonly", mode="write")


def test_unknown_model(cfg, store):
    refused(cfg, store, "not in allowed_models", model="made-up")


def test_daily_cap(cfg, store):
    task_id = store.create_task(repo="your-org/public", title="t", instructions="i",
                                mode="read", model=cfg.default_model, requested_by="test")
    store.update(task_id, state="review", started_at="2099-01-01T00:00:00+00:00",
                 cost=Decimal("1"))
    # Spending counts by the day the task started, so pass that day in.
    from datetime import date
    day = date(2099, 1, 1)
    tight = dataclasses.replace(cfg, daily_cap=Decimal("2.00"),
                                reserve_per_task=Decimal("1.50"))
    with pytest.raises(Refused, match="daily cap reached"):
        check_task(tight, store, repo="your-org/public", mode="read",
                   model=cfg.default_model, today=day)
    roomy = dataclasses.replace(tight, daily_cap=Decimal("2.50"))
    check_task(roomy, store, repo="your-org/public", mode="read", model=cfg.default_model,
               today=day)


def test_concurrency_limit(cfg, store):
    for _ in range(cfg.max_concurrent_tasks):
        store.create_task(repo="your-org/public", title="t", instructions="i", mode="read",
                          model=cfg.default_model, requested_by="test")
    refused(cfg, store, "already active")
