"""A small GitHub client for the runner: only the calls it needs, standard library only.

Jobs are issues in one repo (the queue repo) and a job's state is a label. The runner signs in as
its own GitHub account, with a token read from a command (normally the Keychain) at start-up. The
token stays in this process: it is never put in the environment, so the worker, which gets an
allowlisted environment anyway, can't see it.

Two endpoints matter for safety, because GitHub lets anyone with write access edit an issue:
- `issue()` reads the body, title, author and *every* editor in one GraphQL query, so the text that
  was checked is the text that runs. The REST API doesn't say who edited an issue.
- `events()` reads who applied each label, and who renamed the issue.
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import GitHubSettings

API_URL = "https://api.github.com"
TIMEOUT_SECONDS = 30
COMMENT_LIMIT = 60000          # GitHub's limit is 65,536 characters; leave room for the frame
PAGE = 100                     # the most GitHub returns in one page
MAX_EVENT_PAGES = 10
MAX_BACKTICKS = 40             # longer runs in model output are shortened, so a fence stays small

ISSUE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      number
      title
      body
      author { login }
      editor { login }
      lastEditedAt
      labels(first: 100) { nodes { name } }
      userContentEdits(first: 100) {
        pageInfo { hasNextPage }
        nodes { editor { login } }
      }
    }
  }
}
"""


class GitHubError(RuntimeError):
    pass


class HistoryUnknown(GitHubError):
    """GitHub didn't give the issue's whole history, so nobody can vouch for it."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib would send the token on to wherever a redirect points. GitHub redirects calls to a
    renamed repo, so a redirect means the config is out of date: an error, not a detour."""

    def redirect_request(self, *args, **kwargs):
        return None


def read_token(settings: GitHubSettings) -> str:
    try:
        out = subprocess.run(list(settings.token_command), capture_output=True, text=True,
                             check=True, timeout=30)
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise GitHubError("no GitHub token: the [github] token_command in the config failed "
                          "(see 'Set it up' in the README)") from exc
    token = out.stdout.strip()
    if not token:
        raise GitHubError("the [github] token_command in the config printed nothing")
    return token


class GitHubClient:
    def __init__(self, settings: GitHubSettings, token: str, opener=None):
        self.s = settings
        self._repo = f"/repos/{settings.queue_repo}"
        self._headers = {"Authorization": f"Bearer {token}",
                         "Accept": "application/vnd.github+json",
                         "Content-Type": "application/json",
                         "User-Agent": "agent-orchestration-bridge",
                         "X-GitHub-Api-Version": "2022-11-28"}
        self._open = opener or urllib.request.build_opener(_NoRedirects).open

    def _call(self, method: str, path: str, body: Any = None, query: dict | None = None,
              missing_ok: bool = False) -> Any:
        url = API_URL + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=self._headers)  # noqa: S310
        try:
            with self._open(req, timeout=TIMEOUT_SECONDS) as resp:
                raw = resp.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            if missing_ok and exc.code == 404:
                return None
            detail = exc.read().decode(errors="replace")[:500]
            raise GitHubError(f"{method} {path} failed: HTTP {exc.code} {detail}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise GitHubError(f"{method} {path} failed: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise GitHubError(f"{method} {path} did not return JSON") from exc

    # --- reads -----------------------------------------------------------------------------

    def myself(self) -> str:
        return self._call("GET", "/user")["login"]

    def queue_repo(self) -> dict:
        """{name, private}: the queue repo as GitHub names it now."""
        repo = self._call("GET", self._repo)
        return {"name": repo["full_name"], "private": bool(repo["private"])}

    def issues(self, label: str, *, state: str = "open", creator: str | None = None,
               since: str | None = None, newest: bool = False) -> list[dict]:
        """Up to 100 issues carrying a label, oldest first (or most recently updated first):
        [{number, labels, updated_at}]. GitHub lists pull requests as issues; they are left out."""
        query = {"labels": label, "state": state, "per_page": PAGE,
                 "sort": "updated" if newest else "created",
                 "direction": "desc" if newest else "asc"}
        if creator:
            query["creator"] = creator
        if since:
            query["since"] = since
        found = self._call("GET", f"{self._repo}/issues", query=query)
        return [{"number": i["number"], "labels": [lab["name"] for lab in i["labels"]],
                 "updated_at": i["updated_at"]}
                for i in found if "pull_request" not in i]

    def issue(self, number: int) -> dict:
        """One issue with the login of everyone who has ever edited its body, read in one query.
        An author or editor GitHub no longer knows (a deleted account) comes back as None."""
        owner, name = self.s.queue_repo.split("/")
        out = self._call("POST", "/graphql", body={
            "query": ISSUE_QUERY,
            "variables": {"owner": owner, "name": name, "number": number}})
        if out.get("errors"):
            raise GitHubError(f"reading issue #{number} failed: {str(out['errors'])[:500]}")
        found = ((out.get("data") or {}).get("repository") or {}).get("issue")
        if not found:
            raise GitHubError(f"issue #{number} could not be read")
        edits = found["userContentEdits"] or {"nodes": [], "pageInfo": {"hasNextPage": False}}
        if edits["pageInfo"]["hasNextPage"]:
            raise HistoryUnknown("it has been edited more than 100 times")
        editors = [_login((edit or {}).get("editor")) for edit in edits["nodes"]]
        if found["lastEditedAt"]:
            if not editors:
                raise HistoryUnknown("it was edited, but GitHub gave no edit history")
            editors.append(_login(found["editor"]))
        return {"number": found["number"], "title": found["title"], "body": found["body"],
                "author": _login(found["author"]), "editors": editors,
                "labels": [lab["name"] for lab in found["labels"]["nodes"]]}

    def events(self, number: int) -> list[dict]:
        """Every label and rename event on an issue, oldest first: {event, label, actor}.
        GitHub doesn't document the order it returns them in, so they are sorted here."""
        raw: list[dict] = []
        for page in range(1, MAX_EVENT_PAGES + 1):
            batch = self._call("GET", f"{self._repo}/issues/{number}/events",
                               query={"per_page": PAGE, "page": page})
            raw += batch
            if len(batch) < PAGE:
                break
        else:
            raise HistoryUnknown(f"it has more than {PAGE * MAX_EVENT_PAGES} events")
        raw.sort(key=lambda e: (e["created_at"], e["id"]))
        return [{"event": e["event"], "label": (e.get("label") or {}).get("name"),
                 "actor": _login(e.get("actor"))}
                for e in raw if e["event"] in ("labeled", "unlabeled", "renamed")]

    # --- writes ----------------------------------------------------------------------------

    def move(self, number: int, label: str) -> None:
        """Put an issue in one state. GitHub has no single "swap this label" call, so the new
        label goes on before the old ones come off: a crash in between leaves an issue with two
        state labels, which the runner recovers from, never one with none. The labels are not
        replaced as a set, because that could wipe a stop label added at the same moment."""
        now = self._call("POST", f"{self._repo}/issues/{number}/labels", body={"labels": [label]})
        others = {name.lower() for name in self.s.state_labels} - {label.lower()}
        old_labels = [lab["name"] for lab in now if lab["name"].lower() in others]
        # The queue label goes last: if any step fails, the issue is still queued and is retaken.
        for old in sorted(old_labels, key=lambda n: n.lower() == self.s.label_queue.lower()):
            self._call("DELETE", f"{self._repo}/issues/{number}/labels/"
                                 f"{urllib.parse.quote(old, safe='')}", missing_ok=True)

    def comment(self, number: int, text: str) -> None:
        self._call("POST", f"{self._repo}/issues/{number}/comments", body={"body": text})


def _login(actor: dict | None) -> str | None:
    return actor["login"].lower() if actor else None


def plain(text: str) -> str:
    """Wrap untrusted text so GitHub shows it exactly as typed: no links, images, @mentions,
    issue references or HTML. The fence is longer than any run of backticks inside, so nothing
    in the text can close it."""
    text = re.sub(rf"`{{{MAX_BACKTICKS},}}", "`" * MAX_BACKTICKS, text)
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"\n{fence}text\n{text}\n{fence}\n"
