"""In-memory SSE event bus with scoped fan-out, dual-limit slow-consumer resync, and heartbeats."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import deque
from collections.abc import AsyncIterator, Iterable

from ..logic.backends.base import AnswerOp, DeltaOp, ProjectionOp, TraceSpliceOp
from ..logic.common import Object

MAX_QUEUE_ITEMS = 256
MAX_QUEUE_BYTES = 8 * 1024 * 1024  # 8 MiB UTF-8
HEARTBEAT_SEC = 15.0
HEARTBEAT_FRAME = ": heartbeat\n\n"

SUMMARY_EVENTS = frozenset({"agent.updated"})
DETAIL_EVENTS = frozenset(
    {
        "turn.started",
        "turn.delta",
        "turn.answer",
        "turn.trace",
        "turn.finished",
        "session.changed",
        "agent.commands",
    }
)
BUSINESS_EVENTS = SUMMARY_EVENTS | DETAIL_EVENTS
FORBIDDEN_SUMMARY_KEYS = frozenset({"prompt", "answer", "trace", "error", "workspace_note"})
SESSION_CHANGE_REASONS = frozenset({"created", "switched", "rolled_back", "titled"})
RESYNC_REASONS = frozenset({"overflow", "restart", "storage_error"})


def format_sse(event_type: str, data: Object, *, event_id: str | None = None) -> str:
    """Serialize one Server-Sent Events frame."""
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if event_id is not None:
        return f"id: {event_id}\nevent: {event_type}\ndata: {encoded}\n\n"
    return f"event: {event_type}\ndata: {encoded}\n\n"


class _Subscriber:
    """Per-connection bounded queue (item count AND UTF-8 byte limits, no single-frame truncation)."""

    __slots__ = (
        "project_key",
        "agent_id",
        "_max_items",
        "_max_bytes",
        "_queue",
        "_queued_bytes",
        "_resync_reason",
        "_closed",
        "_wakeup",
    )

    def __init__(
        self,
        project_key: str | None,
        agent_id: str | None,
        *,
        max_items: int,
        max_bytes: int,
    ) -> None:
        # Detail stream requires BOTH project_key and agent_id; missing either means summary-only.
        if project_key and agent_id:
            self.project_key: str | None = project_key
            self.agent_id: str | None = agent_id
        else:
            self.project_key = None
            self.agent_id = None
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._queue: deque[tuple[str, int]] = deque()
        self._queued_bytes = 0
        self._resync_reason: str | None = None
        self._closed = False
        self._wakeup = asyncio.Event()

    def matches_detail(self, project_key: str, agent_id: str) -> bool:
        return self.project_key == project_key and self.agent_id == agent_id

    def push(self, frame: str, size_bytes: int) -> None:
        if self._closed:
            return
        if self._resync_reason is not None:
            # Already pending a resync; discard further stale frames until consumer reads resync.
            return
        if len(self._queue) >= self._max_items or self._queued_bytes + size_bytes > self._max_bytes:
            self._queue.clear()
            self._queued_bytes = 0
            self._resync_reason = "overflow"
            self._wakeup.set()
            return
        self._queue.append((frame, size_bytes))
        self._queued_bytes += size_bytes
        self._wakeup.set()

    def trigger_resync(self, reason: str) -> None:
        if self._closed:
            return
        self._queue.clear()
        self._queued_bytes = 0
        self._resync_reason = reason
        self._wakeup.set()

    def close(self) -> None:
        self._closed = True
        self._queue.clear()
        self._queued_bytes = 0
        self._resync_reason = None
        self._wakeup.set()

    def pop_nowait(self) -> str | None:
        if self._resync_reason is not None:
            reason = self._resync_reason
            self._resync_reason = None
            return format_sse("resync", {"reason": reason})
        if self._queue:
            frame, size_bytes = self._queue.popleft()
            self._queued_bytes -= size_bytes
            return frame
        return None


class EventBus:
    """In-memory scoped SSE fan-out bus (zero ring buffer, zero persistence)."""

    def __init__(
        self,
        *,
        boot_id: str | None = None,
        max_queue_items: int = MAX_QUEUE_ITEMS,
        max_queue_bytes: int = MAX_QUEUE_BYTES,
        heartbeat_sec: float = HEARTBEAT_SEC,
    ) -> None:
        self._boot_id = boot_id or secrets.token_hex(4)
        self._seq = 0
        self._max_queue_items = max_queue_items
        self._max_queue_bytes = max_queue_bytes
        self._heartbeat_sec = heartbeat_sec
        self._subscribers: set[_Subscriber] = set()
        self._closed = False

    @property
    def boot_id(self) -> str:
        return self._boot_id

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def sync_meta(self) -> Object:
        """Read (boot_id, sync_seq) atomically in the current event-loop tick for HTTP snapshots."""
        return {"boot_id": self._boot_id, "sync_seq": self._seq}

    def publish(self, event_type: str, payload: Object) -> int:
        """Publish one scoped business event, returning its strictly monotonic seq."""
        if event_type not in BUSINESS_EVENTS:
            raise ValueError(f"Unknown SSE event type: {event_type!r}")
        if event_type in SUMMARY_EVENTS:
            leaked = FORBIDDEN_SUMMARY_KEYS.intersection(payload)
            if leaked:
                raise ValueError(
                    f"Summary event {event_type!r} must not include detail fields: {sorted(leaked)}"
                )
            target_project = None
            target_agent = None
        else:
            target_project = payload.get("project_key")
            target_agent = payload.get("agent_id")
            if not isinstance(target_project, str) or not target_project:
                raise ValueError(f"Detail event {event_type!r} requires non-empty project_key")
            if not isinstance(target_agent, str) or not target_agent:
                raise ValueError(f"Detail event {event_type!r} requires non-empty agent_id")
            if event_type == "session.changed":
                reason = payload.get("reason")
                if reason not in SESSION_CHANGE_REASONS:
                    raise ValueError(f"Invalid session.changed reason: {reason!r}")

        self._seq += 1
        seq = self._seq
        data: Object = {**payload, "boot_id": self._boot_id, "seq": seq}
        frame = format_sse(event_type, data, event_id=f"{self._boot_id}:{seq}")
        size_bytes = len(frame.encode("utf-8"))

        if event_type in SUMMARY_EVENTS:
            for sub in tuple(self._subscribers):
                sub.push(frame, size_bytes)
        else:
            assert target_project is not None and target_agent is not None
            for sub in tuple(self._subscribers):
                if sub.matches_detail(target_project, target_agent):
                    sub.push(frame, size_bytes)
        return seq

    def publish_ops(
        self,
        project_key: str,
        agent_id: str,
        session_id: str,
        turn_id: str,
        ops: Iterable[ProjectionOp],
    ) -> int | None:
        """Publish backend ProjectionOp items as scoped turn.delta / turn.answer / turn.trace events."""
        last_seq: int | None = None
        base: Object = {
            "project_key": project_key,
            "agent_id": agent_id,
            "session_id": session_id,
            "turn_id": turn_id,
        }
        for op in ops:
            if isinstance(op, DeltaOp):
                last_seq = self.publish("turn.delta", {**base, "delta": op.delta})
            elif isinstance(op, AnswerOp):
                last_seq = self.publish("turn.answer", {**base, "answer": op.answer})
            elif isinstance(op, TraceSpliceOp):
                payload: Object = {
                    **base,
                    "index": op.index,
                    "deleteCount": op.delete_count,
                    "entries": [dict(e) for e in op.entries],
                }
                if op.answer is not None:
                    payload["answer"] = op.answer
                last_seq = self.publish("turn.trace", payload)
            else:
                raise TypeError(f"Unsupported ProjectionOp: {op!r}")
        return last_seq

    def publish_session_changed(
        self,
        project_key: str,
        agent_id: str,
        active_session_id: str,
        reason: str,
    ) -> int:
        """Publish a scoped session.changed event (created | switched | rolled_back | titled)."""
        return self.publish(
            "session.changed",
            {
                "project_key": project_key,
                "agent_id": agent_id,
                "active_session_id": active_session_id,
                "reason": reason,
            },
        )

    def resync(
        self,
        reason: str = "overflow",
        *,
        project_key: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        """Send a control resync event (never increments seq) to matching subscribers."""
        if reason not in RESYNC_REASONS:
            raise ValueError(f"Invalid resync reason: {reason!r}")
        for sub in tuple(self._subscribers):
            if project_key is not None and agent_id is not None:
                if not sub.matches_detail(project_key, agent_id):
                    continue
            elif project_key is not None:
                if sub.project_key != project_key:
                    continue
            sub.trigger_resync(reason)

    def close_all(self) -> None:
        """Terminate all active SSE streams promptly for graceful shutdown."""
        self._closed = True
        subs = list(self._subscribers)
        self._subscribers.clear()
        for sub in subs:
            sub.close()

    async def stream(
        self,
        *,
        project_key: str | None = None,
        agent_id: str | None = None,
    ) -> AsyncIterator[str]:
        """Async generator yielding SSE frames: connected, scoped business events, resync, heartbeats."""
        if self._closed:
            return
        sub = _Subscriber(
            project_key,
            agent_id,
            max_items=self._max_queue_items,
            max_bytes=self._max_queue_bytes,
        )
        self._subscribers.add(sub)
        initial_seq = self._seq
        try:
            yield format_sse("connected", {"boot_id": self._boot_id, "seq": initial_seq})
            while not sub._closed:
                frame = sub.pop_nowait()
                if frame is not None:
                    yield frame
                    continue
                sub._wakeup.clear()
                # Re-check after clearing wakeup to avoid any race before waiting.
                if sub._closed:
                    break
                frame = sub.pop_nowait()
                if frame is not None:
                    yield frame
                    continue
                try:
                    await asyncio.wait_for(sub._wakeup.wait(), timeout=self._heartbeat_sec)
                except TimeoutError:
                    if not sub._closed:
                        yield HEARTBEAT_FRAME
        finally:
            self._subscribers.discard(sub)
            sub.close()
