"""The example config is safe as shipped, and a wrong or missing config says what to do."""

import pytest

from bridge import runner as runner_mod
from bridge.config import EXAMPLE_CONFIG, ConfigError, load_config

EXAMPLE = EXAMPLE_CONFIG.read_text("utf-8")


def load(tmp_path, text):
    path = tmp_path / "bridge.toml"
    path.write_text(text, "utf-8")
    return load_config(path)


def test_the_example_config_can_run_nothing():
    cfg = load_config(EXAMPLE_CONFIG)
    assert cfg.enabled is False
    assert cfg.write_mode is False
    assert cfg.terms_approved is False
    assert cfg.repos == ()


def test_the_commented_out_parts_of_the_example_are_valid(tmp_path):
    lines, on = [], False
    for line in EXAMPLE.splitlines():
        on = (on or line.startswith("# [[")) and line.startswith("#")
        lines.append(line[2:] if on else line)
    cfg = load(tmp_path, "\n".join(lines))
    (repo,) = cfg.repos
    assert (repo.name, repo.modes, repo.test_command) == (
        "your-org/your-repo", ("read",), ("npm", "test"))
    assert [p.model for p in cfg.prices] == ["your-gemini-model"]


def test_a_missing_config_says_how_to_make_one(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match=r"cp '.*bridge\.example\.toml' '.*nope\.toml'"):
        load_config(tmp_path / "nope.toml")
    monkeypatch.setenv("BRIDGE_CONFIG", str(tmp_path / "nope.toml"))
    with pytest.raises(SystemExit, match="Copy the example"):       # words, not a traceback
        runner_mod.main()


@pytest.mark.parametrize("old, new, why", [
    ('allowed_logins = ["your-login"]', 'allowed_logins = ["other"]', "must include"),
    ('rejected = "agent: rejected"', 'rejected = "Agent: Accepted"', "must all be different"),
    ('queue_repo = "your-org/agent-queue"', 'queue_repo = "agent-queue"', "queue_repo must look"),
    ('kind = "claude" ', 'kind = "other" ', "worker.kind"),
    ('daily_cap = "10.00"', "", "no 'daily_cap' setting"),
    ("enabled = false", "enabled = ", "not valid TOML"),
])
def test_a_wrong_config_is_refused_with_a_reason(tmp_path, old, new, why):
    assert old in EXAMPLE
    with pytest.raises(ConfigError, match=why):
        load(tmp_path, EXAMPLE.replace(old, new))


def test_only_a_real_true_switches_things_on(tmp_path):
    text = EXAMPLE.replace("enabled = false", 'enabled = "false"', 1)
    text = text.replace("write_mode = false", "write_mode = 1")
    cfg = load(tmp_path, text)
    assert cfg.enabled is False and cfg.write_mode is False
