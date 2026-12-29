"""The GitHub client: the token, paging, failures, and the block that keeps model output inert."""

import dataclasses
import json
import re
import urllib.request

import pytest

from bridge import github
from bridge.github import GitHubClient, GitHubError, plain, read_token
from bridge.orchestrator import Orchestrator
from bridge.runner import Runner
from tests.fake_github import OWNER, QUEUE, RUNNER, WORKING, FakeGitHub
from tests.test_trust import cycle


@pytest.fixture
def gh():
    return FakeGitHub()


# --- the token --------------------------------------------------------------------------------

def test_the_token_goes_in_the_header_and_only_to_github(cfg, gh):
    gh.client(cfg.github).myself()
    (req,) = gh.requests
    assert req.full_url == "https://api.github.com/user"
    assert req.get_header("Authorization") == "Bearer runner-token"


def test_the_client_never_follows_a_redirect(cfg):
    opener = GitHubClient(cfg.github, "tok")._open.__self__
    redirects = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    assert [type(h) for h in redirects] == [github._NoRedirects]
    assert redirects[0].redirect_request(None, None, 301, "", {}, "https://evil.example") is None


def test_the_worker_never_sees_the_github_token(cfg, store, gh, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "runner-token")
    runner = Runner(cfg, gh.client(cfg.github), RUNNER, Orchestrator(cfg, store))
    for fake in ("dumpenv", "argv"):
        n = gh.add("t", f"Repo: your-org/public\nMode: read\n---\nFAKE:{fake} go")
        cycle(runner)
        report = json.loads(store.latest_for(runner.ref(n))["result_json"])["report"]
        assert "test-key-123" in report or fake == "argv"        # its own key, and it did run
        assert "runner-token" not in report


def test_a_token_command_that_fails_or_prints_nothing_is_explained(cfg):
    for command in (("/usr/bin/false",), ("/no/such/command",), ("/usr/bin/true",)):
        with pytest.raises(GitHubError, match="token_command"):
            read_token(dataclasses.replace(cfg.github, token_command=command))
    ok = dataclasses.replace(cfg.github, token_command=("/bin/echo", "tok"))
    assert read_token(ok) == "tok"


# --- reading and moving issues ------------------------------------------------------------------

def test_events_are_read_across_pages_and_put_in_order(cfg, gh):
    n = gh.add("t", "")
    for _ in range(150):
        gh.event(n, "mentioned", OWNER)
    gh.label(n, WORKING, RUNNER)
    events = gh.client(cfg.github).events(n)
    assert events == [{"event": "labeled", "label": QUEUE, "actor": OWNER},
                      {"event": "labeled", "label": WORKING, "actor": RUNNER}]
    assert sum("/events" in r.full_url for r in gh.requests) == 2


def test_moving_an_issue_keeps_labels_that_are_not_states(cfg, gh):
    n = gh.add("t", "", labels=(QUEUE, "bug"))
    gh.client(cfg.github).move(n, WORKING)
    assert gh.items[n].labels == ["bug", WORKING]


@pytest.mark.parametrize("status", [301, 401, 403, 404, 500])
def test_http_errors_become_github_errors(cfg, gh, status):
    gh.fail = lambda method, path, body: status
    with pytest.raises(GitHubError, match=str(status)):
        gh.client(cfg.github).issues(QUEUE)


def test_an_issue_that_cannot_be_read_is_an_error(cfg, gh):
    with pytest.raises(GitHubError, match="NOT_FOUND"):
        gh.client(cfg.github).issue(99)


# --- model output stays inert -------------------------------------------------------------------

def closes(fence: str, line: str) -> bool:
    """CommonMark: a fence is closed by a line of at least as many backticks and nothing else."""
    m = re.fullmatch(r" {0,3}(`+)[ \t]*", line)
    return bool(m) and len(m[1]) >= len(fence)


@pytest.mark.parametrize("text", [
    "plain words",
    "```\n@the-owner [click](https://evil.example)\n```",
    "`````\n<img src=x>\n``````````",
    "   ```````   \nout",
    "`" * 5000,
    "",
])
def test_nothing_in_the_text_can_close_its_block(text):
    out = plain(text)
    lines = out.strip("\n").split("\n")
    fence = lines[0].removesuffix("text")
    assert re.fullmatch(r"`{3,41}", fence)
    assert closes(fence, lines[-1])
    assert not any(closes(fence, line) for line in lines[1:-1])


def test_a_report_that_tries_to_break_out_is_posted_inert(cfg, store, gh):
    runner = Runner(cfg, gh.client(cfg.github), RUNNER, Orchestrator(cfg, store))
    n = gh.add("t", "Repo: your-org/public\nMode: read\n---\nFAKE:breakout go")
    cycle(runner)
    comment = gh.items[n].comments[-1]
    before, block = comment.split("``````text\n")
    assert "@the-owner" not in before and "@the-owner" in block and "`````text" in block
    assert block.endswith("\n``````\n") and block.count("``````") == 1
