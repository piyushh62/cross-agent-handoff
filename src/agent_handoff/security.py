"""Secret detection and redaction.

Three layers:

1. *Sensitive files* (``.env``, private keys, credential stores) never have
   their content included in diffs; only their paths are listed.
2. *Pattern redaction* replaces well-known credential formats and
   ``SECRET=value``-style assignments with ``[REDACTED:<kind>]``.
3. *Environment redaction* replaces the literal values of secret-looking
   environment variables of the current process wherever they appear.

:func:`assert_no_secrets` is the final gate run on every serialized package
before it is stored or delivered. If anything still matches, the operation
fails rather than leaking.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

REDACTION_TEMPLATE = "[REDACTED:{kind}]"

# Order matters: specific formats first, generic assignments last.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
        ),
    ),
    ("anthropic_api_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_api_key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}")),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("stripe_key", re.compile(r"\b[rs]k_(?:live|test)_[0-9A-Za-z]{16,}")),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("sendgrid_api_key", re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])")),
    ("twilio_api_key", re.compile(r"\bSK[0-9a-fA-F]{32}\b")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ),
    ("bearer_token", re.compile(r"(?i)(?<=bearer\s)[A-Za-z0-9._~+/=-]{20,}")),
]

# user:password@ in connection strings / URLs -> redact only the password.
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^\s:/@'\"]+):(?!\[REDACTED)([^\s@/'\"]+)@")

_SECRET_NAME = r"[A-Za-z0-9_.\-]*(?:secret|passw(?:or)?d|passwd|pwd|token|api[_\-]?key|access[_\-]?key|private[_\-]?key|client[_\-]?secret|credential|auth[_\-]?key)[A-Za-z0-9_.\-]*"

# NAME = value / NAME: value / "name": "value"
_ASSIGNMENT = re.compile(
    r"(?i)(?P<key>[\"']?\b" + _SECRET_NAME + r"[\"']?)"
    r"(?P<sep>\s*(?::=|=|:)\s*)"
    r"(?P<q>[\"']?)(?P<val>[^\s\"',;]{6,})(?P=q)"
)

# Values on the right-hand side that are code references, not literals.
_NON_LITERAL_VALUE = re.compile(
    r"^(?:\$|\{|<|os\.|process\.|env\b|getenv|config\.|settings\.|self\.|this\.|\[REDACTED)|[()\[\]]"
)

_ENV_SECRET_NAME = re.compile(
    r"(?i)(?:^|_)(?:auth|pwd|dsn|cookie|pat)(?:_|$)"
    r"|secret|passw|token|api_?key|access_?key|private_?key|credential|session_?key|database_url|conn(?:ection)?_?str"
)

SENSITIVE_FILE_GLOBS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".netrc",
    "_netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "credentials",
    "credentials.json",
    "*credentials*.json",
    "service-account*.json",
    "secrets.*",
    "*.secrets",
    "*.tfvars",
    "*.tfstate",
    "*.tfstate.backup",
    ".htpasswd",
    "kubeconfig",
    ".dockerconfigjson",
)

_SAFE_ENV_EXAMPLES = (".env.example", ".env.sample", ".env.template", ".env.dist")


def is_sensitive_path(path: str) -> bool:
    name = PurePosixPath(path.replace("\\", "/")).name
    lower = name.lower()
    if lower in _SAFE_ENV_EXAMPLES:
        return False
    return any(fnmatch.fnmatch(lower, g) for g in SENSITIVE_FILE_GLOBS)


@dataclass
class RedactionResult:
    text: str
    counts: Counter[str] = field(default_factory=Counter)

    @property
    def total(self) -> int:
        return sum(self.counts.values())


class SecretLeakError(Exception):
    """Raised when content that must be secret-free still contains secrets."""

    def __init__(self, kinds: Iterable[str]):
        self.kinds = sorted(set(kinds))
        super().__init__(f"possible secrets detected: {', '.join(self.kinds)}")


class SecretRedactor:
    def __init__(self, environ: Mapping[str, str] | None = None, min_env_value_len: int = 8):
        env = os.environ if environ is None else environ
        values = {
            v
            for k, v in env.items()
            if v and len(v) >= min_env_value_len and _ENV_SECRET_NAME.search(k) and not _looks_like_path_or_flag(v)
        }
        # Longest first so overlapping values redact fully.
        self._env_values = sorted(values, key=len, reverse=True)

    # ------------------------------------------------------------------ #
    def redact(self, text: str) -> RedactionResult:
        counts: Counter[str] = Counter()
        if not text:
            return RedactionResult(text, counts)

        for value in self._env_values:
            if value in text:
                counts["environment_variable"] += text.count(value)
                text = text.replace(value, REDACTION_TEMPLATE.format(kind="environment_variable"))

        for kind, pattern in _PATTERNS:
            text, n = pattern.subn(REDACTION_TEMPLATE.format(kind=kind), text)
            if n:
                counts[kind] += n

        def _url(m: re.Match[str]) -> str:
            counts["url_credentials"] += 1
            return f"{m.group(1)}:{REDACTION_TEMPLATE.format(kind='password')}@"

        text = _URL_CREDENTIALS.sub(_url, text)

        def _assign(m: re.Match[str]) -> str:
            val = m.group("val")
            if _NON_LITERAL_VALUE.search(val) or _is_placeholder(val):
                return m.group(0)
            counts["secret_assignment"] += 1
            q = m.group("q")
            return f"{m.group('key')}{m.group('sep')}{q}{REDACTION_TEMPLATE.format(kind='secret_value')}{q}"

        text = _ASSIGNMENT.sub(_assign, text)
        return RedactionResult(text, counts)

    def scan(self, text: str) -> list[str]:
        """Return the kinds of secrets present in ``text`` (empty if clean)."""
        result = self.redact(text)
        return sorted(result.counts)

    def redact_obj(self, obj: Any, counts: Counter[str] | None = None) -> tuple[Any, Counter[str]]:
        """Recursively redact every string in a JSON-like structure."""
        counts = Counter() if counts is None else counts
        if isinstance(obj, str):
            r = self.redact(obj)
            counts.update(r.counts)
            return r.text, counts
        if isinstance(obj, list):
            return [self.redact_obj(i, counts)[0] for i in obj], counts
        if isinstance(obj, dict):
            return {k: self.redact_obj(v, counts)[0] for k, v in obj.items()}, counts
        return obj, counts

    def assert_no_secrets(self, text: str) -> None:
        kinds = self.scan(text)
        if kinds:
            raise SecretLeakError(kinds)


def _is_placeholder(val: str) -> bool:
    v = val.lower().strip("\"'")
    return (
        v in {"none", "null", "true", "false", "undefined", "required", "optional", "string", "changeme"}
        or set(v) <= {"*", "x", "."}
        or v.startswith(("your_", "your-", "<", "example", "dummy", "placeholder", "redacted"))
    )


def _looks_like_path_or_flag(v: str) -> bool:
    # Avoid treating paths, booleans and similar config as secrets; redacting
    # them would mangle the package without protecting anything.
    return v.lower() in {"true", "false", "1", "0", "yes", "no"} or "/" in v[:3] or ":\\" in v[:4] or v.startswith("\\\\")
