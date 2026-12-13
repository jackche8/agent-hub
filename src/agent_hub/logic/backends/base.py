import json
import os
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..common import Object, Paths
from ..tool_policy import Plan


def describe(value):
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def trace_id(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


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
    """One native process per turn. A cancelled task interrupts the active CLI request."""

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
    async def run(
        self,
        plan: Plan,
        previous: str | None,
        prompt: str,
        bind: Callable,
        compact: bool = False,
        progress: Callable[[str, list[Object]], None] | None = None,
    ) -> Result: ...

    @abstractmethod
    async def rewind(self, plan: Plan, previous: str | None, turn_id: str | None) -> str | None: ...

    @abstractmethod
    async def models(self) -> Object: ...

    @abstractmethod
    async def usage(self) -> Object: ...
