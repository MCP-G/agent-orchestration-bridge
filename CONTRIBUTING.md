# Contributing

Bug reports and pull requests are welcome. For anything larger than a fix, open an issue first so we can agree on the approach before you spend time on it.

```bash
uv sync
uv run pytest -q
uv run ruff check
```

The tests need macOS for the sandbox checks; elsewhere those are skipped. They use fake workers and a fake GitHub: no network, no cost.

A few things to know:

- **A guard needs a test that fails without it.** Break the guard, watch the test fail, put it back, and say in the pull request that you did.
- **No runtime dependencies.** If the standard library can do it in a page, use the standard library.
- **Refusals explain themselves.** Someone reading one on their phone should know what to do next.
- **Comments say why**, not what.
- Security problems go through [SECURITY.md](SECURITY.md), not a pull request.

If you run the tests from inside a sandboxed terminal (a coding agent's, for instance), the `sandbox-exec` tests fail with `sandbox_apply: Operation not permitted`. macOS doesn't nest sandboxes. Run them from an ordinary terminal.

Contributions are made under the [Apache 2.0 licence](LICENSE).
