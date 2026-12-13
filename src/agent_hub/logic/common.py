"""Shared public errors, redaction and immutable deployment paths."""

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

type Object = dict[str, Any]
type Engine = Literal["agy", "codex"]


# Cap the three unbounded prefix/suffix/local-part quantifiers at 64 so matching stays O(n);
# results differ from unbounded regexes only when a key prefix/suffix or email local part exceeds
# 64 chars (RFC 5321 caps email local parts at 64 octets).
_TOKEN_RE = re.compile(r"(?i)(?:bearer\s+|sk-|ya29\.|eyJ)[\w./+_=-]{8,}")
_KV_RE = re.compile(
    r'(?i)"?(?:\w{0,64}token|account\w{0,64}|authorization|api[_-]?key|password|email|cookie)"?\s*[:=]\s*("[^"]*"|[^,\s]+)'
)
_NET_RE = re.compile(
    r"[\w.+-]{1,64}@[\w.-]+|\b(?:\d{1,3}\.){3}\d{1,3}\b|(?:[a-fA-F0-9]{0,4}:){3,}[a-fA-F0-9:]+"
)


def safe(text: str) -> str:
    """Keep diagnostics and tool traces free of common authentication and account data."""
    text = _TOKEN_RE.sub("[redacted]", text)
    text = _KV_RE.sub("[redacted]", text)
    return _NET_RE.sub("[redacted]", text)


class HubError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(safe(message)[:1000])
        self.code = code

    def payload(self) -> Object:
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class Paths:
    project: Path
    data: Path

    def __post_init__(self):
        for name in ("project", "data"):
            object.__setattr__(self, name, getattr(self, name).expanduser().resolve())
        if not self.project.is_dir():
            raise HubError("PROJECT", f"找不到项目目录 {self.project}")
        self.data.mkdir(mode=0o700, parents=True, exist_ok=True)

    @property
    def key(self) -> str:
        return hashlib.sha256(os.fsencode(self.project)).hexdigest()

    @property
    def directory(self) -> Path:
        path = self.data / self.key
        path.mkdir(mode=0o700, exist_ok=True)
        return path
