"""Shared public errors, redaction and immutable deployment paths."""

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

type Object = dict[str, Any]
type Engine = Literal["agy", "codex"]


_VAL_CHUNK = r'(?:[^",\s]++|"[^"]*"|")'
_KV_VAL = rf'(?:"[^"]*"|[^,\s]++(?:(?<=bearer)\s++[\w./+_=-]{{8,}}{_VAL_CHUNK}*+)*)'
_SAFE_PATTERNS = (
    re.compile(r"(?i)(?:bearer\s++|sk-|ya29\.|eyJ)[\w./+_=-]{8,}"),
    re.compile(rf'(?i)(?:"|(?<!\w))(?>\w*token)"?\s*+[:=]\s*+{_KV_VAL}'),
    re.compile(rf'(?i)(?:"|(?<!\w))(?>\w*account\w*+)"?\s*+[:=]\s*+{_KV_VAL}'),
    re.compile(
        rf'(?i)"?(?:authorization|api[_-]?key|password|email|cookie)"?\s*+[:=]\s*+{_KV_VAL}'
    ),
    re.compile(r"(?<![\w.+-])[\w.+-]++(?:@[\w.-]+|\+[\w.+-]++@[\w.-]+)+"),
    re.compile(r"(?<!\d)(?:\d{1,3}\.){3,}\d{1,3}(?!\d)"),
    re.compile(r"(?:[a-fA-F0-9]{0,4}:){3,}[a-fA-F0-9:]+"),
)


def safe(text: str) -> str:
    """Keep diagnostics and tool traces free of common authentication and account data."""
    spans = [m.span() for pat in _SAFE_PATTERNS for m in pat.finditer(text)]
    if not spans:
        return text
    spans.sort()
    parts: list[str] = []
    pos = 0
    cur_start, cur_end = spans[0]
    for start, end in spans[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            parts.append(text[pos:cur_start])
            parts.append("[redacted]")
            pos = cur_end
            cur_start, cur_end = start, end
    parts.append(text[pos:cur_start])
    parts.append("[redacted]")
    parts.append(text[cur_end:])
    return "".join(parts)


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
