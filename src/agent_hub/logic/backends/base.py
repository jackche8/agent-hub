import json
import os
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from ..common import Object, Paths


def describe(value):
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def trace_id(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def diff_trace_splice(old: list[Object], new: list[Object]) -> tuple[int, int, list[Object]] | None:
    """Compute minimal (index, delete_count, entries) splice transforming old into new."""
    if old == new:
        return None
    start = 0
    limit = min(len(old), len(new))
    while start < limit and old[start] == new[start]:
        start += 1
    old_end = len(old)
    new_end = len(new)
    while old_end > start and new_end > start and old[old_end - 1] == new[new_end - 1]:
        old_end -= 1
        new_end -= 1
    return start, old_end - start, [dict(e) for e in new[start:new_end]]


@dataclass(frozen=True)
class DeltaOp:
    delta: str


@dataclass(frozen=True)
class AnswerOp:
    answer: str


@dataclass(frozen=True)
class TraceSpliceOp:
    index: int
    delete_count: int
    entries: list[Object]
    answer: str | None = None


type ProjectionOp = DeltaOp | AnswerOp | TraceSpliceOp


@dataclass
class Result:
    status: str
    answer: str
    trace: list[Object]
    usage: Object | None


class Backend(ABC):
    """Native CLI protocol adapter driven by Runner over a resident Rpc session."""

    def __init__(self, paths: Paths, agent_id: str):
        self.paths = paths
        self.agent_id = agent_id

    @staticmethod
    def atomic(path: Path, content: str):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as tmp:
            tmp.write(content)
        os.replace(tmp.name, path)

    @abstractmethod
    async def models(self) -> Object: ...

    @abstractmethod
    async def usage(self) -> Object: ...
