"""A stand-in for GitHub's API that works at the HTTP level, so the tests run the real client
(bridge/github.py) as well as the runner. No network. Anything it doesn't recognise fails loudly.

It was written from GitHub's published docs and GraphQL schema, not from recorded responses.
"""

from __future__ import annotations

import io
import json
import re
import urllib.error
import urllib.parse
from dataclasses import dataclass, field

from bridge.github import GitHubClient

OWNER = "the-owner"
TEAMMATE = "a-teammate"          # in allowed_logins, but not the owner
RUNNER = "the-runner"
STRANGER = "someone-else"        # may have write access to the queue repo; is not allowed
QUEUE = "agent: queue"
WORKING = "agent: working"
REVIEW = "agent: review"
ACCEPTED = "agent: accepted"
REJECTED = "agent: rejected"
STOP = "agent: stop"


@dataclass
class Issue:
    number: int
    title: str
    body: str
    author: str | None
    labels: list[str] = field(default_factory=list)
    state: str = "open"
    comments: list[str] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    editors: list[str | None] = field(default_factory=list)
    is_pull_request: bool = False
    more_edits: bool = False
    hide_edits: bool = False

    @property
    def status(self) -> str:
        """The one state label, failing if there are more."""
        (label,) = [name for name in self.labels if name != STOP]
        return label


class FakeGitHub:
    def __init__(self, repo: str = "your-org/agent-queue"):
        self.repo, self.private, self.login = repo, True, RUNNER
        self.items: dict[int, Issue] = {}
        self.requests: list = []
        self.clock = 0
        self.fail = lambda method, path, body: None      # return an HTTP status to fail a call

    # --- what people do ----------------------------------------------------------------------

    def add(self, title: str, body: str, *, author: str | None = OWNER,
            labels: tuple[str, ...] = (QUEUE,), labelled_by: str | None = None) -> int:
        number = len(self.items) + 1
        self.items[number] = Issue(number, title, body, author)
        for label in labels:
            self.label(number, label, labelled_by or author)
        return number

    def event(self, number: int, kind: str, by: str | None, label: str | None = None) -> None:
        self.clock += 1
        self.items[number].events.append({
            "id": self.clock, "event": kind, "actor": {"login": by} if by else None,
            "created_at": f"2030-01-01T00:{self.clock // 60:02}:{self.clock % 60:02}Z",
            **({"label": {"name": label, "color": "ededed"}} if label else {})})

    def label(self, number: int, label: str, by: str | None) -> None:
        if label not in self.items[number].labels:       # GitHub logs no event for a repeat
            self.items[number].labels.append(label)
            self.event(number, "labeled", by, label)

    def unlabel(self, number: int, label: str, by: str) -> None:
        self.items[number].labels.remove(label)
        self.event(number, "unlabeled", by, label)

    def edit(self, number: int, body: str, by: str | None) -> None:
        issue = self.items[number]
        issue.body = body
        issue.editors = [*(issue.editors or [issue.author]), by]

    def rename(self, number: int, title: str, by: str) -> None:
        self.items[number].title = title
        self.event(number, "renamed", by)

    # --- the API -------------------------------------------------------------------------------

    def client(self, settings) -> GitHubClient:
        return GitHubClient(settings, "runner-token", opener=self.open)

    def open(self, req, timeout):
        self.requests.append(req)
        url = urllib.parse.urlsplit(req.full_url)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        path = urllib.parse.unquote(url.path)
        body = json.loads(req.data) if req.data else None
        status = self.fail(req.get_method(), path, body)
        if status:
            raise urllib.error.HTTPError(req.full_url, status, "no", {}, io.BytesIO(b"no"))
        assert url.netloc == "api.github.com" and timeout
        out = self.route(req.get_method(), path, query, body)
        return io.BytesIO(json.dumps(out).encode())

    def route(self, method: str, path: str, query: dict, body):
        if (method, path) == ("GET", "/user"):
            return {"login": self.login}
        if (method, path) == ("POST", "/graphql"):
            return self.graphql(body)
        base = f"/repos/{self.repo}"
        if (method, path) == ("GET", base):
            return {"full_name": self.repo, "private": self.private}
        if (method, path) == ("GET", f"{base}/issues"):
            return self.search(query)
        m = re.fullmatch(re.escape(base) + r"/issues/(\d+)/(events|comments|labels)(?:/(.+))?",
                         path)
        assert m, f"FakeGitHub doesn't know {method} {path}"
        number, what, label = int(m[1]), m[2], m[3]
        issue = self.items[number]
        if (method, what) == ("GET", "events"):
            per, page = int(query["per_page"]), int(query["page"])
            newest_first = issue.events[::-1]            # the order is undocumented: be awkward
            return newest_first[per * (page - 1):per * page]
        if (method, what) == ("POST", "comments"):
            assert len(body["body"]) <= 65536
            issue.comments.append(body["body"])
            return {"id": 1}
        if (method, what) == ("POST", "labels"):
            for name in body["labels"]:
                self.label(number, name, self.login)
            return [{"name": name} for name in issue.labels]
        assert (method, what) == ("DELETE", "labels"), f"FakeGitHub doesn't know {method} {path}"
        self.unlabel(number, label, self.login)
        return [{"name": name} for name in issue.labels]

    def search(self, query: dict) -> list[dict]:
        assert set(query) <= {"labels", "state", "per_page", "sort", "direction", "creator",
                              "since"}
        hits = [i for i in self.items.values()
                if query["labels"] in i.labels and query["state"] in (i.state, "all")
                and query.get("creator") in (None, i.author)]
        hits.sort(key=lambda i: i.number, reverse=query["direction"] == "desc")
        return [{"number": i.number, "labels": [{"name": n} for n in i.labels],
                 "updated_at": "2030-01-01T00:00:00Z",
                 **({"pull_request": {}} if i.is_pull_request else {})}
                for i in hits[:int(query["per_page"])]]

    def graphql(self, body: dict) -> dict:
        assert "userContentEdits" in body["query"] and "lastEditedAt" in body["query"]
        v = body["variables"]
        assert f"{v['owner']}/{v['name']}" == self.repo
        i = self.items.get(v["number"])
        if i is None:
            return {"data": {"repository": {"issue": None}}, "errors": [{"type": "NOT_FOUND"}]}
        who = lambda login: {"login": login} if login else None      # noqa: E731
        return {"data": {"repository": {"issue": {
            "number": i.number, "title": i.title, "body": i.body, "author": who(i.author),
            "editor": who(i.editors[-1]) if i.editors else None,
            "lastEditedAt": "2030-01-01T00:00:00Z" if i.editors else None,
            "labels": {"nodes": [{"name": n} for n in i.labels]},
            "userContentEdits": {
                "pageInfo": {"hasNextPage": i.more_edits},
                "nodes": [] if i.hide_edits else [{"editor": who(e)} for e in i.editors]}}}}}
