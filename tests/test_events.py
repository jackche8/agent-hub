"""Unit and contract tests for biz/events.py (EventBus) and tests/test_sse_fold.mjs."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_hub.biz.events import (
    DETAIL_EVENTS,
    HEARTBEAT_FRAME,
    HEARTBEAT_SEC,
    MAX_QUEUE_BYTES,
    MAX_QUEUE_ITEMS,
    EventBus,
)
from agent_hub.logic.backends.base import AnswerOp, DeltaOp, TraceSpliceOp


def _parse_sse(frame: str) -> dict[str, object]:
    """Parse one raw SSE frame into {comment | event, id, data}."""
    if frame.startswith(":"):
        return {"comment": frame}
    event_type = None
    event_id = None
    data_lines: list[str] = []
    for line in frame.splitlines():
        if line.startswith("id: "):
            event_id = line[4:]
        elif line.startswith("event: "):
            event_type = line[7:]
        elif line.startswith("data: "):
            data_lines.append(line[6:])
    return {
        "id": event_id,
        "event": event_type,
        "data": json.loads("\n".join(data_lines)),
    }


async def test_event_bus_no_ring_buffer_and_monotonic_seq():
    bus = EventBus()
    other = EventBus()
    assert len(bus.boot_id) == 8
    assert bus.boot_id != other.boot_id
    assert bus.sync_meta() == {"boot_id": bus.boot_id, "sync_seq": 0}

    # Publish events BEFORE any subscriber connects: no ring buffer replays them.
    s1 = bus.publish("agent.updated", {"project_key": "p1", "agent_id": "a1", "status": "idle"})
    s2 = bus.publish(
        "turn.delta",
        {"project_key": "p1", "agent_id": "a1", "session_id": "s1", "turn_id": "t1", "delta": "hi"},
    )
    assert (s1, s2) == (1, 2)
    assert bus.sync_meta() == {"boot_id": bus.boot_id, "sync_seq": 2}

    gen = bus.stream(project_key="p1", agent_id="a1")
    try:
        connected = _parse_sse(await anext(gen))
        assert connected == {
            "id": None,
            "event": "connected",
            "data": {"boot_id": bus.boot_id, "seq": 2},
        }
        # connected does NOT increment seq; next live event starts at seq=3 (old events never replayed).
        s3 = bus.publish(
            "turn.delta",
            {
                "project_key": "p1",
                "agent_id": "a1",
                "session_id": "s1",
                "turn_id": "t1",
                "delta": "live",
            },
        )
        assert s3 == 3
        ev = _parse_sse(await asyncio.wait_for(anext(gen), timeout=1.0))
        assert ev["id"] == f"{bus.boot_id}:3"
        assert ev["event"] == "turn.delta"
        assert ev["data"] == {
            "boot_id": bus.boot_id,
            "seq": 3,
            "project_key": "p1",
            "agent_id": "a1",
            "session_id": "s1",
            "turn_id": "t1",
            "delta": "live",
        }
    finally:
        await gen.aclose()
    assert bus.subscriber_count == 0


async def test_event_bus_scoped_fanout_and_summary_boundary():
    bus = EventBus()

    # Summary-only (no params), partial params (also summary-only), and two distinct detail scopes.
    sub_all = bus.stream()
    sub_proj_only = bus.stream(project_key="p1")
    sub_p1_a1 = bus.stream(project_key="p1", agent_id="a1")
    sub_p2_a1 = bus.stream(project_key="p2", agent_id="a1")
    streams = [sub_all, sub_proj_only, sub_p1_a1, sub_p2_a1]
    try:
        for s in streams:
            assert _parse_sse(await anext(s))["event"] == "connected"
        assert bus.subscriber_count == 4

        # Privacy boundary: agent.updated MUST reject detail fields.
        for forbidden in ("prompt", "answer", "trace", "error", "workspace_note"):
            with pytest.raises(ValueError):
                bus.publish(
                    "agent.updated",
                    {"project_key": "p1", "agent_id": "a1", forbidden: "secret"},
                )

        # Summary event reaches ALL subscribers across all projects.
        bus.publish("agent.updated", {"project_key": "p1", "agent_id": "a1", "status": "running"})
        for s in streams:
            ev = _parse_sse(await asyncio.wait_for(anext(s), timeout=1.0))
            assert ev["event"] == "agent.updated"
            assert ev["data"]["project_key"] == "p1"

        # Detail events for p1/a1 reach ONLY sub_p1_a1.
        bus.publish(
            "turn.started",
            {
                "project_key": "p1",
                "agent_id": "a1",
                "session_id": "ses-1",
                "turn_id": "t-1",
                "status": "running",
            },
        )
        bus.publish_session_changed("p1", "a1", "ses-2", "switched")
        assert "agent.commands" not in DETAIL_EVENTS
        with pytest.raises(ValueError, match="Unknown SSE event type"):
            bus.publish(
                "agent.commands",
                {"project_key": "p1", "agent_id": "a1", "backend": "agy", "commands": []},
            )
        # Follow with a summary marker so other subscribers receive it immediately if detail leaked.
        bus.publish("agent.updated", {"project_key": "p2", "agent_id": "a1", "status": "idle"})

        p1_events = [
            _parse_sse(await asyncio.wait_for(anext(sub_p1_a1), timeout=1.0)) for _ in range(3)
        ]
        assert [e["event"] for e in p1_events] == [
            "turn.started",
            "session.changed",
            "agent.updated",
        ]
        assert p1_events[1]["data"]["active_session_id"] == "ses-2"
        assert p1_events[1]["data"]["reason"] == "switched"

        # Summary-only, project-only, and p2/a1 MUST skip all p1/a1 detail events.
        for s in (sub_all, sub_proj_only, sub_p2_a1):
            ev = _parse_sse(await asyncio.wait_for(anext(s), timeout=1.0))
            assert ev["event"] == "agent.updated"
            assert ev["data"]["project_key"] == "p2"
    finally:
        for s in streams:
            await s.aclose()


async def test_event_bus_publish_ops_and_optional_splice_answer():
    bus = EventBus()
    gen = bus.stream(project_key="p1", agent_id="a1")
    try:
        assert _parse_sse(await anext(gen))["event"] == "connected"

        last_seq = bus.publish_ops(
            "p1",
            "a1",
            "ses-1",
            "t-1",
            [
                DeltaOp("正文一🚀"),
                TraceSpliceOp(0, 0, [{"id": "tc1", "tool": "read", "at": 4}], answer=None),
                TraceSpliceOp(0, 0, [{"id": "m1", "kind": "message", "output": "甲"}], answer="乙"),
                TraceSpliceOp(0, 1, [{"id": "m2", "kind": "message", "output": "乙"}], answer=""),
                AnswerOp("终答"),
            ],
        )
        assert last_seq == 5

        events = [_parse_sse(await asyncio.wait_for(anext(gen), timeout=1.0)) for _ in range(5)]
        assert [e["event"] for e in events] == [
            "turn.delta",
            "turn.trace",
            "turn.trace",
            "turn.trace",
            "turn.answer",
        ]
        # AGY trace splice omits `answer` key completely when None.
        assert "answer" not in events[1]["data"]
        assert events[1]["data"]["deleteCount"] == 0
        assert events[1]["data"]["entries"] == [{"id": "tc1", "tool": "read", "at": 4}]
        # Codex atomic candidate switch carries `answer` (including explicit empty string "").
        assert events[2]["data"]["answer"] == "乙"
        assert events[3]["data"]["deleteCount"] == 1
        assert "answer" in events[3]["data"] and events[3]["data"]["answer"] == ""
        assert events[4]["data"]["answer"] == "终答"

        with pytest.raises(ValueError):
            bus.publish_session_changed("p1", "a1", "ses-1", "bogus")
    finally:
        await gen.aclose()


async def test_event_bus_dual_limit_item_and_utf8_byte_overflow_resync():
    assert MAX_QUEUE_ITEMS == 256
    assert MAX_QUEUE_BYTES == 8 * 1024 * 1024

    # 1. Exact 256-item boundary: 256 queued events succeed; 257th clears queue & emits resync(overflow).
    bus_items = EventBus()
    gen = bus_items.stream(project_key="p1", agent_id="a1")
    try:
        assert _parse_sse(await anext(gen))["event"] == "connected"
        for i in range(MAX_QUEUE_ITEMS):
            bus_items.publish(
                "turn.delta",
                {
                    "project_key": "p1",
                    "agent_id": "a1",
                    "session_id": "s1",
                    "turn_id": "t1",
                    "delta": str(i),
                },
            )
        # Drain all 256 without overflow.
        for i in range(MAX_QUEUE_ITEMS):
            ev = _parse_sse(await asyncio.wait_for(anext(gen), timeout=1.0))
            assert ev["event"] == "turn.delta"
            assert ev["data"]["delta"] == str(i)

        # Now push 257 + 5 extra without draining -> single resync(overflow), seq NOT incremented by resync.
        seq_before_extra = bus_items.seq
        for i in range(MAX_QUEUE_ITEMS + 6):
            bus_items.publish(
                "turn.delta",
                {
                    "project_key": "p1",
                    "agent_id": "a1",
                    "session_id": "s1",
                    "turn_id": "t1",
                    "delta": f"burst-{i}",
                },
            )
        seq_after_burst = bus_items.seq
        assert seq_after_burst == seq_before_extra + MAX_QUEUE_ITEMS + 6

        resync_ev = _parse_sse(await asyncio.wait_for(anext(gen), timeout=1.0))
        assert resync_ev == {"id": None, "event": "resync", "data": {"reason": "overflow"}}
        assert bus_items.seq == seq_after_burst

        # After reading resync, subsequent live events resume normally.
        bus_items.publish(
            "turn.delta",
            {
                "project_key": "p1",
                "agent_id": "a1",
                "session_id": "s1",
                "turn_id": "t1",
                "delta": "recovered",
            },
        )
        live = _parse_sse(await asyncio.wait_for(anext(gen), timeout=1.0))
        assert live["event"] == "turn.delta"
        assert live["data"]["delta"] == "recovered"
    finally:
        await gen.aclose()

    # 2. Real 8 MiB UTF-8 byte boundary (multi-byte CJK chars: 3 bytes/char) without truncating frames.
    bus_bytes = EventBus()
    gen_b = bus_bytes.stream(project_key="p1", agent_id="a1")
    try:
        assert _parse_sse(await anext(gen_b))["event"] == "connected"
        # Each "字" is 3 UTF-8 bytes -> 1,000,000 chars == 3,000,000 bytes (~2.86 MiB).
        chunk_3mb = "字" * 1_000_000
        # 2 frames (~6 MB) fit under 8 MiB and arrive intact (untruncated).
        bus_bytes.publish(
            "turn.delta",
            {
                "project_key": "p1",
                "agent_id": "a1",
                "session_id": "s1",
                "turn_id": "t1",
                "delta": chunk_3mb,
            },
        )
        bus_bytes.publish(
            "turn.delta",
            {
                "project_key": "p1",
                "agent_id": "a1",
                "session_id": "s1",
                "turn_id": "t1",
                "delta": chunk_3mb,
            },
        )
        # 3rd frame pushes queued UTF-8 bytes to ~9 MB (> 8 MiB) while item count is only 3 (< 256).
        bus_bytes.publish(
            "turn.delta",
            {
                "project_key": "p1",
                "agent_id": "a1",
                "session_id": "s1",
                "turn_id": "t1",
                "delta": chunk_3mb,
            },
        )
        ev = _parse_sse(await asyncio.wait_for(anext(gen_b), timeout=1.0))
        assert ev == {"id": None, "event": "resync", "data": {"reason": "overflow"}}

        # Verify a single large frame under 8 MiB is delivered completely untruncated.
        bus_bytes.publish(
            "turn.delta",
            {
                "project_key": "p1",
                "agent_id": "a1",
                "session_id": "s1",
                "turn_id": "t1",
                "delta": chunk_3mb,
            },
        )
        intact = _parse_sse(await asyncio.wait_for(anext(gen_b), timeout=1.0))
        assert intact["data"]["delta"] == chunk_3mb
    finally:
        await gen_b.aclose()

    # 3. Explicit scoped resync (storage_error) does not increment seq and targets matching scope.
    bus_resync = EventBus()
    s_target = bus_resync.stream(project_key="p1", agent_id="a1")
    s_other = bus_resync.stream(project_key="p1", agent_id="a2")
    try:
        assert _parse_sse(await anext(s_target))["event"] == "connected"
        assert _parse_sse(await anext(s_other))["event"] == "connected"
        bus_resync.resync("storage_error", project_key="p1", agent_id="a1")
        assert bus_resync.seq == 0
        assert _parse_sse(await asyncio.wait_for(anext(s_target), timeout=1.0)) == {
            "id": None,
            "event": "resync",
            "data": {"reason": "storage_error"},
        }
        bus_resync.publish(
            "agent.updated", {"project_key": "p1", "agent_id": "a2", "status": "idle"}
        )
        other_ev = _parse_sse(await asyncio.wait_for(anext(s_other), timeout=1.0))
        assert other_ev["event"] == "agent.updated"
    finally:
        await s_target.aclose()
        await s_other.aclose()


async def test_event_bus_heartbeat_and_close_all():
    assert HEARTBEAT_SEC == 15.0
    assert EventBus()._heartbeat_sec == 15.0

    # 1. Idle subscriber receives `: heartbeat\n\n` without incrementing seq.
    bus = EventBus(heartbeat_sec=0.04)
    gen = bus.stream()
    try:
        assert _parse_sse(await anext(gen))["event"] == "connected"
        hb = await asyncio.wait_for(anext(gen), timeout=1.0)
        assert hb == HEARTBEAT_FRAME
        assert bus.seq == 0
    finally:
        await gen.aclose()

    # 2. close_all() immediately terminates active idle subscribers even with default 15s heartbeat.
    bus_long = EventBus(heartbeat_sec=15.0)
    g1 = bus_long.stream()
    g2 = bus_long.stream(project_key="p1", agent_id="a1")
    assert _parse_sse(await anext(g1))["event"] == "connected"
    assert _parse_sse(await anext(g2))["event"] == "connected"
    assert bus_long.subscriber_count == 2

    async def drain(gen_iter):
        return [item async for item in gen_iter]

    t1 = asyncio.create_task(drain(g1))
    t2 = asyncio.create_task(drain(g2))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    bus_long.close_all()
    assert await asyncio.wait_for(asyncio.gather(t1, t2), timeout=1.0) == [[], []]
    assert bus_long.subscriber_count == 0

    # New subscriptions after close_all() terminate immediately without emitting connected.
    g3 = bus_long.stream()
    assert [item async for item in g3] == []


def _run_sse_fold_script(script: Path) -> str:
    node = shutil.which("node")
    if not node:
        pytest.fail(
            f"node executable is required to verify {script.name} (never silently skip contract checks)."
        )
    proc = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        pytest.fail(f"{script.name} failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


def test_sse_fold_contract_suite_runs_with_node():
    script = Path(__file__).with_name("test_sse_fold.mjs")
    assert script.is_file(), f"Missing versioned contract fold script: {script}"
    stdout = _run_sse_fold_script(script)
    assert "ALL 11 CONTRACT FOLD CHECKS PASSED" in stdout


def test_sse_fold_fails_explicitly_when_node_missing(monkeypatch):
    script = Path(__file__).with_name("test_sse_fold.mjs")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(pytest.fail.Exception, match="node executable is required"):
        _run_sse_fold_script(script)
