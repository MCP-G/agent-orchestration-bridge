# Security

## Reporting a problem

Please use GitHub's private vulnerability reporting: open the **Security** tab of this repo and choose **Report a vulnerability**. Don't open a public issue. Say what an attacker needs to start with, what they get, and how to reproduce it.

Only the latest version on `main` is supported.

## What it assumes

- You trust yourself, everyone in `allowed_logins`, and the Mac it runs on.
- You trust the worker's provider with the code you point it at. `terms_approved` is where you say so.
- You don't trust the model's output, the contents of the repos, or anyone else who can write to the queue repo.

## What it defends against

| Threat | Defence |
|---|---|
| Someone who isn't allowed opens, edits, retitles or queues an issue | The issue is refused. Every editor in its history has to be allowed, not just the latest. Incomplete history is a refusal |
| Someone else approves a result on your behalf | A verdict counts only if the issue's events show your account applied the label |
| A file in the repo tells the worker to push, leak or break something | No push credentials, a scrubbed environment, a write sandbox, and evidence taken from git rather than from the report |
| The worker plants code for the bridge to run (git hooks, a doctored test suite) | The bridge's own git runs no hooks. Tests run sandboxed, with no internet and no keys |
| The worker asks another program to act for it (`open`, Apple events, Docker, tmux, the SSH agent) | The sandbox denies all of these. The worker can use local sockets only in its own folders |
| A report carries a live link, @mention or HTML | It is posted in a code fence longer than any run of backticks inside it |
| A report carries a key | Known key formats are redacted before the report is stored or posted |
| A private repo's report is published | The runner refuses to start on a public queue repo if any listed repo is private |
| Runaway cost | A reserve per task, a daily cap, a timeout, and a limit on review rounds |

## What it does not defend against

- **Reading.** The worker can read any file you can, apart from the list in `SECRETS` in [`bridge/sandbox.py`](bridge/sandbox.py). Add your own places to that list.
- **Sending.** The worker's sandbox allows network access, because it has to reach its model. In write mode it has a shell, so it could send out anything it can read. In read mode the Claude worker has only Read, Grep and Glob.
- **Unknown ways out of the sandbox.** The profile starts from "allow" and takes things away: writes, credential files, starting apps, Apple events, and other programs' local sockets. A macOS service that isn't on that list, and will act for whoever asks, would be a way round it.
- **The Gemini worker's sandbox** is Gemini CLI's own `permissive-open` profile. It limits writes, and does not hide credential files.
- **Malicious code in the result.** A write job's branch is code from a model that has read untrusted text. Review it before you run it.
- **Interference by people with access to the queue repo.** Triage access is enough to close your stop issue, take labels off, or hold a job up. It isn't enough to start a job or approve one. Keep the queue repo private, with collaborators you trust.
- **A compromised owner account.** Your label is the approval, so whoever has your GitHub account has your approval.
- **Someone with access to the Mac.** The log is append-only through the database's own triggers. Anyone who can open the file can remove them.
- **Secrets that don't look like secrets.** Redaction is pattern matching, and a worker that encoded a key first would get it through.
- **`--self-update`.** With this on, whoever can push to `main` of the repo you installed from decides what runs on your Mac. It is off by default.

## The runner's GitHub token

It stays in the runner's process. It is never put in the worker's environment, and the client refuses to follow redirects so that it is only ever sent to `api.github.com`. Give it access to the queue repo and nothing else.
