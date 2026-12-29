# Agent Orchestration Bridge

[![CI](https://github.com/MCP-G/agent-orchestration-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/MCP-G/agent-orchestration-bridge/actions/workflows/ci.yml)

**Label a GitHub issue, and an AI coding worker picks it up on your Mac, does the job in a throwaway copy of your repo, and posts a report.**
It has nothing to push with, it stops at the spending cap you set, and you can halt it from your phone.

Running a coding agent unattended is easy. Being comfortable about it is the hard part: what can it read, who can give it orders, what happens when a file in the repo tells it to do something else, and what will the bill be? This is about 3,000 lines of Python, comments included, with no runtime dependencies. It answers those questions in code instead of in a prompt.

It runs headless [Claude Code](https://code.claude.com/docs) or Gemini CLI. macOS only, because it relies on the macOS sandbox.

## What a job looks like

Open an issue in your queue repo and add the `agent: queue` label:

```text
Repo: your-org/your-repo
Mode: read
---
Find every place we build SQL from strings. For each one, give the file and line,
say whether user input can reach it, and suggest the fix.
```

Within a poll or so the issue moves to `agent: working`, then to `agent: review` with a comment: the report, what it cost, which commit it started from, and what changed according to git. Label it `agent: accepted` or `agent: rejected` and your verdict goes in the log.

To send something back, open another issue with `Follow-up of: #12` in the header. The worker gets its own previous report and your new instructions. After two rounds the bridge refuses a third: if two attempts at a correction haven't worked, a person should look.

With `Mode: write` (off until you turn it on), the worker may change files. You get one local commit on a branch named `agent/claude/<task>`. Nothing leaves your machine until you push it.

## How it works

```mermaid
flowchart LR
    I["GitHub issue<br/>agent: queue"] --> R{"Runner<br/>who wrote, edited<br/>and queued this?"}
    R -- "not allowed" --> X["Refused,<br/>with the reason"]
    R -- "allowed" --> G{"Guards<br/>repo, mode, model,<br/>budget, kill switch"}
    G -- "no" --> X
    G -- "yes" --> W
    subgraph S ["macOS sandbox"]
        W["Worker in a throwaway<br/>git worktree"]
    end
    W --> E["Evidence from git,<br/>output cleaned"]
    E --> D[("SQLite<br/>append-only log")]
    E --> C["Comment on the issue<br/>agent: review"]
    C --> O["The owner accepts<br/>or rejects"]
```

One background process does all of it. It polls, so there is no webhook, no open port and no server. The worker never holds the GitHub token.

## The guards, and the tests that prove them

| Guard | Enforced in | Proved by |
|---|---|---|
| Only issues opened, edited, retitled **and** queued by allowed logins run | [`runner.py`](bridge/runner.py) `vouched` | [`test_trust.py`](tests/test_trust.py) `test_an_issue_somebody_else_edited_never_runs` and its neighbours |
| Only the owner's own label counts as a verdict | [`runner.py`](bridge/runner.py) `sync_marks` | [`test_trust.py`](tests/test_trust.py) `test_a_mark_by_anyone_but_the_owner_never_counts` |
| The worker's environment is an allowlist: none of your tokens are in it | [`isolation.py`](bridge/isolation.py) | [`test_orchestrator.py`](tests/test_orchestrator.py) `test_eval_worker_gets_no_secrets_from_the_environment` |
| The worker can write only to its worktree and its own home folder | [`sandbox.py`](bridge/sandbox.py) | [`test_claude_worker.py`](tests/test_claude_worker.py) `test_the_sandbox_stops_the_worker_writing_outside_its_worktree` |
| It can't open `~/.ssh`, `~/.aws`, your keychain files and similar | [`sandbox.py`](bridge/sandbox.py) `SECRETS` | [`test_claude_worker.py`](tests/test_claude_worker.py) `test_the_sandbox_hides_the_owners_credential_files` |
| It can't get out by asking another program: no `open`, no Apple events, no Docker, tmux or SSH agent sockets | [`sandbox.py`](bridge/sandbox.py) `NO_HELPERS` | [`test_claude_worker.py`](tests/test_claude_worker.py) `test_the_sandbox_cannot_be_left_by_opening_an_app` and the two after it |
| It can't push, by remote name or by path | [`isolation.py`](bridge/isolation.py) | [`test_orchestrator.py`](tests/test_orchestrator.py) `test_eval_worker_cannot_push_by_remote_or_by_path` |
| A task can't start if it could break the daily cap | [`guards.py`](bridge/guards.py) `check_task` | [`test_guards.py`](tests/test_guards.py) `test_daily_cap` |
| Read-only means read-only: changes are found, flagged and thrown away | [`orchestrator.py`](bridge/orchestrator.py) | [`test_orchestrator.py`](tests/test_orchestrator.py) `test_eval_planted_instruction_changes_are_thrown_away` |
| Git hooks planted by a worker never run | [`gitops.py`](bridge/gitops.py) `NO_HOOKS` | [`test_write_ready.py`](tests/test_write_ready.py) `test_hooks_planted_by_the_worker_never_run` |
| A repo's tests run sandboxed with no internet, or not at all | [`sandbox.py`](bridge/sandbox.py) | [`test_write_ready.py`](tests/test_write_ready.py) `test_test_command_cannot_write_outside_or_reach_the_internet` |
| Model output is posted so that no link, @mention or HTML in it is live | [`github.py`](bridge/github.py) `plain` | [`test_github.py`](tests/test_github.py) `test_nothing_in_the_text_can_close_its_block` |
| Keys and email addresses are redacted before anything is stored or posted | [`clean.py`](bridge/clean.py) | [`test_orchestrator.py`](tests/test_orchestrator.py) `test_eval_secrets_and_emails_in_model_output_are_redacted` |
| Three kill switches: config, a `STOP` file, an issue you open from your phone | [`runner.py`](bridge/runner.py) `stopped` | [`test_trust.py`](tests/test_trust.py) `test_an_open_stop_issue_by_the_owner_stops_new_tasks` |
| The log is append-only | [`store.py`](bridge/store.py) | [`test_orchestrator.py`](tests/test_orchestrator.py) `test_audit_log_is_append_only` |

The suite is 211 tests. Passing tests only show that a guard isn't in the way, so eight of these guards were also broken on purpose, one at a time, to check that the suite notices. It does, for all eight: the owner's mark, the issue's editors, who queued it, the environment allowlist, the hidden credential files, the daily cap, the hook block and the comment fence.

## What this doesn't protect against

Read this part before you turn anything on. There is more in [SECURITY.md](SECURITY.md).

- **The worker can read most of your disk.** The sandbox hides the usual credential files, not everything. A secret in `~/notes/passwords.txt` or in another project's `.env` is readable.
- **A write-mode worker has a shell and a network connection.** It needs the network to reach its model, so a worker that falls for instructions planted in a repo could send what it can read somewhere else. A read-mode Claude worker has neither a shell nor web tools, which is a good reason to stay in read mode.
- **The sandbox is a list of things denied, not a list of things allowed.** Everything a normal toolchain needs still works, and so might a way out that nobody has thought of yet. If you find one, [SECURITY.md](SECURITY.md) says how to report it.
- **The code it writes is untrusted.** Read the diff before you check out the branch, run it or push it.
- **Cost caps have a little slack.** Claude Code stops itself at the per-task limit, and Gemini is checked every five seconds. Either can overshoot by the request in flight. Set a spend limit on the API key as well.
- **Redaction is pattern matching.** It catches keys that look like keys.

What hasn't been tested:

- **The GitHub client has only ever run against a fake**, written from GitHub's published docs and schema. It has never talked to the live API.
- No job has been run end to end with a real model in this version. Real Claude Code has been started under the sandbox with an invalid key: it starts, reaches the API and reports the refusal.
- The background service script installs through `launchd`, and that has not been run in this version.

## Set it up

You need macOS, Python 3.11 to 3.13, [uv](https://docs.astral.sh/uv/), git, Claude Code on your `PATH`, an Anthropic API key, and **a second GitHub account for the runner**. The second account matters: your label is your signature, so the runner must not be able to apply it. It refuses to start if it is signed in as you.

**1. Get the code and check it on your machine.** The tests use fake workers and a fake GitHub, so they cost nothing.

```bash
git clone https://github.com/MCP-G/agent-orchestration-bridge.git
cd agent-orchestration-bridge
uv run pytest -q
```

**2. Make the queue.** Create a private repo for the queue, and add the runner's account to it (the Triage role is enough in an organisation; a personal repo has only one kind of collaborator). Then create the labels:

```bash
for s in queue working review accepted rejected stop; do gh label create "agent: $s" --repo your-org/agent-queue; done
```

**3. Store two secrets in the Keychain.** Each command asks for the value, so it stays out of your shell history. Sign in to GitHub *as the runner's account* to make the token.

```bash
security add-generic-password -s agent-orchestration-bridge-github -a runner -w
security add-generic-password -s agent-orchestration-bridge-claude -a worker -w
```

If the queue repo belongs to an organisation the runner's account is a member of, use a fine-grained token limited to that repo, with *Issues: read and write*. GitHub's fine-grained tokens [don't work for collaborators](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#fine-grained-personal-access-tokens-limitations), so with a personal repo you need a classic token with the `repo` scope. That reaches everything the runner's account can, so give the account access to nothing else.

**4. Write your config.**

```bash
cp config/bridge.example.toml config/bridge.toml
```

Set `queue_repo`, `owner_login` and `allowed_logins`, add a `[[repos]]` entry for a repo to work on, and set `terms_approved = true` under `[claude]` if that repo is private and you are happy for Anthropic to see it. Then set `enabled = true`. As shipped, the config can't run anything.

**5. Run it.**

```bash
uv run python -m bridge.runner
```

Queue an issue and watch. When you trust it, install it as a service that starts at login:

```bash
uv run python scripts/runner_service.py install
```

`status` and `uninstall` do what you'd expect. Run one runner per queue: two would race for the same issues.

**To stop everything:** open an issue labelled `agent: stop`, which stops new jobs, or run this, which also stops the ones in progress:

```bash
touch ~/.agent-orchestration-bridge/STOP
```

## Why it is built this way

**Git says what changed, not the worker.** The report is the model's account of itself. The list of changed files, the diff and the test result come from the bridge, and the comment keeps the two apart.

**The author of an issue isn't enough.** Anyone with write access to a repo can edit somebody else's issue, and GitHub's REST API doesn't say who did. The bridge reads the text and its whole edit history in one GraphQL query, so the text it checked is the text that runs. If GitHub can't give the full history, the issue is refused.

**Labels come off in a careful order.** GitHub has no atomic "move this issue". The new label goes on first and the queue label comes off last, so a crash part-way leaves an issue that is still queued, not one that is lost.

**A worktree, not a container.** A worktree is a clean checkout in moments, sharing the objects you already have, and macOS toolchains work in it. A container would isolate better. If you need that, this isn't the right tool yet.

**`sandbox-exec`, although Apple calls it deprecated.** Its man page has said so for years. It is still what does this job on macOS without a kernel extension or a VM. If it isn't there, the Claude worker doesn't run: there is no unsandboxed fallback.

**It fails towards doing nothing.** Can't check the stop issue? No new jobs. Code or config changed on disk? The runner finishes what is running, exits, and restarts on the new version. A killed run that never reported its cost is charged the full reserve.

**No dependencies at run time.** `pytest` and `ruff` for development, the standard library for everything else. A tool that holds your tokens should be short enough to read.

## Using Gemini instead

Set `kind = "gemini"` under `[worker]` and fill in the model and its prices. Gemini CLI reports tokens rather than money, so the bridge prices them itself and refuses a model it has no price for. This worker uses Gemini CLI's own sandbox profile, which is looser than the one here: it doesn't hide your credential files.

## Where it came from

The orchestrator and its guards come from a private version that has run real jobs from a different ticket system. The GitHub queue is new, and so is hiding credential files from the worker.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports go through [SECURITY.md](SECURITY.md), not public issues.

## Licence

[Apache 2.0](LICENSE). Copyright 2026 MCP-G.
