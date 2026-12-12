"""Shared public errors, redaction and immutable deployment paths."""

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

type Object = dict[str, Any]
type Engine = Literal["agy", "codex"]


def safe(text: str) -> str:
    """Keep diagnostics and tool traces free of common authentication and account data."""
    text = re.sub(r"(?i)(?:bearer\s+|sk-|ya29\.|eyJ)[\w./+_=-]{8,}", "[redacted]", text)
    text = re.sub(
        r'(?i)"?(?:\w*token|account\w*|authorization|api[_-]?key|password|email|cookie)"?\s*[:=]\s*("[^"]*"|[^,\s]+)',
        "[redacted]",
        text,
    )
    return re.sub(
        r"[\w.+-]+@[\w.-]+|\b(?:\d{1,3}\.){3}\d{1,3}\b|(?:[a-fA-F0-9]{0,4}:){3,}[a-fA-F0-9:]+",
        "[redacted]",
        text,
    )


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
