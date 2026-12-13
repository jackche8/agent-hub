"""Shared public errors and immutable deployment paths."""

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

type Object = dict[str, Any]
type Engine = Literal["agy", "codex"]


class HubError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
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
