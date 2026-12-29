"""The cleaner every piece of model output passes through before it is stored or shown.

Pattern matching catches secrets that look like secrets. It is a backstop, not a guarantee: a
worker that encoded a key first would get it past this.
"""

from __future__ import annotations

import re
from functools import partial

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(\x07|\x1b\\)")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Things that look like credentials. Matches are replaced, never stored.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private-key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("google-api-key", re.compile(r"AIza[0-9A-Za-z_\-]{35}")),
    ("anthropic-key", re.compile(r"sk-ant-[0-9A-Za-z_\-]{20,}")),
    ("openai-style-key", re.compile(r"\bsk-[0-9A-Za-z]{32,}\b")),
    ("github-token", re.compile(r"\b(gh[pousr]_[0-9A-Za-z]{30,}|github_pat_[0-9A-Za-z_]{40,})\b")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[0-9A-Za-z\-]{10,}\b")),
    ("stripe-key", re.compile(r"\b[rs]k_(live|test)_[0-9A-Za-z]{16,}\b")),
    ("url-credentials", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")),
    ("assigned-secret", re.compile(
        r"(?i)(?<![A-Za-z])(api[_-]?key|secret|token|password|passwd)(\s*[:=]\s*)"
        r"([\"']?)[^\s\"']{8,}\3")),
)
EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
SAFE_EMAIL_DOMAINS = ("example.com", "example.org", "noreply.github.com", "anthropic.com",
                      "users.noreply.github.com")


def _redact_secret(name: str, match: re.Match[str]) -> str:
    if name == "assigned-secret":
        return f"{match.group(1)}{match.group(2)}[REDACTED:{name}]"
    return f"[REDACTED:{name}]"


def _redact_email(match: re.Match[str]) -> str:
    address = match.group(0)
    if address.lower().endswith(SAFE_EMAIL_DOMAINS):
        return address
    return "[REDACTED:email]"


def clean(text: str | None, max_chars: int) -> str:
    """Strip terminal codes and control characters, redact secrets and emails, cap the length."""
    if not text:
        return ""
    text = ANSI.sub("", text)
    text = CONTROL.sub("", text)
    for name, pattern in SECRET_PATTERNS:
        text = pattern.sub(partial(_redact_secret, name), text)
    text = EMAIL.sub(_redact_email, text)
    if len(text) > max_chars:
        cut = len(text) - max_chars
        text = text[:max_chars] + f"\n[TRUNCATED: {cut} more characters]"
    return text
