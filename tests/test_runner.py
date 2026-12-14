"""Fast unit and reverse-acceptance tests for L2 S3a (biz/runner.py pool & concurrency kernel)."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any

import pytest

from agent_hub.biz.events import EventBus
from agent_hub.biz.runner import DEFAULT_IDLE_MINUTES, OpHandle, PooledCli, Runner
from agent_hub.logic.common import HubError, Object
from agent_hub.logic.tool_policy import Plan


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_plan(
    backend: str = "agy",
    *,
    tools: list[str] | None = None,
    mcp_only: bool = False,
    model: str | None = "m1",
) -> Plan:
    servers: Object = {}
    if tools is not None or mcp_only:
        servers["myai_tools"] = {
            "command": "echo",
            "args": ["mcp"],
            "enabled_tools": list(tools if tools is not None else ["fs_read"]),
        }
    return Plan(
        backend=backend,  # type: ignore[arg-type]
        mode="append",
        prompt="",
        model=model,
        effort=None,
        native=[],
        servers=servers,
        mcp_only=mcp_only,
        custom=False,
    )


class FakeStore:
    def __init__(self, agents: dict[str, Object]) -> None:
        self.agents = agents

    def agent(self, agent_id: str) -> Object:
        return dict(self.agents[agent_id])


@dataclass
class FakeRpc:
    """In-memory stand-in for Rpc (no subprocess spawned)."""

    name: str
    on_exit: Any = None
    on_commands: Any = None
    on_skills_changed: Any = None
    is_alive: bool = True
    closed: bool = False
    close_started: asyncio.Event = field(default_factory=asyncio.Event)
    close_gate: asyncio.Event | None = None
    enter_started: asyncio.Event = field(default_factory=asyncio.Event)
    enter_gate: asyncio.Event | None = None
    notify_calls: list[tuple[str, Object, float | None]] = field(default_factory=list)
    request_calls: list[tuple[str, Object, float | None]] = field(default_factory=list)
    block_notify: bool = False
    commands_by_sid: dict[str, list[Object]] = field(default_factory=dict)
    commands_events: dict[str, asyncio.Event] = field(default_factory=dict)
    live_counter: list[int] | None = None
    max_live: list[int] | None = None

    async def __aenter__(self) -> FakeRpc:
        self.enter_started.set()
        if self.enter_gate is not None:
            await self.enter_gate.wait()
        if self.live_counter is not None and self.max_live is not None:
            self.live_counter[0] += 1
            self.max_live[0] = max(self.max_live[0], self.live_counter[0])
        return self

    async def close(self) -> None:
        if self.closed:
            return
        self.close_started.set()
        if self.close_gate is not None:
            await self.close_gate.wait()
        self.closed = True
        self.is_alive = False
        if self.live_counter is not None:
            self.live_counter[0] = max(0, self.live_counter[0] - 1)

    async def notify(self, method: str, params: Object, *, timeout: float | None = None) -> None:
        self.notify_calls.append((method, params, timeout))
        if self.block_notify:
            try:
                async with asyncio.timeout(timeout):
                    await asyncio.Future()
            except TimeoutError as exc:
                raise HubError("RPC_TIMEOUT", "Timed out writing to stdin") from exc

    async def request(self, method: str, params: Object, timeout: float | None = 30) -> Object:
        self.request_calls.append((method, params, timeout))
        return {}

    def commands_for(self, sid: str) -> list[Object] | None:
        cmds = self.commands_by_sid.get(sid)
        return [dict(c) for c in cmds] if cmds is not None else None

    def set_commands(self, sid: str, cmds: list[Object]) -> None:
        self.commands_by_sid[sid] = [dict(c) for c in cmds]
        self.commands_events.setdefault(sid, asyncio.Event()).set()
        if self.on_commands is not None:
            self.on_commands(sid, [dict(c) for c in cmds])

    async def wait_commands(
        self,
        sid: str,
        *,
        timeout: float = 5.0,
        cancel_event: asyncio.Event | None = None,
    ) -> list[Object] | None:
        if (cmds := self.commands_for(sid)) is not None:
            return cmds
        ev = self.commands_events.setdefault(sid, asyncio.Event())
        ready_task = asyncio.create_task(ev.wait())
        tasks: set[asyncio.Task[bool]] = {ready_task}
        if cancel_event is not None:
            tasks.add(asyncio.create_task(cancel_event.wait()))
        try:
            await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        return self.commands_for(sid)


class FakeBackend:
    def __init__(
        self,
        backend_name: str,
        *,
        rpc_factory: Any,
        session_prefix: str = "ns",
        on_open: Any = None,
        on_ensure_compact: Any = None,
    ) -> None:
        self.backend_name = backend_name
        self._rpc_factory = rpc_factory
        self._session_prefix = session_prefix
        self._on_open = on_open
        self._on_ensure_compact = on_ensure_compact
        self.seq = 0

    def launch_config(self, plan: Plan, session_id: str | None) -> tuple[Any, ...]:
        tools = tuple(plan.servers.get("myai_tools", {}).get("enabled_tools", ()))
        return (self.backend_name, plan.model, plan.mcp_only, tools, session_id)

    def connect_resident(self, *args: Any, **kwargs: Any) -> FakeRpc:
        self.seq += 1
        return self._rpc_factory(f"{self.backend_name}-{self.seq}", **kwargs)

    async def open_session(self, cli: FakeRpc, plan: Plan, previous: str | None) -> str:
        if self._on_open is not None:
            res = self._on_open(cli, plan, previous)
            if asyncio.iscoroutine(res):
                await res
        return previous or f"{self._session_prefix}-{self.seq}"

    async def open_thread(
        self, cli: FakeRpc, plan: Plan, previous: str | None, *, bind_session: Any = None
    ) -> str:
        sid = await self.open_session(cli, plan, previous)
        if not previous and bind_session is not None:
            bind_session(sid)
        return sid

    async def ensure_compact_supported(
        self,
        cli: FakeRpc,
        sid: str,
        *,
        timeout: float = 5.0,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        if self._on_ensure_compact is not None:
            res = self._on_ensure_compact(cli, sid)
            if asyncio.iscoroutine(res):
                await res
        cmds = cli.commands_for(sid)
        if cmds is None:
            cmds = await cli.wait_commands(sid, timeout=timeout, cancel_event=cancel_event)
        if cmds is None or not any(c.get("name") == "compact" for c in cmds):
            raise HubError("COMPACT_UNAVAILABLE", "compact unavailable")


async def test_runner_exclusive_eviction_and_single_process_invariant():
    clock = FakeClock()
    live_counter = [0]
    max_live = [0]
    created: list[FakeRpc] = []
    close_gate = asyncio.Event()
    current_plan = [_make_plan("agy", tools=["fs_read", "fs_write"])]

    def make_rpc(name: str, **kwargs: Any) -> FakeRpc:
        rpc = FakeRpc(
            name=name,
            on_exit=kwargs.get("on_exit"),
            on_commands=kwargs.get("on_commands"),
            close_gate=close_gate if not created else None,
            live_counter=live_counter,
            max_live=max_live,
        )
        created.append(rpc)
        return rpc

    backend = FakeBackend("agy", rpc_factory=make_rpc)
    store = FakeStore({"a1": {"agent_id": "a1", "backend": "agy"}})
    runner = Runner(
        clock=clock,
        backend_factory=lambda _s, _b, _a: backend,
        plan_compiler=lambda _s, _a: current_plan[0],
    )
    key = ("p1", "a1")

    # 1. Warm pool with process #1.
    h1 = await runner.acquire_turn(key, "send", turn_id="t1")
    try:

        async def send1(_b, _p, _pl, boundary):
            boundary["confirmed"] = True
            return "ok1"

        assert await runner.prepare_and_run_turn(key, h1, store, "a1", "ses-1", send1) == "ok1"
    finally:
        await runner.release_op(key, h1)
    assert len(created) == 1 and live_counter[0] == 1 and max_live[0] == 1

    # 2. Start EXCLUSIVE eviction while rpc1.close() blocks on close_gate.
    evict_task = asyncio.create_task(runner.evict_slot(key, kind="evict"))
    await asyncio.wait_for(created[0].close_started.wait(), timeout=1.0)
    assert runner.slot(key).state == "EXCLUSIVE"
    assert runner.active_ops == 1

    # Concurrent send (even interrupt=True) gets 409 AGENT_BUSY; concurrent evict skips.
    with pytest.raises(HubError) as busy1:
        await runner.acquire_turn(key, "send", turn_id="t2", interrupt=False)
    assert busy1.value.code == "AGENT_BUSY"
    with pytest.raises(HubError) as busy2:
        await runner.acquire_turn(key, "send", turn_id="t2", interrupt=True)
    assert busy2.value.code == "AGENT_BUSY"
    assert await runner.evict_slot(key, kind="evict") is False

    # Unblock close -> slot releases back to IDLE, process count returns to 0.
    close_gate.set()
    assert await evict_task is True
    assert runner.slot(key).state == "IDLE"
    assert runner.pooled_processes == 0
    assert live_counter[0] == 0

    # 3. Config change closes old process COMPLETELY before starting replacement (max_live == 1).
    h2 = await runner.acquire_turn(key, "send", turn_id="t2")
    try:
        await runner.prepare_and_run_turn(key, h2, store, "a1", "ses-1", send1)
    finally:
        await runner.release_op(key, h2)
    proc2 = created[1]
    assert runner.pooled_for(key) is not None and runner.pooled_for(key).rpc is proc2

    current_plan[0] = _make_plan("agy", tools=["fs_read"])
    h3 = await runner.acquire_turn(key, "send", turn_id="t3")
    try:
        await runner.prepare_and_run_turn(key, h3, store, "a1", "ses-1", send1)
    finally:
        await runner.release_op(key, h3)
    proc3 = created[2]
    assert proc2.closed and not proc3.closed
    assert max_live[0] == 1  # Never more than 1 live process for the same Agent!

    # 4. By-instance CAS: stale on_exit callback from proc2 MUST NOT clear proc3 from slot.pooled.
    assert proc2.on_exit is not None
    proc2.on_exit(HubError("CLI_EXITED", "stale exit"))
    assert runner.pooled_for(key) is not None and runner.pooled_for(key).rpc is proc3
    # Real on_exit from proc3 enters EXCLUSIVE close ownership, closes proc3, then clears slot.pooled.
    assert proc3.on_exit is not None
    proc3.on_exit(HubError("CLI_EXITED", "real exit"))
    assert runner.slot(key).state == "EXCLUSIVE"
    evict_owner = runner.slot(key).owner
    assert evict_owner is not None
    await asyncio.wait_for(evict_owner.done_event.wait(), timeout=1.0)
    assert proc3.closed
    assert runner.pooled_for(key) is None
    assert runner.slot(key).state == "IDLE"


async def test_runner_r2_1_zero_await_final_verify_and_config_changed():
    clock = FakeClock()
    store = FakeStore({"a1": {"agent_id": "a1", "backend": "agy"}})

    # Case A: permission narrows DURING open_session -> final sync verify catches it, closes old
    # process, rebuilds once, and ONLY sends to the rebuilt process with narrowed permissions.
    plan_ref = [_make_plan("agy", tools=["fs_read", "fs_write"])]
    narrowed_once = [False]
    sent_to: list[tuple[str, list[str]]] = []
    rpcs: list[FakeRpc] = []

    def on_open(_cli, _plan, _prev):
        if not narrowed_once[0]:
            narrowed_once[0] = True
            plan_ref[0] = _make_plan("agy", tools=["fs_read"])

    def make_rpc(name: str, **kwargs: Any) -> FakeRpc:
        r = FakeRpc(name=name, on_exit=kwargs.get("on_exit"), on_commands=kwargs.get("on_commands"))
        rpcs.append(r)
        return r

    backend = FakeBackend("agy", rpc_factory=make_rpc, on_open=on_open)
    runner = Runner(
        clock=clock,
        backend_factory=lambda _s, _b, _a: backend,
        plan_compiler=lambda _s, _a: plan_ref[0],
    )
    key = ("p1", "a1")
    h1 = await runner.acquire_turn(key, "send", turn_id="t1")
    try:

        async def send_turn(_b, pooled, final_plan, boundary):
            sent_to.append((pooled.rpc.name, final_plan.servers["myai_tools"]["enabled_tools"]))
            boundary["confirmed"] = True
            return "ok"

        assert await runner.prepare_and_run_turn(key, h1, store, "a1", "s1", send_turn) == "ok"
    finally:
        await runner.release_op(key, h1)

    assert len(rpcs) == 2
    assert rpcs[0].closed and not rpcs[1].closed
    assert sent_to == [("agy-2", ["fs_read"])]

    # Case B: continuous config change across BOTH attempts -> raises CONFIG_CHANGED, zero sends.
    version = [0]

    def flip_every_open(_cli, _plan, _prev):
        version[0] += 1
        plan_ref[0] = _make_plan("agy", tools=[f"tool-{version[0]}"])

    backend_flip = FakeBackend("agy", rpc_factory=make_rpc, on_open=flip_every_open)
    runner_flip = Runner(
        clock=clock,
        backend_factory=lambda _s, _b, _a: backend_flip,
        plan_compiler=lambda _s, _a: plan_ref[0],
    )
    sent_flip: list[str] = []
    h2 = await runner_flip.acquire_turn(key, "send", turn_id="t2")
    try:
        with pytest.raises(HubError) as exc_cfg:
            await runner_flip.prepare_and_run_turn(
                key,
                h2,
                store,
                "a1",
                "s1",
                lambda _b, p, _pl, _bs: sent_flip.append(p.rpc.name),  # type: ignore[arg-type,return-value]
            )
        assert exc_cfg.value.code == "CONFIG_CHANGED"
    finally:
        await runner_flip.release_op(key, h2)
    assert sent_flip == []
    assert runner_flip.pooled_for(key) is None

    # Case C: AGY structured compact waits commands_ready BEFORE final zero-await verify, so a
    # permission change arriving DURING wait_commands is caught before sending /compact!
    order: list[str] = []
    plan_c = [_make_plan("agy", tools=["fs_read", "fs_write"])]
    changed_in_wait = [False]
    rpcs_c: list[FakeRpc] = []

    def make_rpc_c(name: str, **kwargs: Any) -> FakeRpc:
        r = FakeRpc(name=name, on_exit=kwargs.get("on_exit"), on_commands=kwargs.get("on_commands"))
        r.set_commands("s-c", [{"name": "compact"}])
        rpcs_c.append(r)
        return r

    def on_compact_wait(_cli, _sid):
        order.append("wait_commands")
        if not changed_in_wait[0]:
            changed_in_wait[0] = True
            plan_c[0] = _make_plan("agy", tools=["fs_read"])

    backend_c = FakeBackend("agy", rpc_factory=make_rpc_c, on_ensure_compact=on_compact_wait)
    runner_c = Runner(
        clock=clock,
        backend_factory=lambda _s, _b, _a: backend_c,
        plan_compiler=lambda _s, _a: plan_c[0],
    )
    sent_c: list[list[str]] = []
    h3 = await runner_c.acquire_turn(key, "compact", turn_id="t3")
    try:

        async def send_c(_b, _p, final_plan, boundary):
            order.append("send")
            sent_c.append(final_plan.servers["myai_tools"]["enabled_tools"])
            boundary["confirmed"] = True
            return "compacted"

        assert (
            await runner_c.prepare_and_run_turn(key, h3, store, "a1", "s-c", send_c, compact=True)
            == "compacted"
        )
    finally:
        await runner_c.release_op(key, h3)
    assert order == ["wait_commands", "wait_commands", "send"]
    assert sent_c == [["fs_read"]]

    # Case D: Pre-reservation AGY fast-reject when warm pool commands lack `compact`.
    rpcs_c[-1].set_commands("s-c", [{"name": "plan"}, {"name": "learn"}])
    with pytest.raises(HubError) as fast_exc:
        runner_c.check_compact_fast_reject(key)
    assert fast_exc.value.code == "COMPACT_UNAVAILABLE"


async def test_runner_r2_2_three_cancel_boundaries_and_coalesced_watchdog():
    clock = FakeClock()
    store = FakeStore(
        {
            "a1": {"agent_id": "a1", "backend": "agy"},
            "c1": {"agent_id": "c1", "backend": "codex"},
        }
    )
    force_killed: list[str] = []

    async def fake_force_kill(rpc: FakeRpc) -> None:
        force_killed.append(rpc.name)
        await rpc.close()

    rpcs: list[FakeRpc] = []

    def make_rpc(name: str, **kwargs: Any) -> FakeRpc:
        r = FakeRpc(name=name, on_exit=kwargs.get("on_exit"), on_commands=kwargs.get("on_commands"))
        rpcs.append(r)
        return r

    # --- Boundary 1: PREPARING cancel NEVER force-kills existing healthy pooled process ---
    files_started = asyncio.Event()
    files_gate = asyncio.Event()
    plan_ref = [_make_plan("agy", mcp_only=False)]

    async def slow_files(_plan, _store):
        files_started.set()
        await files_gate.wait()

    backend_agy = FakeBackend("agy", rpc_factory=make_rpc)
    runner = Runner(
        clock=clock,
        cancel_grace_sec=0.05,
        finalize_wait_sec=0.2,
        backend_factory=lambda _s, _b, _a: backend_agy,
        plan_compiler=lambda _s, _a: plan_ref[0],
        files_verifier=slow_files,
        force_killer=fake_force_kill,
    )
    key = ("p1", "a1")

    # Warm a healthy pooled CLI first.
    h0 = await runner.acquire_turn(key, "send", turn_id="t0")
    try:

        async def fast_ok(_b, _p, _pl, boundary):
            boundary["confirmed"] = True
            return "ok"

        await runner.prepare_and_run_turn(key, h0, store, "a1", "s1", fast_ok)
    finally:
        await runner.release_op(key, h0)
    warm_rpc = rpcs[0]
    assert warm_rpc.is_alive and not warm_rpc.closed

    # Next turn blocks in PREPARING during require_files (mcp_only=True).
    plan_ref[0] = _make_plan("agy", mcp_only=True)
    h1 = await runner.acquire_turn(key, "send", turn_id="t1")
    prep_task = asyncio.create_task(
        runner.prepare_and_run_turn(key, h1, store, "a1", "s1", fast_ok)
    )
    await asyncio.wait_for(files_started.wait(), timeout=1.0)
    assert runner.slot(key).state == "PREPARING"

    persisted: list[str | None] = []
    assert await runner.request_cancel(key, persist_cancel=persisted.append) == "t1"
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(prep_task, timeout=1.0)
    await runner.release_op(key, h1)
    assert persisted == ["t1"]
    assert force_killed == []
    assert warm_rpc.is_alive and not warm_rpc.closed  # Healthy idle process NOT force-killed!

    # --- Boundary 2: FINALIZING cancel never persists, never sends native cancel, never kills ---
    plan_ref[0] = _make_plan("agy", mcp_only=False)
    h2 = await runner.acquire_turn(key, "send", turn_id="t2")
    await runner.transition_to_finalizing(key, h2)
    assert runner.slot(key).state == "FINALIZING"

    persisted.clear()
    assert await runner.request_cancel(key, persist_cancel=persisted.append) == "t2"
    assert persisted == []
    assert h2.cancel_task is None
    assert warm_rpc.notify_calls == []
    assert force_killed == []

    # interrupt=True during FINALIZING only waits for done_event and then acquires slot.
    int_task = asyncio.create_task(
        runner.acquire_turn(
            key, "send", turn_id="t3", interrupt=True, persist_cancel=persisted.append
        )
    )
    await asyncio.sleep(0)
    assert not int_task.done()
    assert persisted == []
    await runner.release_op(key, h2)
    h3 = await asyncio.wait_for(int_task, timeout=1.0)
    assert h3.turn_id == "t3"
    await runner.release_op(key, h3)

    # --- Boundary 3: RUNNING coalesced cancel + clean convergence (no force-kill) ---
    send_started = asyncio.Event()
    send_release = asyncio.Event()

    async def running_send(_b, _p, _pl, boundary):
        send_started.set()
        await send_release.wait()
        boundary["confirmed"] = True
        return "cancelled"

    h4 = await runner.acquire_turn(key, "send", turn_id="t4")
    t4_task = asyncio.create_task(
        runner.prepare_and_run_turn(key, h4, store, "a1", "s1", running_send)
    )
    await asyncio.wait_for(send_started.wait(), timeout=1.0)
    assert runner.slot(key).state == "RUNNING"

    persisted.clear()
    # Fire 4 concurrent cancels on the same RUNNING turn -> coalesced into ONE cancel_task & ONE notify.
    results = await asyncio.gather(
        *(runner.request_cancel(key, persist_cancel=persisted.append) for _ in range(4))
    )
    assert results == ["t4", "t4", "t4", "t4"]
    assert persisted == ["t4"]
    assert h4.cancel_task is not None
    send_release.set()
    assert await asyncio.wait_for(t4_task, timeout=1.0) == "cancelled"
    await asyncio.wait_for(h4.cancel_task, timeout=1.0)
    await runner.release_op(key, h4)
    assert len(warm_rpc.notify_calls) == 1
    assert warm_rpc.notify_calls[0][0] == "session/cancel"
    assert warm_rpc.notify_calls[0][2] == 0.05  # Timed notify reuses S1 cancel timeout!
    assert force_killed == []
    assert runner.pooled_for(key) is not None and runner.pooled_for(key).rpc is warm_rpc

    # --- Boundary 3b: Blocked stdin during notify("session/cancel") triggers 5s-equivalent force-kill ---
    warm_rpc.block_notify = True
    stuck_started = asyncio.Event()
    stuck_unblock = asyncio.Event()

    async def stuck_force_kill(rpc: FakeRpc) -> None:
        force_killed.append(rpc.name)
        await rpc.close()
        stuck_unblock.set()

    runner._force_killer = stuck_force_kill

    async def stuck_send(_b, _p, _pl, _boundary):
        stuck_started.set()
        await stuck_unblock.wait()
        raise HubError("CLI_EXITED", "killed")

    h5 = await runner.acquire_turn(key, "send", turn_id="t5")
    t5_task = asyncio.create_task(
        runner.prepare_and_run_turn(key, h5, store, "a1", "s1", stuck_send)
    )
    await asyncio.wait_for(stuck_started.wait(), timeout=1.0)
    await runner.request_cancel(key)
    with pytest.raises(HubError) as exc5:
        await asyncio.wait_for(t5_task, timeout=1.0)
    assert exc5.value.code == "CLI_EXITED"
    await runner.release_op(key, h5)
    assert force_killed == [warm_rpc.name]
    assert runner.pooled_for(key) is None

    # --- By-instance CAS: stale force-kill targeting old owner/cli never kills a newer process ---
    fresh_rpc = FakeRpc(name="fresh-1")
    fresh_pooled = PooledCli("p1", "a1", "agy", fresh_rpc, ("cfg",), "s1", clock())
    runner.slot(key).pooled = fresh_pooled
    h6 = await runner.acquire_turn(key, "send", turn_id="t6")
    h6.state = "RUNNING"
    h6.cli = fresh_pooled
    await runner._force_kill_if_still_running(runner.slot(key), h5, fresh_pooled)
    assert fresh_rpc.is_alive and not fresh_rpc.closed
    await runner.release_op(key, h6)

    # --- Codex native cancel sends turn/interrupt with bounded timeout ---
    codex_key = ("p1", "c1")
    codex_rpc = FakeRpc(name="codex-1")
    codex_pooled = PooledCli("p1", "c1", "codex", codex_rpc, ("cfg",), "thr-1", clock())
    runner.slot(codex_key).pooled = codex_pooled
    hc = await runner.acquire_turn(codex_key, "send", turn_id="tc1")
    hc.state = "RUNNING"
    hc.cli = codex_pooled
    hc.native_turn_id = "nt-1"
    await runner.request_cancel(codex_key)
    await asyncio.sleep(0)
    await runner.transition_to_finalizing(codex_key, hc)
    assert hc.cancel_task is not None
    await asyncio.wait_for(hc.cancel_task, timeout=1.0)
    assert len(codex_rpc.request_calls) == 1
    assert codex_rpc.request_calls[0][0] == "turn/interrupt"
    assert codex_rpc.request_calls[0][1] == {"threadId": "thr-1", "turnId": "nt-1"}
    assert codex_rpc.request_calls[0][2] == 0.05
    await runner.release_op(codex_key, hc)

    # --- interrupt=True exceeding grace+finalize budget raises CANCEL_TIMEOUT ---
    runner_short = Runner(clock=clock, cancel_grace_sec=0.02, finalize_wait_sec=0.03)
    ht = await runner_short.acquire_turn(("p1", "a-to"), "send", turn_id="t-stuck-fin")
    await runner_short.transition_to_finalizing(("p1", "a-to"), ht)
    with pytest.raises(HubError) as to_exc:
        await runner_short.acquire_turn(("p1", "a-to"), "send", turn_id="t-new", interrupt=True)
    assert to_exc.value.code == "CANCEL_TIMEOUT"
    await runner_short.release_op(("p1", "a-to"), ht)


async def test_runner_b1_no_replay_and_b4_unconfirmed_boundary_eviction():
    clock = FakeClock()
    store = FakeStore({"a1": {"agent_id": "a1", "backend": "agy"}})
    rpcs: list[FakeRpc] = []

    def make_rpc(name: str, **kwargs: Any) -> FakeRpc:
        r = FakeRpc(name=name, on_exit=kwargs.get("on_exit"), on_commands=kwargs.get("on_commands"))
        rpcs.append(r)
        return r

    backend = FakeBackend("agy", rpc_factory=make_rpc)
    runner = Runner(
        clock=clock,
        backend_factory=lambda _s, _b, _a: backend,
        plan_compiler=lambda _s, _a: _make_plan("agy"),
    )
    key = ("p1", "a1")

    # 1. B1: CLI exits after side effect with no first packet -> strictly 1 send, NO replay, evicted.
    side_effects = 0

    async def fail_after_side_effect(_b, pooled, _pl, _boundary):
        nonlocal side_effects
        side_effects += 1
        pooled.rpc.is_alive = False
        raise HubError("CLI_EXITED", "crashed mid-turn")

    h1 = await runner.acquire_turn(key, "send", turn_id="t1")
    try:
        with pytest.raises(HubError) as exc1:
            await runner.prepare_and_run_turn(key, h1, store, "a1", "s1", fail_after_side_effect)
        assert exc1.value.code == "CLI_EXITED"
    finally:
        await runner.release_op(key, h1)
    assert side_effects == 1
    assert rpcs[0].closed
    assert runner.pooled_for(key) is None

    # 2. B4: Even if rpc.is_alive stays True, unconfirmed boundary evicts & closes the process.
    h2 = await runner.acquire_turn(key, "send", turn_id="t2")
    try:

        async def unconfirmed_turn(_b, _p, _pl, boundary):
            boundary["confirmed"] = False
            return "ambiguous"

        assert (
            await runner.prepare_and_run_turn(key, h2, store, "a1", "s1", unconfirmed_turn)
            == "ambiguous"
        )
    finally:
        await runner.release_op(key, h2)
    assert rpcs[1].closed
    assert runner.pooled_for(key) is None

    # 3. Confirmed boundary + healthy CLI -> kept warm and reused across consecutive turns.
    h3 = await runner.acquire_turn(key, "send", turn_id="t3")
    try:

        async def clean_turn(_b, _p, _pl, boundary):
            boundary["confirmed"] = True
            return "ok"

        await runner.prepare_and_run_turn(key, h3, store, "a1", "s1", clean_turn)
    finally:
        await runner.release_op(key, h3)
    h4 = await runner.acquire_turn(key, "send", turn_id="t4")
    try:
        await runner.prepare_and_run_turn(key, h4, store, "a1", "s1", clean_turn)
    finally:
        await runner.release_op(key, h4)
    assert len(rpcs) == 3  # Turn 3 and Turn 4 shared rpcs[2].
    assert not rpcs[2].closed


async def test_runner_draining_atomicity_and_cancel_allowed():
    clock = FakeClock()
    runner = Runner(clock=clock, cancel_grace_sec=0.05, finalize_wait_sec=0.2)
    key = ("p1", "a1")

    # 1. Draining blocks new turn and exclusive ops, while allowing cancel.
    runner.start_drain()
    with pytest.raises(HubError) as exc1:
        await runner.acquire_turn(key, "send", turn_id="t1")
    assert exc1.value.code == "SERVICE_DRAINING"
    with pytest.raises(HubError) as exc2:
        await runner.acquire_exclusive(key, "switch")
    assert exc2.value.code == "SERVICE_DRAINING"
    runner.resume_drain()

    # 2. R2-6: interrupt=True waits for old turn, then start_drain() fires before convergence ->
    # atomic re-check inside slot.lock rejects with SERVICE_DRAINING instead of starting new turn.
    h1 = await runner.acquire_turn(key, "send", turn_id="t1")
    h1.state = "RUNNING"
    rpc = FakeRpc(name="r1")
    h1.cli = PooledCli("p1", "a1", "agy", rpc, ("cfg",), "s1", clock())
    runner.slot(key).pooled = h1.cli

    int_task = asyncio.create_task(runner.acquire_turn(key, "send", turn_id="t2", interrupt=True))
    await asyncio.sleep(0)
    assert h1.cancel_event.is_set()
    runner.start_drain()
    # Explicit cancel during drain is still permitted!
    assert await runner.request_cancel(key) == "t1"
    await runner.release_op(key, h1)

    with pytest.raises(HubError) as drain_exc:
        await asyncio.wait_for(int_task, timeout=1.0)
    assert drain_exc.value.code == "SERVICE_DRAINING"
    assert runner.active_ops == 0


async def test_runner_idle_minutes_reaping_and_no_lru_cap():
    assert DEFAULT_IDLE_MINUTES == 5.0
    with pytest.raises(ValueError):
        Runner(idle_minutes=-1)

    # 1. Default 5m idle reaping, NO 24-process / LRU cap (30 agents stay warm until idle >= 300s).
    clock = FakeClock(now=1000.0)
    runner = Runner(clock=clock, idle_minutes=5)
    rpcs: dict[str, FakeRpc] = {}
    for i in range(30):
        aid = f"agt-{i}"
        rpc = FakeRpc(name=aid)
        rpcs[aid] = rpc
        runner.slot(("p1", aid)).pooled = PooledCli(
            "p1", aid, "agy", rpc, ("cfg",), f"s-{i}", 1000.0
        )
    assert runner.pooled_processes == 30

    # At t = 1299s (299s idle < 300s), nothing is reaped.
    clock.advance(299.0)
    assert await runner.reap_idle_once() == 0
    assert runner.pooled_processes == 30

    # Refresh agt-0 at t=1299s, and mark agt-1 as RUNNING; advance +2s -> 28 idle agents reaped!
    runner.pooled_for(("p1", "agt-0")).last_used = clock()  # type: ignore[union-attr]
    h_busy = await runner.acquire_turn(("p1", "agt-1"), "send", turn_id="t-busy")
    clock.advance(2.0)  # t = 1301s: agt-2..29 idle 301s, agt-0 idle 2s, agt-1 busy.
    reaped = await runner.reap_idle_once()
    assert reaped == 28
    assert runner.pooled_processes == 2
    assert not rpcs["agt-0"].closed and not rpcs["agt-1"].closed
    assert all(rpcs[f"agt-{i}"].closed for i in range(2, 30))
    await runner.release_op(("p1", "agt-1"), h_busy)

    # Draining suppresses idle reaping (even when agt-0 expires); evict_all_idle still closes idle ones.
    clock.advance(400.0)
    runner.start_drain()
    assert await runner.reap_idle_once() == 0
    assert runner.pooled_processes == 2
    assert await runner.evict_all_idle() == 2
    assert runner.pooled_processes == 0
    runner.resume_drain()

    # 2. idle_minutes == 0 disables idle reaping forever.
    clock0 = FakeClock(now=0.0)
    runner0 = Runner(clock=clock0, idle_minutes=0)
    r0 = FakeRpc(name="forever")
    runner0.slot(("p1", "a0")).pooled = PooledCli("p1", "a0", "codex", r0, ("cfg",), "s0", 0.0)
    clock0.advance(86400.0)
    assert await runner0.reap_idle_once() == 0
    assert not r0.closed and runner0.pooled_processes == 1

    # 3. Background reaper wakes on interval, reaps expired slot, and stop_reaper() stops promptly.
    clock_bg = FakeClock(now=0.0)
    runner_bg = Runner(clock=clock_bg, idle_minutes=1, reap_interval_sec=0.02)
    r_bg = FakeRpc(name="bg-1")
    runner_bg.slot(("p1", "bg")).pooled = PooledCli("p1", "bg", "agy", r_bg, ("cfg",), "s-bg", 0.0)
    clock_bg.advance(61.0)
    runner_bg.start_reaper()
    try:
        await asyncio.wait_for(r_bg.close_started.wait(), timeout=1.0)
    finally:
        await asyncio.wait_for(runner_bg.stop_reaper(), timeout=1.0)
    assert r_bg.closed and runner_bg.pooled_processes == 0


async def test_runner_no_turn_timeout_and_events_commands_bridge():
    clock = FakeClock(now=0.0)
    bus = EventBus()
    store = FakeStore({"a1": {"agent_id": "a1", "backend": "agy"}})
    rpcs: list[FakeRpc] = []

    def make_rpc(name: str, **kwargs: Any) -> FakeRpc:
        r = FakeRpc(name=name, on_exit=kwargs.get("on_exit"), on_commands=kwargs.get("on_commands"))
        rpcs.append(r)
        return r

    backend = FakeBackend("agy", rpc_factory=make_rpc)
    runner = Runner(
        events=bus,
        clock=clock,
        backend_factory=lambda _s, _b, _a: backend,
        plan_compiler=lambda _s, _a: _make_plan("agy"),
    )
    key = ("p1", "a1")

    # Verify #29: Runner enforces NO turn-level timeout even when fake clock advances > 1800s.
    send_gate = asyncio.Event()
    send_started = asyncio.Event()

    async def long_turn(_b, pooled, _pl, boundary):
        send_started.set()
        await send_gate.wait()
        boundary["confirmed"] = True
        return "done-after-hours"

    h = await runner.acquire_turn(key, "send", turn_id="t-long")
    task = asyncio.create_task(runner.prepare_and_run_turn(key, h, store, "a1", "s1", long_turn))
    await asyncio.wait_for(send_started.wait(), timeout=1.0)

    # Also confirm on_commands callback publishes agent.commands to EventBus for matching session.
    gen = bus.stream(project_key="p1", agent_id="a1")
    try:
        assert "connected" in await anext(gen)
        rpcs[0].set_commands("s1", [{"name": "plan"}])
        frame = await asyncio.wait_for(anext(gen), timeout=1.0)
        assert "event: agent.commands" in frame
    finally:
        await gen.aclose()

    clock.advance(10_000.0)  # Far beyond old 1800s timeout.
    send_gate.set()
    assert await asyncio.wait_for(task, timeout=1.0) == "done-after-hours"
    await runner.release_op(key, h)


def test_sessions_bind_split_finish_rowcount_and_recover_daemon_restart(paths):
    from agent_hub.logic.sessions import Sessions

    store = Sessions(paths)
    try:
        agent = store.create("A", {"backend": "codex"})
        aid = agent["agent_id"]
        sid = agent["active_session_id"]

        # 1. bind_session / bind_turn succeed while running; title updates once.
        with store.write():
            t1 = store.reserve(aid, "  first prompt  ", "send", source="console")
        assert store.bind_session(t1, "thr-1") == (True, True)
        assert store.session(aid, sid)["thread_id"] == "thr-1"
        assert store.session(aid, sid)["title"] == "first prompt"
        assert store.bind_session(t1, "thr-1") == (True, False)
        assert store.bind_turn(t1, "nt-1") is True

        # 2. finish() writes explicit finished_at and returns rowcount (1 then 0).
        exact_ts = "2026-12-13T01:23:45+00:00"
        assert store.finish(t1, "completed", answer="ok", finished_at=exact_ts) == 1
        assert store.finish(t1, "error", finished_at="2026-12-13T09:99:99+00:00") == 0
        row1 = store.turn(aid, t1)
        assert row1["status"] == "completed" and row1["finished_at"] == exact_ts

        # 3. Late bind_session / bind_turn on a finished turn are ignored (R2-5).
        assert store.bind_session(t1, "thr-stale") == (False, False)
        assert store.session(aid, sid)["thread_id"] == "thr-1"
        assert store.bind_turn(t1, "nt-stale") is False
        assert (
            store.db.execute("SELECT native_turn FROM turns WHERE turn_id=?", (t1,)).fetchone()[0]
            == "nt-1"
        )

        # 4. bind_session + bind_turn work cleanly on a second turn (legacy bind() removed in S4).
        assert not hasattr(store, "bind")
        with store.write():
            t2 = store.reserve(aid, "second", "send")
        assert store.bind_session(t2, "thr-2") == (True, False)
        assert store.bind_turn(t2, "nt-2") is True
        assert store.session(aid, sid)["thread_id"] == "thr-2"
        assert (
            store.db.execute("SELECT native_turn FROM turns WHERE turn_id=?", (t2,)).fetchone()[0]
            == "nt-2"
        )

        # 5. recover_daemon_restart clears rewind_pid & marks stranded running turns DAEMON_RESTARTED,
        #    preserving already-streamed partial answer/trace.
        store.progress(t2, answer="partial-ans", trace=[{"tool": "read", "status": "completed"}])
        store.db.execute("UPDATE agents SET rewind_pid=? WHERE agent_id=?", (999999, aid))
        assert store.recover_daemon_restart() == 1
        row2 = store.turn(aid, t2)
        assert row2["status"] == "error"
        assert row2["error"]["code"] == "DAEMON_RESTARTED"
        assert row2["answer"] == "partial-ans"
        assert row2["trace"] == [{"tool": "read", "status": "completed"}]
        assert store.agent(aid)["status"] == "idle"
    finally:
        store.close()


async def test_runner_turn_execution_authoritative_overlay_and_r2_4_order(paths):
    import json

    from agent_hub.logic.backends.base import DeltaOp, Result, TraceSpliceOp
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.workspace import Probe

    clock = FakeClock(now=100.0)
    bus = EventBus()
    store = Sessions(paths)
    try:
        agent = store.create("Codex-A", {"backend": "codex", "deny_write": True})
        aid = agent["agent_id"]
        key = ("proj-1", aid)

        stream = bus.stream(project_key="proj-1", agent_id=aid)
        assert "connected" in await anext(stream)

        mid_turn = asyncio.Event()
        release_turn = asyncio.Event()
        events_order: list[str] = []
        snapshot_calls: list[str] = []

        async def fake_snap(_p):
            snapshot_calls.append("snap")
            return Probe()

        async def fake_compare(_p, _before):
            snapshot_calls.append("compare")
            return ["a.py"], "工作区变更"

        class ExecCodexBackend(FakeBackend):
            async def run_turn(
                self,
                cli,
                tid,
                plan,
                prompt,
                *,
                compact=False,
                seen_turn_ids=None,
                bind_turn=None,
                progress=None,
                on_ops=None,
                before_send=None,
            ):
                if bind_turn is not None:
                    bind_turn("nt-1")
                if on_ops is not None:
                    on_ops(
                        [
                            DeltaOp("live-chunk"),
                            TraceSpliceOp(
                                0, 0, [{"id": "tc1", "tool": "shell", "status": "running"}]
                            ),
                        ]
                    )
                mid_turn.set()
                await release_turn.wait()
                # Return extra final backfill text/trace not yet emitted via on_ops to verify R2-4!
                return Result(
                    "completed",
                    "live-chunk+backfill",
                    [{"id": "tc1", "tool": "shell", "status": "completed"}],
                    {"input_tokens": 5},
                )

        backend = ExecCodexBackend("codex", rpc_factory=lambda name, **kw: FakeRpc(name=name, **kw))
        orig_finish = store.finish

        def spy_finish(*args, **kwargs):
            events_order.append("db_finish")
            return orig_finish(*args, **kwargs)

        store.finish = spy_finish  # type: ignore[method-assign]

        runner = Runner(
            events=bus,
            progress_interval_sec=60.0,  # Keep DB stale during RUNNING to prove memory overlay wins.
            clock=clock,
            now_fn=lambda: "2026-12-13T04:00:00+00:00",
            backend_factory=lambda _s, _b, _a: backend,
            plan_compiler=lambda _s, _a: _make_plan("codex"),
            snapshot_fn=fake_snap,
            compare_fn=fake_compare,
        )

        # Subscribe to publish calls order by checking SSE frames emitted before/after db_finish.
        orig_publish = bus.publish

        def spy_publish(ev_type, payload):
            events_order.append(ev_type)
            return orig_publish(ev_type, payload)

        bus.publish = spy_publish  # type: ignore[method-assign]

        dispatched = await runner.dispatch_turn(
            key, store, aid, "run check", "send", source="console"
        )
        turn_id = dispatched["turn_id"]
        # turn.started + agent.updated MUST already be published before dispatch_turn returns.
        assert events_order[:2] == ["turn.started", "agent.updated"]

        await asyncio.wait_for(mid_turn.wait(), timeout=1.0)

        # DB still has empty answer/trace (throttled), but overlay_messages returns live memory state!
        raw_db = store.turn(aid, turn_id)
        assert raw_db["answer"] == ""
        overlaid, meta = await runner.overlay_messages(
            key, lambda: store.messages(aid, None, turn_id, 10, True)
        )
        assert overlaid["items"][0]["answer"] == "live-chunk"
        assert overlaid["items"][0]["trace"] == [
            {"id": "tc1", "tool": "shell", "status": "running"}
        ]
        assert meta == {"boot_id": bus.boot_id, "sync_seq": bus.seq}

        # Short wait_turn returns running WITHOUT cancelling the background turn.
        still_running = await runner.wait_turn(key, store, aid, turn_id, timeout=0.02)
        assert still_running["status"] == "running" and "prompt" not in still_running

        # Release turn and await completion.
        release_turn.set()
        done = await asyncio.wait_for(
            runner.wait_turn(key, store, aid, turn_id, timeout=2.0), timeout=2.5
        )
        assert done["status"] == "completed"
        assert done["answer"] == "live-chunk+backfill"
        assert done["workspace_changed"] == ["a.py"]
        assert done["workspace_note"] == "工作区变更"
        assert done["finished_at"] == "2026-12-13T04:00:00+00:00"
        assert "prompt" not in done
        assert snapshot_calls == ["snap", "compare"]

        # R2-4 strict ordering: final projection backfill op -> db_finish -> turn.finished -> agent.updated!
        db_idx = events_order.index("db_finish")
        fin_idx = events_order.index("turn.finished")
        assert (
            events_order[db_idx - 1] == "turn.trace"
        )  # Atomic backfill splice+answer BEFORE db_finish!
        assert db_idx < fin_idx
        assert events_order[fin_idx + 1] == "agent.updated"
        assert "session.changed" in events_order

        # Drain SSE stream and confirm atomic backfill frame carried answer="live-chunk+backfill".
        seen_frames = []
        while True:
            raw = await asyncio.wait_for(anext(stream), timeout=1.0)
            ev_name = [ln[7:] for ln in raw.splitlines() if ln.startswith("event: ")][0]
            ev_data = json.loads([ln[6:] for ln in raw.splitlines() if ln.startswith("data: ")][0])
            seen_frames.append((ev_name, ev_data))
            if ev_name == "agent.updated" and ev_data["status"] == "idle":
                break
        await stream.aclose()
        backfill_traces = [
            d
            for n, d in seen_frames
            if n == "turn.trace" and d.get("answer") == "live-chunk+backfill"
        ]
        assert len(backfill_traces) == 1
    finally:
        store.close()


async def test_runner_r3_5_lock_retry_non_lock_immediate_and_single_flight_flush(paths):
    import json
    import sqlite3

    from agent_hub.logic.backends.base import Result
    from agent_hub.logic.sessions import Sessions

    clock = FakeClock(now=500.0)
    bus = EventBus()
    store = Sessions(paths)
    try:
        aid = store.create("AGY-1", {"backend": "agy"})["agent_id"]
        key = ("p1", aid)

        class InstantAgyBackend(FakeBackend):
            async def run_turn(self, cli, sid, prompt, *, boundary_state=None, **kwargs):
                if boundary_state is not None:
                    boundary_state["confirmed"] = True
                return Result("completed", f"ans:{prompt}", [], None)

        backend = InstantAgyBackend("agy", rpc_factory=lambda name, **kw: FakeRpc(name=name, **kw))
        now_ts = ["2026-12-13T05:00:00+00:00"]
        runner = Runner(
            events=bus,
            clock=clock,
            now_fn=lambda: now_ts[0],
            lock_retry_delays=(0.001, 0.001, 0.001, 0.001, 0.001),
            backend_factory=lambda _s, _b, _a: backend,
            plan_compiler=lambda _s, _a: _make_plan("agy"),
        )

        # --- Case A: Transient SQLite lock error retries and succeeds on attempt #3 ---
        real_finish = store.finish
        lock_calls = 0

        def flaky_lock_finish(*args, **kwargs):
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls <= 2:
                raise sqlite3.OperationalError("database is locked")
            return real_finish(*args, **kwargs)

        store.finish = flaky_lock_finish  # type: ignore[method-assign]
        d1 = await runner.dispatch_turn(key, store, aid, "first", "send")
        r1 = await asyncio.wait_for(
            runner.wait_turn(key, store, aid, d1["turn_id"], 2.0), timeout=2.0
        )
        assert lock_calls == 3
        assert r1["status"] == "completed" and r1["answer"] == "ans:first"
        assert runner.pending_finishes == 0

        # --- Case B: Non-lock error fails IMMEDIATELY (0 retries), enters dirty_finish with real finished_at ---
        now_ts[0] = "2026-12-13T05:11:22+00:00"
        disk_calls = 0
        fail_disk = [True]

        def disk_finish(*args, **kwargs):
            nonlocal disk_calls
            disk_calls += 1
            if fail_disk[0]:
                raise sqlite3.OperationalError("database or disk is full")
            return real_finish(*args, **kwargs)

        store.finish = disk_finish  # type: ignore[method-assign]
        stream = bus.stream(project_key="p1", agent_id=aid)
        assert "connected" in await anext(stream)

        d2 = await runner.dispatch_turn(key, store, aid, "second", "send")
        t2 = d2["turn_id"]
        with pytest.raises(HubError) as wait_exc:
            await asyncio.wait_for(runner.wait_turn(key, store, aid, t2, 2.0), timeout=2.0)
        assert wait_exc.value.code == "STORAGE_UNAVAILABLE"
        # Non-lock error MUST NOT spend 5 lock retries: 1 attempt during finalize + 1 attempt inside wait_turn flush!
        assert disk_calls == 2
        assert runner.slot(key).state == "IDLE"  # Never stuck in FINALIZING!
        assert runner.pending_finishes == 1

        # Drain immediate storage_error resync (just like a live SSE client) before compensation runs.
        err_resync = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert "event: resync" in err_resync and '"storage_error"' in err_resync

        # New mutations blocked with 503 STORAGE_UNAVAILABLE while dirty_finish fails.
        with pytest.raises(HubError) as mut_exc:
            await runner.acquire_turn(key, "send", turn_id="t3")
        assert mut_exc.value.code == "STORAGE_UNAVAILABLE"

        # Authoritative overlays still expose terminal answer, real finished_at, and STORAGE_UNAVAILABLE conflict.
        ov_msgs, _ = await runner.overlay_messages(
            key, lambda: store.messages(aid, None, t2, 10, True)
        )
        assert ov_msgs["items"][0]["status"] == "completed"
        assert ov_msgs["items"][0]["answer"] == "ans:second"
        assert ov_msgs["items"][0]["finished_at"] == "2026-12-13T05:11:22+00:00"
        ov_agent = await runner.overlay_agent(key, lambda: store.agent(aid))
        assert ov_agent["conflict"]["code"] == "STORAGE_UNAVAILABLE"
        assert ov_agent["status"] == "idle"

        # Non-lock exponential backoff in reaper: skipped before +30s, retried at +30s -> next +60s -> +120s.
        calls_before_reap = disk_calls
        clock.advance(29.0)
        assert await runner.flush_all_dirty_once(force=False) == 0
        assert disk_calls == calls_before_reap
        clock.advance(2.0)  # >= 30s -> tries once and sets backoff to 60s
        assert await runner.flush_all_dirty_once(force=False) == 0
        assert disk_calls == calls_before_reap + 1
        clock.advance(59.0)
        assert await runner.flush_all_dirty_once(force=False) == 0
        assert disk_calls == calls_before_reap + 1
        clock.advance(2.0)  # >= 60s -> tries again and sets backoff to 120s
        assert await runner.flush_all_dirty_once(force=False) == 0
        assert disk_calls == calls_before_reap + 2

        # Single-flight serial compensation via slot.flush_task: 5 concurrent callers -> 1 DB write!
        fail_disk[0] = False
        now_ts[0] = (
            "2026-12-13T09:59:59+00:00"  # Much later clock; MUST NOT replace real finished_at!
        )
        comp_calls = 0

        def counting_finish(*args, **kwargs):
            nonlocal comp_calls
            comp_calls += 1
            return real_finish(*args, **kwargs)

        store.finish = counting_finish  # type: ignore[method-assign]
        res_flags = await asyncio.gather(
            *(runner.flush_dirty_finish(key, force=True) for _ in range(5))
        )
        assert res_flags == [True, True, True, True, True]
        assert comp_calls == 1  # Strictly single-flight!
        assert runner.pending_finishes == 0

        # DB holds the ORIGINAL real finished_at captured at FINALIZING, not compensation time!
        persisted_t2 = store.turn(aid, t2)
        assert persisted_t2["status"] == "completed"
        assert persisted_t2["answer"] == "ans:second"
        assert persisted_t2["finished_at"] == "2026-12-13T05:11:22+00:00"

        # Read the exact 2 events emitted on compensation: turn.finished + agent.updated(conflict=None).
        comp_ev1 = await asyncio.wait_for(anext(stream), timeout=1.0)
        comp_ev2 = await asyncio.wait_for(anext(stream), timeout=1.0)
        ev1_name = [ln[7:] for ln in comp_ev1.splitlines() if ln.startswith("event: ")][0]
        ev1_data = json.loads(
            [ln[6:] for ln in comp_ev1.splitlines() if ln.startswith("data: ")][0]
        )
        ev2_name = [ln[7:] for ln in comp_ev2.splitlines() if ln.startswith("event: ")][0]
        ev2_data = json.loads(
            [ln[6:] for ln in comp_ev2.splitlines() if ln.startswith("data: ")][0]
        )
        assert ev1_name == "turn.finished"
        assert ev1_data["finished_at"] == "2026-12-13T05:11:22+00:00"
        assert ev2_name == "agent.updated" and ev2_data["conflict"] is None

        # --- Case C: rowcount == 0 during compensation reconciles without forging turn.finished ---
        with store.write():
            t3 = store.reserve(aid, "third", "send")
        real_finish(t3, "cancelled", answer="external", finished_at="2026-12-13T06:00:00+00:00")
        from agent_hub.biz.runner import PendingFinish

        runner.slot(key).dirty_finish = PendingFinish(
            store=store,
            project_key="p1",
            agent_id=aid,
            session_id=store.agent(aid)["active_session_id"],
            turn_id=t3,
            status="completed",
            answer="stale-mem",
            trace=[],
            usage=None,
            error=None,
            workspace_changed=None,
            workspace_note=None,
            finished_at="2026-12-13T06:00:01+00:00",
            is_lock_error=True,
            last_error="locked",
            next_retry_at=0.0,
        )
        store.finish = real_finish  # type: ignore[method-assign]
        assert await runner.flush_dirty_finish(key, force=True) is True
        assert runner.pending_finishes == 0
        # Verify resync emitted (never forged turn.finished); publish a sentinel to prove no turn.finished precedes it.
        reconcile_ev = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert "event: resync" in reconcile_ev and '"storage_error"' in reconcile_ev
        bus.publish("agent.updated", {"project_key": "p1", "agent_id": aid, "status": "idle"})
        sentinel_ev = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert "event: agent.updated" in sentinel_ev
        assert "turn.finished" not in reconcile_ev and "turn.finished" not in sentinel_ev
        await stream.aclose()
    finally:
        store.close()


def test_runner_fault_tolerant_startup_recovery_and_deferred_project(tmp_path):
    import sqlite3

    from agent_hub.logic.common import Paths
    from agent_hub.logic.sessions import Sessions

    data_dir = tmp_path / "state"
    p_ok = tmp_path / "proj_ok"
    p_broken = tmp_path / "proj_broken"
    p_ok2 = tmp_path / "proj_ok2"
    for p in (p_ok, p_broken, p_ok2):
        p.mkdir()

    s_ok = Sessions(Paths(p_ok, data_dir))
    s_broken = Sessions(Paths(p_broken, data_dir))
    s_ok2 = Sessions(Paths(p_ok2, data_dir))
    try:
        aid_ok = s_ok.create("A", {"backend": "agy"})["agent_id"]
        with s_ok.write():
            t_ok = s_ok.reserve(aid_ok, "stranded-1", "send")
        aid_br = s_broken.create("B", {"backend": "codex"})["agent_id"]
        with s_broken.write():
            t_br = s_broken.reserve(aid_br, "stranded-2", "send")

        def fail_load():
            raise sqlite3.DatabaseError("temporarily locked/corrupt")

        runner = Runner()
        recovered = runner.recover_on_startup(
            [
                ("ok", lambda: s_ok),
                ("broken", fail_load),
                ("ok2", lambda: s_ok2),
            ]
        )
        assert recovered == {"ok": 1, "ok2": 0}
        assert runner.recovered_projects == {"ok", "ok2"}
        assert s_ok.turn(aid_ok, t_ok)["error"]["code"] == "DAEMON_RESTARTED"
        # Broken project remains unrecovered until first load succeeds.
        assert s_broken.turn(aid_br, t_br)["status"] == "running"

        # Deferred recovery on first load after project becomes healthy again.
        assert "broken" not in runner.recovered_projects
        assert runner.recover_project("broken", s_broken) == 1
        assert "broken" in runner.recovered_projects
        assert s_broken.turn(aid_br, t_br)["error"]["code"] == "DAEMON_RESTARTED"
    finally:
        s_ok.close()
        s_broken.close()
        s_ok2.close()


async def test_runner_signal_begin_shutdown_and_graceful_teardown(paths):
    from agent_hub.logic.backends.base import DeltaOp
    from agent_hub.logic.sessions import Sessions

    clock = FakeClock(now=100.0)
    bus = EventBus(heartbeat_sec=15.0)
    store = Sessions(paths)
    try:
        aid_run = store.create("Running", {"backend": "agy"})["agent_id"]
        aid_idle = store.create("Idle", {"backend": "codex"})["agent_id"]
        key_run = ("p1", aid_run)
        key_idle = ("p1", aid_idle)

        # Pre-populate an idle pooled CLI on aid_idle.
        idle_rpc = FakeRpc(name="idle-codex")
        runner_rpcs: list[FakeRpc] = []
        turn_started = asyncio.Event()
        turn_killed = asyncio.Event()

        async def fake_kill(rpc: FakeRpc) -> None:
            await rpc.close()
            turn_killed.set()

        class HangingAgyBackend(FakeBackend):
            async def run_turn(
                self, cli, sid, prompt, *, on_ops=None, boundary_state=None, **kwargs
            ):
                if on_ops is not None:
                    on_ops([DeltaOp("partial-before-shutdown")])
                turn_started.set()
                await turn_killed.wait()
                raise HubError("CLI_EXITED", "killed during shutdown")

        def make_rpc(name: str, **kw: Any) -> FakeRpc:
            r = FakeRpc(name=name, **kw)
            runner_rpcs.append(r)
            return r

        runner = Runner(
            events=bus,
            clock=clock,
            cancel_grace_sec=0.05,
            finalize_wait_sec=0.2,
            backend_factory=lambda _s, _b, _a: HangingAgyBackend("agy", rpc_factory=make_rpc),
            plan_compiler=lambda _s, _a: _make_plan("agy"),
            force_killer=fake_kill,
        )
        runner.slot(key_idle).pooled = PooledCli(
            "p1", aid_idle, "codex", idle_rpc, ("cfg",), "thr-i", 100.0
        )

        # Open an active 15s SSE stream AND start a 60s wait_turn + running turn.
        sse = bus.stream(project_key="p1", agent_id=aid_run)
        assert "connected" in await anext(sse)

        async def drain_sse():
            return [chunk async for chunk in sse]

        sse_task = asyncio.create_task(drain_sse())
        dispatched = await runner.dispatch_turn(key_run, store, aid_run, "long task", "send")
        tid = dispatched["turn_id"]
        await asyncio.wait_for(turn_started.wait(), timeout=1.0)
        wait_task = asyncio.create_task(
            runner.wait_turn(key_run, store, aid_run, tid, timeout=60.0)
        )
        await asyncio.sleep(0)

        # 1. Synchronous signal-path trigger: immediately closes SSE streams & wakes long wait_turn!
        runner.begin_shutdown()
        assert runner.draining is True
        await asyncio.wait_for(sse_task, timeout=0.5)
        woken = await asyncio.wait_for(wait_task, timeout=0.5)
        assert woken["status"] == "running" and woken["turn_id"] == tid
        assert bus.subscriber_count == 0

        # 2. Lifespan async shutdown converges running turn -> DAEMON_RESTARTED preserving partial text,
        #    and closes all idle pooled CLIs.
        await asyncio.wait_for(runner.shutdown(grace_sec=0.05), timeout=1.5)
        assert runner.active_ops == 0
        assert runner.pooled_processes == 0
        assert idle_rpc.closed and runner_rpcs[0].closed

        final_row = store.turn(aid_run, tid)
        assert final_row["status"] == "error"
        assert final_row["error"]["code"] == "DAEMON_RESTARTED"
        assert final_row["answer"] == "partial-before-shutdown"
    finally:
        store.close()


# ------------------------------------------------------------------
# R1 review regressions: real Runner -> Rpc -> fake CLI subprocess -> SQLite chain
# ------------------------------------------------------------------

_REAL_CLI_STUB = r"""
import json, os, sys, time
from pathlib import Path

root = Path(os.environ["HUB_GATE_DIR"])
mode = os.environ.get("HUB_CLI_MODE", "normal")
is_agy = Path(sys.argv[0]).name == "agy"


active_sid = f"s-{os.getpid()}"
active_tid = f"h-{os.getpid()}"


def emit(obj):
    print(json.dumps(obj), flush=True)


def upd(u):
    emit({"method": "session/update", "params": {"sessionId": active_sid, "update": u}})


def notice(name, turn_id, **kw):
    emit({"method": name, "params": {"threadId": active_tid, "turn": {"id": turn_id, **kw}}})


def gate(name):
    (root / name).touch()
    end = time.monotonic() + 8.0
    while not (root / f"{name}-ok").exists() and time.monotonic() < end:
        time.sleep(0.002)


def note(line):
    with (root / "cli.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


if is_agy:
    tag = "custom" if "--agent" in sys.argv else "all"
else:
    auth_file = Path(os.environ["CODEX_HOME"]) / "auth.json"
    tag = auth_file.read_text(encoding="utf-8").strip() if auth_file.is_file() else "none"

turn_num = 0
for raw in sys.stdin:
    req = json.loads(raw)
    method = req["method"]
    params = req.get("params") or {}
    note(f"{method} {tag}")

    def reply(res):
        emit({"id": req["id"], "result": res})

    if method == "initialize":
        reply({"agentCapabilities": {}})
    elif method == "session/set_model":
        reply({})
    elif method in ("session/new", "session/resume"):
        if method == "session/resume" and params.get("sessionId"):
            active_sid = params["sessionId"]
        reply({"sessionId": active_sid})
        upd(
            {
                "sessionUpdate": "available_commands_update",
                "availableCommands": [{"name": "compact"}],
            }
        )
    elif method in ("thread/start", "thread/resume"):
        if method == "thread/resume" and params.get("threadId"):
            active_tid = params["threadId"]
        if mode == "auth" and method == "thread/start":
            gate("open")
        sb = "workspaceWrite" if params.get("sandbox") == "workspace-write" else "readOnly"
        reply({"thread": {"id": active_tid}, "sandbox": {"type": sb}})
    elif method == "session/prompt":
        turn_num += 1
        prompt_text = params["prompt"][0]["text"]
        if prompt_text == "/compact" and mode == "empty_compact":
            reply({})
            continue
        upd({"sessionUpdate": "agent_message_chunk", "content": {"text": "A😀"}})
        upd({"sessionUpdate": "tool_call", "toolCallId": "tc1", "title": "t", "rawInput": 0})
        upd({"sessionUpdate": "agent_message_chunk", "content": {"text": "B"}})
        upd(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc1",
                "status": "completed",
                "rawOutput": False,
            }
        )
        if mode == "hang":
            continue
        if mode == "block_stdin":
            (root / "blocked").touch()
            time.sleep(30)
            continue
        if mode == "after":
            print(
                json.dumps({"id": req["id"], "result": {"stopReason": "end_turn"}}) + "\ninvalid",
                flush=True,
            )
            continue
        reply({"stopReason": "end_turn"})
        if mode == "badidle" and turn_num == 1:
            gate("idle")
            print("invalid", flush=True)
    elif method == "turn/start":
        turn_num += 1
        tid = f"t{turn_num}"
        if mode == "preid":
            gate("bind")
        reply({"turn": {"id": tid}})
        notice("turn/started", tid)
        emit(
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": active_tid, "turnId": tid, "itemId": "m1", "delta": "A"},
            }
        )
        if mode in ("preid", "hang"):
            continue
        if mode == "hold":
            gate("finish")
        completed_msg = {
            "method": "turn/completed",
            "params": {
                "threadId": active_tid,
                "turn": {
                    "id": tid,
                    "status": "completed",
                    "items": [
                        {
                            "type": "agentMessage",
                            "id": "m1",
                            "phase": "final_answer",
                            "text": "A😀B",
                        }
                    ],
                },
            },
        }
        if mode == "after":
            print(json.dumps(completed_msg) + "\ninvalid", flush=True)
        else:
            emit(completed_msg)
    elif method == "turn/interrupt":
        reply({})
        notice("turn/completed", params["turnId"], status="interrupted", items=[])
    elif method == "session/cancel":
        if mode != "hang":
            pass

if mode in ("tail", "after"):
    gate("close")
"""


async def _wait_until(predicate, *, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.002)


def _install_fake_cli(bin_dir, backend_name: str) -> None:
    import sys

    exe = bin_dir / backend_name
    exe.write_text(f"#!{sys.executable} -B\n{_REAL_CLI_STUB}", encoding="utf-8")
    exe.chmod(0o700)


async def test_runner_real_chain_r2_1_agy_zero_window_and_codex_auth_version(
    paths, tmp_path, monkeypatch
):
    from agent_hub.logic.backends.codex import Codex
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.tool_policy import Permissions, Settings

    # --- Blocker #1: AGY final verify, request registration, and stdin write share ONE loop step ---
    bin_agy = tmp_path / "bin_agy"
    gate_agy = tmp_path / "gate_agy"
    bin_agy.mkdir()
    gate_agy.mkdir()
    _install_fake_cli(bin_agy, "agy")
    monkeypatch.setenv("PATH", f"{bin_agy}:{os.environ['PATH']}")
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_agy))
    monkeypatch.setenv("HUB_CLI_MODE", "normal")

    store = Sessions(paths)
    runner = Runner(EventBus())
    try:
        aid = store.create(
            "AGY", {"backend": "agy", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key = ("p1", aid)
        d1 = await runner.dispatch_turn(key, store, aid, "warm", "send")
        r1 = await asyncio.wait_for(runner.wait_turn(key, store, aid, d1["turn_id"], 3.0), 3.5)
        assert r1["status"] == "completed" and r1["answer"] == "A😀B"

        cli = runner.pooled_for(key).rpc  # type: ignore[union-attr]
        prev_seq = cli._seq
        d2 = await runner.dispatch_turn(key, store, aid, "second", "send")
        h2 = runner.slot(key).owner
        assert h2 is not None
        await asyncio.sleep(0)
        # Immediately upon entering RUNNING, session/prompt MUST already be registered & written!
        assert h2.state == "RUNNING"
        assert cli._seq > prev_seq
        assert cli._active_sink is not None

        # Permission narrowing after send only affects the next turn; active turn finishes cleanly.
        store.configure(Settings(permissions=Permissions(builtins={"agy": []})))
        assert await runner.evict_all_idle() == 0
        await asyncio.wait_for(h2.done_event.wait(), 3.0)
        assert store.turn(aid, d2["turn_id"])["status"] == "completed"

        d3 = await runner.dispatch_turn(key, store, aid, "third", "send")
        r3 = await asyncio.wait_for(runner.wait_turn(key, store, aid, d3["turn_id"], 3.0), 3.5)
        assert r3["status"] == "completed"
        assert (gate_agy / "cli.log").read_text(encoding="utf-8").splitlines()[-1] == (
            "session/prompt custom"
        )
    finally:
        await runner.shutdown(grace_sec=0.2)
        store.close()

    # --- Blocker #2: Codex login source change during thread/start triggers rebuild before turn/start ---
    bin_codex = tmp_path / "bin_codex"
    gate_codex = tmp_path / "gate_codex"
    codex_home = tmp_path / "codex_src"
    bin_codex.mkdir()
    gate_codex.mkdir()
    codex_home.mkdir()
    _install_fake_cli(bin_codex, "codex")
    source_auth = codex_home / "auth.json"
    source_auth.write_text("A", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bin_codex}:{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_codex))
    monkeypatch.setenv("HUB_CLI_MODE", "auth")

    store_c = Sessions(paths)
    runner_c = Runner(EventBus())
    try:
        aid_c = store_c.create(
            "Codex", {"backend": "codex", "profile": {"name": "c"}, "deny_write": False}
        )["agent_id"]
        key_c = ("p1", aid_c)
        d1 = await runner_c.dispatch_turn(key_c, store_c, aid_c, "first", "send")
        h1 = runner_c.slot(key_c).owner
        assert h1 is not None
        await _wait_until((gate_codex / "open").exists)
        # Rotate login source while thread/start is in flight.
        source_auth.rename(codex_home / "stale.json")
        source_auth.write_text("B", encoding="utf-8")
        (gate_codex / "open-ok").touch()
        await asyncio.wait_for(h1.done_event.wait(), 3.0)
        assert store_c.turn(aid_c, d1["turn_id"])["status"] == "completed"

        lines = (gate_codex / "cli.log").read_text(encoding="utf-8").splitlines()
        assert "turn/start A" not in lines
        assert "turn/start B" in lines
        assert (
            runner_c.pooled_for(key_c).launch_config[1]  # type: ignore[union-attr]
            == Codex(store_c.paths, aid_c).auth_version()
        )
        assert (store_c.paths.directory / "codex" / "auth.json").read_text(encoding="utf-8") == "B"
    finally:
        (gate_codex / "open-ok").touch()
        await runner_c.shutdown(grace_sec=0.2)
        store_c.close()


async def test_runner_real_chain_process_close_ownership_and_idle_protocol_error(
    paths, tmp_path, monkeypatch
):
    from contextlib import suppress

    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "bin_close"
    gate_dir = tmp_path / "gate_close"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _install_fake_cli(bin_dir, "agy")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_dir))

    # --- Case A: Idle CLI emits invalid JSON -> EXCLUSIVE close ownership terminates living child ---
    monkeypatch.setenv("HUB_CLI_MODE", "badidle")
    store = Sessions(paths)
    runner = Runner(EventBus())
    older = None
    try:
        aid = store.create(
            "BadIdle", {"backend": "agy", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key = ("p1", aid)
        d1 = await runner.dispatch_turn(key, store, aid, "hi", "send")
        r1 = await asyncio.wait_for(runner.wait_turn(key, store, aid, d1["turn_id"], 3.0), 3.5)
        assert r1["status"] == "completed"
        older = runner.pooled_for(key).rpc  # type: ignore[union-attr]

        (gate_dir / "idle-ok").touch()
        await _wait_until(lambda: older._fatal is not None)
        # Wait for the EXCLUSIVE close owner to confirm process exit and release slot cleanly.
        await _wait_until(lambda: runner.slot(key).state == "IDLE")
        assert older.proc.returncode is not None
        assert runner.pooled_processes == 0

        # Subsequent turn spawns a clean replacement with no surviving old CLI.
        monkeypatch.setenv("HUB_CLI_MODE", "normal")
        d2 = await runner.dispatch_turn(key, store, aid, "after", "send")
        r2 = await asyncio.wait_for(runner.wait_turn(key, store, aid, d2["turn_id"], 3.0), 3.5)
        assert r2["status"] == "completed"
        newer = runner.pooled_for(key).rpc  # type: ignore[union-attr]
        assert older.proc.returncode is not None and newer.proc.returncode is None
    finally:
        (gate_dir / "idle-ok").touch()
        await runner.shutdown(grace_sec=0.2)
        if older is not None and older.proc.returncode is None:
            await older.close()
        store.close()

    # --- Case B: Cancelling evict_slot mid-close MUST NOT release slot before child exits ---
    gate_tail = tmp_path / "gate_tail"
    gate_tail.mkdir()
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_tail))
    monkeypatch.setenv("HUB_CLI_MODE", "tail")
    store2 = Sessions(paths)
    runner2 = Runner(EventBus())
    older2 = None
    try:
        aid2 = store2.create(
            "Tail", {"backend": "agy", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key2 = ("p1", aid2)
        d1 = await runner2.dispatch_turn(key2, store2, aid2, "hi", "send")
        r1 = await asyncio.wait_for(runner2.wait_turn(key2, store2, aid2, d1["turn_id"], 3.0), 3.5)
        assert r1["status"] == "completed"
        older2 = runner2.pooled_for(key2).rpc  # type: ignore[union-attr]

        evict_job = asyncio.create_task(runner2.evict_slot(key2))
        await _wait_until((gate_tail / "close").exists)
        assert runner2.slot(key2).state == "EXCLUSIVE"
        evict_job.cancel()
        with suppress(asyncio.CancelledError):
            await evict_job

        # Even after caller cancellation, slot stays EXCLUSIVE and rejects concurrent dispatch.
        assert runner2.slot(key2).state == "EXCLUSIVE"
        assert runner2.pooled_processes == 1
        assert older2.proc.returncode is None
        with pytest.raises(HubError) as busy_exc:
            await runner2.acquire_turn(key2, "send", turn_id="t-race", interrupt=True)
        assert busy_exc.value.code == "AGENT_BUSY"

        (gate_tail / "close-ok").touch()
        await _wait_until(lambda: runner2.slot(key2).state == "IDLE")
        assert older2.proc.returncode is not None
        assert runner2.pooled_processes == 0
    finally:
        (gate_tail / "close-ok").touch()
        await runner2.shutdown(grace_sec=0.2)
        if older2 is not None and older2.proc.returncode is None:
            await older2.close()
        store2.close()


async def test_runner_real_chain_concurrent_interrupt_and_codex_preid_cancel(
    paths, tmp_path, monkeypatch
):
    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "bin_int"
    gate_dir = tmp_path / "gate_int"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _install_fake_cli(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_dir))

    # --- Blocker #4: Two concurrent interrupt=True callers only cancel the original owner ---
    monkeypatch.setenv("HUB_CLI_MODE", "hang")
    store = Sessions(paths)
    runner = Runner(EventBus(), cancel_grace_sec=0.4)
    try:
        aid = store.create(
            "CodexInt", {"backend": "codex", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key = ("p1", aid)
        d0 = await runner.dispatch_turn(key, store, aid, "first", "send")
        h0 = runner.slot(key).owner
        assert h0 is not None
        await _wait_until(lambda: bool(h0.live_turn and h0.live_turn.answer))

        accepted: list[tuple[OpHandle, str]] = []
        rejected: list[str] = []

        async def contender(label: str) -> None:
            try:
                job = await runner.dispatch_turn(key, store, aid, label, "send", interrupt=True)
                owner = runner.slot(key).owner
                assert owner is not None
                accepted.append((owner, job["turn_id"]))
            except HubError as exc:
                rejected.append(exc.code)

        await asyncio.gather(contender("a"), contender("b"))
        assert len(accepted) == 1
        assert rejected == ["AGENT_BUSY"]
        assert store.turn(aid, d0["turn_id"])["status"] == "cancelled"
        winner_handle, winner_tid = accepted[0]
        assert not winner_handle.cancel_event.is_set()
        assert store.turn(aid, winner_tid)["status"] == "running"
    finally:
        await runner.shutdown(grace_sec=0.2)
        store.close()

    # --- Blocker #5: Codex cancel before native_turn_id binds sends turn/interrupt once it arrives ---
    gate_pre = tmp_path / "gate_preid"
    gate_pre.mkdir()
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_pre))
    monkeypatch.setenv("HUB_CLI_MODE", "preid")
    store2 = Sessions(paths)
    runner2 = Runner(EventBus(), cancel_grace_sec=0.5)
    try:
        aid2 = store2.create(
            "PreId", {"backend": "codex", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key2 = ("p1", aid2)
        d1 = await runner2.dispatch_turn(key2, store2, aid2, "slow-bind", "send")
        h1 = runner2.slot(key2).owner
        assert h1 is not None
        await _wait_until((gate_pre / "bind").exists)
        assert h1.native_turn_id is None

        await runner2.request_cancel(key2, persist_cancel=lambda cur: store2.cancel(aid2, cur))
        (gate_pre / "bind-ok").touch()
        await asyncio.wait_for(h1.done_event.wait(), 2.0)

        row = store2.turn(aid2, d1["turn_id"])
        assert row["status"] == "cancelled"
        assert row["answer"] == "A"
        assert h1.cli is not None and h1.cli.rpc.proc.returncode is None  # Healthy CLI kept alive!
        log_lines = (gate_pre / "cli.log").read_text(encoding="utf-8").splitlines()
        assert sum(1 for ln in log_lines if ln.startswith("turn/interrupt ")) == 1
    finally:
        (gate_pre / "bind-ok").touch()
        await runner2.shutdown(grace_sec=0.2)
        store2.close()


async def test_runner_real_chain_sqlite_lock_nonblocking_and_readonly_cancel(
    paths, tmp_path, monkeypatch
):
    import sqlite3
    import time

    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "bin_sql"
    gate_dir = tmp_path / "gate_sql"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _install_fake_cli(bin_dir, "codex")
    _install_fake_cli(bin_dir, "agy")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_dir))

    # --- Case 6a: External SQLite write lock never stalls event loop; overlays stay consistent ---
    monkeypatch.setenv("HUB_CLI_MODE", "hold")
    store = Sessions(paths)
    runner = Runner(EventBus())
    try:
        aid = store.create(
            "SqlLock", {"backend": "codex", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key = ("p1", aid)
        d1 = await runner.dispatch_turn(key, store, aid, "go", "send")
        h1 = runner.slot(key).owner
        assert h1 is not None
        await _wait_until(
            lambda: (gate_dir / "finish").exists() and bool(h1.live_turn and h1.live_turn.answer)
        )

        ext_db = sqlite3.connect(store.paths.directory / "hub.db", isolation_level=None)
        try:
            ext_db.execute("BEGIN IMMEDIATE")
            loop = asyncio.get_running_loop()
            t0 = time.monotonic()
            sentinel: asyncio.Future[float] = loop.create_future()
            loop.call_later(0.02, lambda: sentinel.set_result(time.monotonic() - t0))
            (gate_dir / "finish-ok").touch()
            delay = await asyncio.wait_for(sentinel, 1.0)
            assert delay < 0.15  # Never blocked for 5s!
            msgs_ov, _ = runner.overlay_messages_sync(
                key, store.messages(aid, None, d1["turn_id"], 1, True)
            )
            agent_ov = runner.overlay_agent_sync(key, store.agent(aid))
            assert h1.state == "FINALIZING"
            assert msgs_ov["items"][0]["status"] == "running"
            assert agent_ov["status"] == "running"
            assert store.turn(aid, d1["turn_id"])["status"] == "running"
        finally:
            ext_db.rollback()
            ext_db.close()

        await asyncio.wait_for(h1.done_event.wait(), 2.0)
        assert store.turn(aid, d1["turn_id"])["status"] == "completed"
    finally:
        (gate_dir / "finish-ok").touch()
        await runner.shutdown(grace_sec=0.2)
        store.close()

    # --- Case 6b: Readonly DB error on persist_cancel never blocks cancel convergence ---
    monkeypatch.setenv("HUB_CLI_MODE", "hang")
    store2 = Sessions(paths)
    runner2 = Runner(EventBus(), cancel_grace_sec=0.08)
    try:
        aid2 = store2.create(
            "ReadOnly", {"backend": "agy", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key2 = ("p1", aid2)
        d2 = await runner2.dispatch_turn(key2, store2, aid2, "hang", "send")
        h2 = runner2.slot(key2).owner
        assert h2 is not None
        await _wait_until(lambda: bool(h2.live_turn and h2.live_turn.answer))
        try:
            store2.db.execute("PRAGMA query_only=ON")
            with pytest.raises(HubError) as exc:
                await runner2.dispatch_turn(key2, store2, aid2, "takeover", "send", interrupt=True)
            assert exc.value.code == "STORAGE_UNAVAILABLE"
            assert h2.cancel_event.is_set()
            assert h2.cancel_task is not None
            assert h2.done_event.is_set()
            assert runner2.pending_finishes == 1
        finally:
            store2.db.execute("PRAGMA query_only=OFF")
        assert await runner2.flush_dirty_finish(key2, force=True) is True
        assert store2.turn(aid2, d2["turn_id"])["status"] == "cancelled"
    finally:
        await runner2.shutdown(grace_sec=0.2)
        store2.close()


async def test_runner_real_chain_shutdown_order_and_resume_drain_blocked(
    paths, tmp_path, monkeypatch
):
    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "bin_shut"
    gate_dir = tmp_path / "gate_shut"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _install_fake_cli(bin_dir, "agy")
    _install_fake_cli(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_dir))
    monkeypatch.setenv("HUB_CLI_MODE", "tail")

    store = Sessions(paths)
    runner = Runner(EventBus(), reap_interval_sec=0.005, idle_minutes=0.00001)
    try:
        a1 = store.create(
            "SlowReap", {"backend": "agy", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        k1 = ("p1", a1)
        d1 = await runner.dispatch_turn(k1, store, a1, "warm", "send")
        assert (await asyncio.wait_for(runner.wait_turn(k1, store, a1, d1["turn_id"], 3.0), 3.5))[
            "status"
        ] == "completed"

        monkeypatch.setenv("HUB_CLI_MODE", "hang")
        a2 = store.create(
            "Active", {"backend": "codex", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        k2 = ("p1", a2)
        d2 = await runner.dispatch_turn(k2, store, a2, "active", "send")
        h2 = runner.slot(k2).owner
        assert h2 is not None
        await _wait_until(lambda: bool(h2.live_turn and h2.live_turn.answer))

        runner.start_reaper()
        await _wait_until((gate_dir / "close").exists)
        assert runner.slot(k1).state == "EXCLUSIVE"

        runner.begin_shutdown()
        # resume_drain() MUST be forbidden after begin_shutdown()!
        with pytest.raises(HubError) as res_exc:
            runner.resume_drain()
        assert res_exc.value.code == "SERVICE_DRAINING"
        assert runner.draining is True

        shut_task = asyncio.create_task(runner.shutdown(grace_sec=0.2))
        # Active turn MUST receive cancel immediately even while reaper is blocked closing a1!
        await asyncio.wait_for(h2.cancel_event.wait(), timeout=0.15)
        await asyncio.wait_for(h2.done_event.wait(), timeout=0.5)
        assert store.turn(a2, d2["turn_id"])["error"]["code"] == "DAEMON_RESTARTED"
        assert runner.slot(k1).state == "EXCLUSIVE"  # Reaper still waiting on gate!

        (gate_dir / "close-ok").touch()
        await asyncio.wait_for(shut_task, timeout=2.0)
        assert runner.active_ops == 0
        assert runner.pooled_processes == 0
    finally:
        (gate_dir / "close-ok").touch()
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_runner_real_chain_agy_compact_empty_ack_and_nonblocking_fixes(
    paths, tmp_path, monkeypatch
):
    import json

    from agent_hub.biz.runner import PendingFinish
    from agent_hub.biz.service import Service
    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "bin_nb"
    gate_dir = tmp_path / "gate_nb"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _install_fake_cli(bin_dir, "agy")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_dir))

    # --- Blocker #8: AGY structured compact empty {} ack fails with PROTOCOL_ERROR ---
    monkeypatch.setenv("HUB_CLI_MODE", "empty_compact")
    bus = EventBus()
    store = Sessions(paths)
    runner = Runner(bus)
    svc = Service(store, runner=runner, events=bus)
    try:
        created = await svc.agent_create("agy", name="ModelAgent", model="chosen-model")
        aid = created["agent_id"]
        key = (store.paths.key, aid)

        stream = bus.stream(project_key=store.paths.key, agent_id=aid)
        assert "connected" in await anext(stream)

        d1 = await runner.dispatch_turn(key, store, aid, "hi", "send")
        r1 = await asyncio.wait_for(runner.wait_turn(key, store, aid, d1["turn_id"], 3.0), 3.5)
        assert r1["status"] == "completed"

        seen: list[tuple[str, dict]] = []
        while True:
            raw = await asyncio.wait_for(anext(stream), 1.0)
            ev_name = raw.split("event: ")[1].splitlines()[0]
            ev_data = json.loads(raw.split("data: ")[1])
            seen.append((ev_name, ev_data))
            if ev_name == "agent.updated" and ev_data["status"] == "idle":
                break
        await stream.aclose()

        # Non-blocking #1: agent.updated carries resolved model AND early agent.commands is published.
        updated_models = [d.get("model") for n, d in seen if n == "agent.updated"]
        assert updated_models and all(m == "chosen-model" for m in updated_models)
        assert any(n == "agent.commands" for n, _ in seen)

        # Blocker #8: structured compact with empty {} ack -> PROTOCOL_ERROR, no fake success note.
        d2 = await runner.dispatch_turn(key, store, aid, "/compact", "compact")
        r2 = await asyncio.wait_for(runner.wait_turn(key, store, aid, d2["turn_id"], 3.0), 3.5)
        assert r2["status"] == "error"
        assert r2["error"]["code"] == "PROTOCOL_ERROR"
        assert r2["answer"] == ""
    finally:
        await runner.shutdown(grace_sec=0.2)
        store.close()

    # --- Non-blocking #2: finished_at captured BEFORE waiting on abnormal CLI close (§5.5) ---
    gate_after = tmp_path / "gate_after"
    gate_after.mkdir()
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_after))
    monkeypatch.setenv("HUB_CLI_MODE", "after")
    phase = ["before_close"]
    calls: list[str] = []

    def fake_now() -> str:
        calls.append(phase[0])
        return phase[0]

    store2 = Sessions(paths)
    runner2 = Runner(EventBus(), now_fn=fake_now)
    try:
        aid2 = store2.create(
            "AfterClose", {"backend": "agy", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key2 = ("p1", aid2)
        d1 = await runner2.dispatch_turn(key2, store2, aid2, "hi", "send")
        h1 = runner2.slot(key2).owner
        assert h1 is not None
        await _wait_until((gate_after / "close").exists)
        assert h1.state == "FINALIZING"
        assert len(calls) == 1
        phase[0] = "after_close"
        (gate_after / "close-ok").touch()
        await asyncio.wait_for(h1.done_event.wait(), 2.0)
        row = store2.turn(aid2, d1["turn_id"])
        assert row["status"] == "completed"
        assert row["finished_at"] == "before_close"

        # --- Non-blocking #3: cancelling one waiter on shared slot.flush_task never cancels peer ---
        with store2.write():
            t_dirty = store2.reserve(aid2, "dirty", "send")
        runner2.slot(key2).dirty_finish = PendingFinish(
            store=store2,
            project_key="p1",
            agent_id=aid2,
            session_id=store2.agent(aid2)["active_session_id"],
            turn_id=t_dirty,
            status="completed",
            answer="shielded",
            trace=[],
            usage=None,
            error=None,
            workspace_changed=None,
            workspace_note=None,
            finished_at="2026-12-13T08:00:00+00:00",
            is_lock_error=True,
            last_error="locked",
            next_retry_at=0.0,
        )
        flush_started = asyncio.Event()
        flush_release = asyncio.Event()
        orig_flush_dirty = runner2._run_flush_dirty

        async def gated_flush_dirty(*args, **kwargs):
            flush_started.set()
            await flush_release.wait()
            return await orig_flush_dirty(*args, **kwargs)

        runner2._run_flush_dirty = gated_flush_dirty  # type: ignore[method-assign]
        w1 = asyncio.create_task(runner2.flush_dirty_finish(key2, force=True))
        w2 = asyncio.create_task(runner2.flush_dirty_finish(key2, force=True))
        await asyncio.wait_for(flush_started.wait(), timeout=1.0)
        await asyncio.sleep(0)
        w1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w1
        flush_release.set()
        assert await asyncio.wait_for(w2, timeout=1.0) is True
        assert store2.turn(aid2, t_dirty)["status"] == "completed"
        assert store2.turn(aid2, t_dirty)["answer"] == "shielded"
    finally:
        (gate_after / "close-ok").touch()
        await runner2.shutdown(grace_sec=0.2)
        store2.close()


async def test_runner_real_chain_late_cancel_during_close_and_default_3s_notify_cap(
    paths, tmp_path, monkeypatch
):
    """M1 non-blocking: real CLI close + late cancel keeps completed; default cancel notify <= 3s."""
    import time

    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "bin_m1"
    bin_dir.mkdir()
    _install_fake_cli(bin_dir, "agy")
    _install_fake_cli(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    # --- Part A: Late cancel during real Rpc.close() keeps completed for BOTH AGY and Codex ---
    for backend in ("agy", "codex"):
        gate_dir = tmp_path / f"gate_late_{backend}"
        gate_dir.mkdir()
        monkeypatch.setenv("HUB_GATE_DIR", str(gate_dir))
        monkeypatch.setenv("HUB_CLI_MODE", "after")

        store = Sessions(paths)
        runner = Runner(EventBus())
        try:
            aid = store.create(
                f"Late-{backend}",
                {"backend": backend, "profile": {"name": "p"}, "deny_write": False},
            )["agent_id"]
            key = ("p1", aid)
            d1 = await runner.dispatch_turn(key, store, aid, "hi", "send")
            h1 = runner.slot(key).owner
            assert h1 is not None
            await _wait_until((gate_dir / "close").exists)
            assert runner.slot(key).owner is h1
            assert runner.slot(key).state == "FINALIZING"
            assert h1.cli is not None and h1.cli.rpc.proc.returncode is None

            persisted: list[str | None] = []
            cancelled = await runner.request_cancel(
                key,
                persist_cancel=lambda tid, p=persisted, s=store, a=aid: (
                    p.append(tid),
                    s.cancel(a, tid),
                ),
            )
            assert cancelled == d1["turn_id"]
            assert persisted == []
            assert h1.cancel_task is None
            assert not h1.cancel_event.is_set()

            (gate_dir / "close-ok").touch()
            await asyncio.wait_for(h1.done_event.wait(), timeout=3.0)
            await _wait_until(lambda r=runner, k=key: r.slot(k).state == "IDLE")

            row = store.turn(aid, d1["turn_id"])
            assert row["status"] == "completed"
            assert row["answer"] == "A😀B"
            assert row["error"] is None
            assert h1.cli.rpc.proc.returncode is not None
            assert runner.pooled_processes == 0
            log_lines = (gate_dir / "cli.log").read_text(encoding="utf-8").splitlines()
            assert not any(
                ln.startswith(("session/cancel ", "turn/interrupt ")) for ln in log_lines
            )
        finally:
            (gate_dir / "close-ok").touch()
            await runner.shutdown(grace_sec=0.2)
            store.close()

    # --- Part B: Default Runner() (cancel_grace_sec=5.0) caps AGY notify & Codex interrupt at 3.0s ---
    gate_blk = tmp_path / "gate_blk_3s"
    gate_blk.mkdir()
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_blk))
    monkeypatch.setenv("HUB_CLI_MODE", "block_stdin")

    store_blk = Sessions(paths)
    runner_blk = Runner(EventBus())  # Default CANCEL_GRACE_SEC == 5.0!
    assert runner_blk._cancel_grace_sec == 5.0
    try:
        aid = store_blk.create(
            "Block3s", {"backend": "agy", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key = ("p1", aid)
        d1 = await runner_blk.dispatch_turn(key, store_blk, aid, "hi", "send")
        h1 = runner_blk.slot(key).owner
        assert h1 is not None
        await _wait_until(
            lambda: (
                (gate_blk / "blocked").exists()
                and bool(h1.live_turn and h1.live_turn.answer == "A😀B")
            )
        )
        assert h1.cli is not None
        rpc = h1.cli.rpc
        assert rpc.proc.stdin is not None
        # Fill kernel pipe buffer while child sleeps without reading stdin so drain() genuinely blocks.
        rpc.proc.stdin.write(b"\n" * (512 * 1024))
        await _wait_until(lambda: rpc.proc.stdin.transport.get_write_buffer_size() > 0)

        notify_timeouts: list[float | None] = []
        orig_notify = rpc.notify

        async def spy_notify(method: str, params: Object, *, timeout: float | None = None) -> None:
            notify_timeouts.append(timeout)
            await orig_notify(method, params, timeout=timeout)

        rpc.notify = spy_notify  # type: ignore[method-assign]
        t0 = time.monotonic()
        assert await runner_blk.request_cancel(key) == d1["turn_id"]
        await asyncio.wait_for(h1.done_event.wait(), timeout=6.0)
        elapsed = time.monotonic() - t0
        await _wait_until(lambda: runner_blk.slot(key).state == "IDLE")

        assert len(notify_timeouts) == 1
        assert notify_timeouts[0] is not None
        assert 2.5 < notify_timeouts[0] <= 3.0
        # Timed out at ~3.0s and force-killed (~3.2s), strictly faster than the 5.0s grace window!
        assert 2.8 <= elapsed < 4.5
        row = store_blk.turn(aid, d1["turn_id"])
        assert row["status"] == "cancelled"
        assert row["answer"] == "A😀B"
        assert rpc.proc.returncode is not None
    finally:
        await runner_blk.shutdown(grace_sec=0.2)
        store_blk.close()

    # Codex default Runner() also caps turn/interrupt request timeout at <= 3.0s.
    gate_cx = tmp_path / "gate_cx_3s"
    gate_cx.mkdir()
    monkeypatch.setenv("HUB_GATE_DIR", str(gate_cx))
    monkeypatch.setenv("HUB_CLI_MODE", "hang")
    store_cx = Sessions(paths)
    runner_cx = Runner(EventBus())
    assert runner_cx._cancel_grace_sec == 5.0
    try:
        aid_c = store_cx.create(
            "Codex3s", {"backend": "codex", "profile": {"name": "p"}, "deny_write": False}
        )["agent_id"]
        key_c = ("p1", aid_c)
        d_c = await runner_cx.dispatch_turn(key_c, store_cx, aid_c, "hi", "send")
        h_c = runner_cx.slot(key_c).owner
        assert h_c is not None
        await _wait_until(lambda: h_c.native_turn_id is not None and h_c.cli is not None)
        rpc_c = h_c.cli.rpc  # type: ignore[union-attr]
        interrupt_timeouts: list[float | None] = []
        orig_req = rpc_c.request

        async def spy_req(method: str, params: Object, timeout: float | None = 30, **kw):
            if method == "turn/interrupt":
                interrupt_timeouts.append(timeout)
            return await orig_req(method, params, timeout=timeout, **kw)

        rpc_c.request = spy_req  # type: ignore[method-assign]
        assert await runner_cx.request_cancel(key_c) == d_c["turn_id"]
        await asyncio.wait_for(h_c.done_event.wait(), timeout=2.0)
        assert len(interrupt_timeouts) == 1
        assert interrupt_timeouts[0] is not None and 2.5 < interrupt_timeouts[0] <= 3.0
        assert store_cx.turn(aid_c, d_c["turn_id"])["status"] == "cancelled"
    finally:
        await runner_cx.shutdown(grace_sec=0.2)
        store_cx.close()


async def test_l3_1b_shared_probe_on_runner_and_entry_shutdown_check():
    runner = Runner()
    probe_release = asyncio.Event()
    try:
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []

        async def probe_a():
            calls.append("a")
            started.set()
            await release.wait()
            return {"ok": "a"}

        async def probe_b():
            calls.append("b")
            return {"ok": "b"}

        # Deduplicate concurrent identical (project, kind, backend) probes; isolate across projects.
        t1 = asyncio.create_task(runner.run_shared_probe("p1", "models", "codex", probe_a))
        t2 = asyncio.create_task(runner.run_shared_probe("p1", "models", "codex", probe_a))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        res_b = await runner.run_shared_probe("p2", "models", "codex", probe_b)
        assert res_b == {"ok": "b"}
        release.set()
        assert await asyncio.gather(t1, t2) == [{"ok": "a"}, {"ok": "a"}]
        assert calls == ["a", "b"]

        # In-flight probe is actively cancelled on begin_shutdown() and returns SERVICE_DRAINING.
        inflight_started = asyncio.Event()
        inflight_cancelled = asyncio.Event()

        async def slow_probe():
            inflight_started.set()
            try:
                await probe_release.wait()
            except asyncio.CancelledError:
                inflight_cancelled.set()
                raise

        t_inflight = asyncio.create_task(runner.run_shared_probe("p1", "models", "agy", slow_probe))
        await asyncio.wait_for(inflight_started.wait(), timeout=1.0)

        # §6.2 #1: begin_shutdown() firing before the probe task steps MUST prevent factory() entry.
        factory_entered = 0

        async def never_should_start():
            nonlocal factory_entered
            factory_entered += 1
            return {"bad": True}

        t_late = asyncio.create_task(
            runner.run_shared_probe("p1", "usage", "codex", never_should_start)
        )
        t_iso = asyncio.create_task(runner.run_probe(never_should_start))
        runner.begin_shutdown(grace_sec=0.2)
        for task in (t_inflight, t_late, t_iso):
            with pytest.raises(HubError) as exc:
                await asyncio.wait_for(task, timeout=1.0)
            assert exc.value.code == "SERVICE_DRAINING"
        await asyncio.wait_for(inflight_cancelled.wait(), timeout=1.0)
        assert factory_entered == 0
    finally:
        probe_release.set()
        await runner.shutdown(grace_sec=0.2)


async def test_l3_1b_codex_skill_cache_d4_2_cold_probe_and_debounce_invariants(paths):
    import json

    from agent_hub.biz.slash import PlainPrompt, UnsupportedCommand
    from agent_hub.logic.sessions import Sessions

    bus = EventBus()
    store = Sessions(paths)
    cold_started = asyncio.Event()
    cold_release = asyncio.Event()
    refresh_calls: list[tuple[str, bool]] = []
    skill_state: dict[str, list[Object]] = {
        "cold": [
            {
                "name": "tmp",
                "path": "/proj/tmp/SKILL.md",
                "scope": "repo",
                "enabled": True,
                "description": "temp skill",
            }
        ],
        "live": [
            {
                "name": "tmp",
                "path": "/proj/tmp/SKILL.md",
                "scope": "repo",
                "enabled": False,
                "description": "temp skill",
            },
            {
                "name": "deploy",
                "path": "/proj/deploy/SKILL.md",
                "scope": "repo",
                "enabled": True,
                "description": "deploy app",
            },
        ],
    }
    fail_with: list[HubError | None] = [None]
    rpcs: list[FakeRpc] = []

    class SkillsFakeCodex(FakeBackend):
        def extra_skill_roots(self) -> tuple[str, ...]:
            return ("/host/.codex/skills",)

        async def skills_list(
            self,
            cli=None,
            *,
            force_reload: bool = False,
            extra_roots=None,
            configure_extra_roots: bool = True,
        ) -> list[Object]:
            if fail_with[0] is not None:
                raise fail_with[0]
            if cli is None:
                refresh_calls.append(("cold", force_reload))
                cold_started.set()
                await cold_release.wait()
                return [dict(s) for s in skill_state["cold"]]
            refresh_calls.append(("warm", force_reload))
            return [dict(s) for s in skill_state["live"]]

    backend = SkillsFakeCodex(
        "codex",
        rpc_factory=lambda name, **kw: rpcs.append(FakeRpc(name=name, **kw)) or rpcs[-1],
    )
    runner = Runner(
        events=bus,
        skills_debounce_sec=0.02,
        backend_factory=lambda _s, _b, _a: backend,
        plan_compiler=lambda _s, _a: _make_plan("codex"),
    )
    try:
        agent = store.create("Codex-Skills", {"backend": "codex"})
        aid = agent["agent_id"]
        key = (paths.key, aid)

        # --- D4-2: Cold probe starts with stale tmp=enabled, then 0->1 watcher installs with tmp=disabled ---
        cold_task = asyncio.create_task(runner.load_codex_skills(paths.key, store))
        await asyncio.wait_for(cold_started.wait(), timeout=1.0)

        h = await runner.acquire_turn(key, "send")
        try:
            await runner.ensure_process(
                runner.slot(key), h, store, agent, _make_plan("codex"), None
            )
        finally:
            await runner.release_op(key, h)

        # Wait until resident watcher's gen=2 refresh commits tmp=disabled, deploy=enabled.
        cache = runner._skill_cache(paths.key)
        await _wait_until(lambda: cache.committed_gen >= 2 and cache.gen == cache.committed_gen)
        assert "tmp" not in cache.resolved.dispatchable
        assert "deploy" in cache.resolved.dispatchable

        # Unblock stale gen=1 cold probe: MUST NOT pollute cache or return stale tmp=enabled!
        cold_release.set()
        cold_res, cold_gen = await asyncio.wait_for(cold_task, timeout=1.0)
        assert cold_gen == cache.committed_gen and "tmp" not in cold_res.dispatchable
        assert "tmp" not in cache.resolved.dispatchable
        assert "tmp" not in cache.last_known_available_names
        assert "deploy" in cache.last_known_available_names

        # Subsequent /tmp 请看 classifies as PlainPrompt, and cached ResolvedSkills is reused by identity (§6.2 #5).
        res_plain, _ = await runner.classify_codex_prompt(paths.key, store, "/tmp 请看")
        assert res_plain == PlainPrompt("/tmp 请看")
        res_cached, _ = await runner.load_codex_skills(paths.key, store)
        assert res_cached is cache.resolved

        # --- Immediate invalidation + debounce self-clear (§6.2 #4) ---
        stream = bus.stream(project_key=paths.key, agent_id=aid)
        assert "connected" in await anext(stream)

        skill_state["live"].append(
            {
                "name": "audit",
                "path": "/proj/audit/SKILL.md",
                "scope": "repo",
                "enabled": True,
                "description": "audit code",
            }
        )
        gen_before_change = cache.gen
        assert rpcs[0].on_skills_changed is not None
        rpcs[0].on_skills_changed()
        # Revoked synchronously in the exact same step (zero window before debounce fires).
        assert cache.gen == gen_before_change + 1
        assert not cache.valid(has_watcher=True, extra_roots_sig=("/host/.codex/skills",))
        assert cache.resolved.dispatchable == {}
        assert cache.debounce_task is not None

        # Debounce wakes, clears self-reference BEFORE load_codex_skills (never self-cancels!), commits new gen.
        await _wait_until(lambda: cache.committed_gen == gen_before_change + 1)
        assert cache.debounce_task is None
        assert "audit" in cache.resolved.dispatchable
        frame = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert "event: agent.commands" in frame
        ev_data = json.loads(frame.split("data: ")[1])
        assert ev_data["skills_loaded"] is True
        assert any(c["name"] == "audit" for c in ev_data["commands"])

        # --- 1 -> 0 last watcher eviction invalidates cache and broadcasts skills_loaded=False ---
        assert await runner.evict_slot(key) is True
        assert not runner.has_live_codex_watcher(paths.key)
        assert not cache.valid(has_watcher=False, extra_roots_sig=("/host/.codex/skills",))
        assert (
            "deploy" in cache.last_known_available_names
        )  # Retained strictly for D4-1 failure guard.
        drop_frame = await asyncio.wait_for(anext(stream), timeout=1.0)
        drop_data = json.loads(drop_frame.split("data: ")[1])
        assert drop_data["skills_loaded"] is False
        assert not any(c["kind"] == "skill" for c in drop_data["commands"])
        await stream.aclose()

        # --- D4-1 discovery failure handling through real Runner.classify_codex_prompt ---
        fail_with[0] = HubError("RPC_TIMEOUT", "skills/list timed out")
        with pytest.raises(HubError) as exc_hit:
            await runner.classify_codex_prompt(paths.key, store, "/deploy prod")
        assert exc_hit.value.code == "SKILLS_UNAVAILABLE"

        res_fallback, _ = await runner.classify_codex_prompt(paths.key, store, "/tmp 请看")
        assert isinstance(res_fallback, PlainPrompt) and res_fallback.prompt == "/tmp 请看"
        assert res_fallback.notice and "发现失败" in res_fallback.notice

        res_unsup, _ = await runner.classify_codex_prompt(paths.key, store, "/status")
        assert res_unsup == UnsupportedCommand(name="status", raw_prompt="/status")

        # Shutdown / permission errors MUST NEVER degrade.
        for fatal_code in ("SERVICE_DRAINING", "MYAI_REQUIRED"):
            fail_with[0] = HubError(fatal_code, "hard failure")
            with pytest.raises(HubError) as exc_fatal:
                await runner.classify_codex_prompt(paths.key, store, "/tmp 请看")
            assert exc_fatal.value.code == fatal_code
    finally:
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_l3_1b_payload_pre_dispatch_recheck_d4_3(paths):
    from agent_hub.biz.runner import TurnDispatchPayload
    from agent_hub.logic.backends.codex import ThreadInfo
    from agent_hub.logic.sessions import Sessions

    store = Sessions(paths)
    open_started = asyncio.Event()
    open_release = asyncio.Event()
    rpcs: list[FakeRpc] = []
    send_calls = 0

    skills_box: dict[str, list[Object]] = {
        "items": [
            {
                "name": "tmp",
                "path": "/proj/tmp/SKILL.md",
                "scope": "repo",
                "enabled": True,
                "description": "tmp skill",
            },
            {
                "name": "deploy",
                "path": "/proj/deploy/SKILL.md",
                "scope": "repo",
                "enabled": True,
                "description": "deploy skill",
            },
        ]
    }
    gate_next_open = [True]

    class RecheckBackend(FakeBackend):
        def extra_skill_roots(self) -> tuple[str, ...]:
            return ("/host/.codex/skills",)

        async def skills_list(
            self,
            cli=None,
            *,
            force_reload: bool = False,
            extra_roots=None,
            configure_extra_roots: bool = True,
        ) -> list[Object]:
            return [dict(s) for s in skills_box["items"]]

        async def open_thread(self, cli, plan, previous, *, bind_session=None):
            if gate_next_open[0]:
                gate_next_open[0] = False
                open_started.set()
                await open_release.wait()
            sid = previous or f"thr-{self.seq}"
            if not previous and bind_session is not None:
                bind_session(sid)
            return ThreadInfo(thread_id=sid, model="gpt-5.5", reasoning_effort="medium")

    backend = RecheckBackend(
        "codex",
        rpc_factory=lambda name, **kw: rpcs.append(FakeRpc(name=name, **kw)) or rpcs[-1],
    )
    runner = Runner(
        skills_debounce_sec=0.02,
        backend_factory=lambda _s, _b, _a: backend,
        plan_compiler=lambda _s, _a: _make_plan("codex"),
    )
    try:
        agent = store.create("Codex-D43", {"backend": "codex"})
        aid = agent["agent_id"]
        key = (paths.key, aid)

        # Warm parse of /tmp 请看 at gen=1.
        _res, gen1 = await runner.classify_codex_prompt(paths.key, store, "/tmp 请看")
        assert gen1 is not None
        payload_tmp = TurnDispatchPayload(
            input_items=[
                {"type": "skill", "name": "tmp", "path": "/proj/tmp/SKILL.md"},
                {"type": "text", "text": "请看"},
            ],
            skill_gen=gen1,
            skill_name="tmp",
            skill_path="/proj/tmp/SKILL.md",
        )

        async def send_turn(_b, _p, _plan, boundary):
            nonlocal send_calls
            send_calls += 1
            boundary["confirmed"] = True
            return "sent"

        # Case 1 (D4-3 exact repro): disable tmp while open_thread is blocked -> SKILL_CHANGED, 0 sends!
        h1 = await runner.acquire_turn(key, "send")
        t1 = asyncio.create_task(
            runner.prepare_and_run_turn(key, h1, store, aid, None, send_turn, payload=payload_tmp)
        )
        await asyncio.wait_for(open_started.wait(), timeout=1.0)
        skills_box["items"][0]["enabled"] = False
        open_release.set()
        with pytest.raises(HubError) as exc1:
            await asyncio.wait_for(t1, timeout=1.0)
        assert exc1.value.code == "SKILL_CHANGED"
        assert send_calls == 0
        await runner.release_op(key, h1)
        # Healthy pooled process was NOT needlessly killed on SKILL_CHANGED.
        assert runner.pooled_for(key) is not None and runner.pooled_for(key).rpc.is_alive  # type: ignore[union-attr]

        # Case 2: skill path changed while already warm -> SKILL_CHANGED, 0 sends!
        skills_box["items"][1]["path"] = "/proj/deploy-v2/SKILL.md"
        await runner.load_codex_skills(paths.key, store, force_reload=True)
        payload_old_path = TurnDispatchPayload(
            input_items=[{"type": "skill", "name": "deploy", "path": "/proj/deploy/SKILL.md"}],
            skill_gen=gen1,
            skill_name="deploy",
            skill_path="/proj/deploy/SKILL.md",
        )
        h2 = await runner.acquire_turn(key, "send")
        with pytest.raises(HubError) as exc2:
            await runner.prepare_and_run_turn(
                key,
                h2,
                store,
                aid,
                runner.pooled_for(key).native_session_id,  # type: ignore[union-attr]
                send_turn,
                payload=payload_old_path,
            )
        assert exc2.value.code == "SKILL_CHANGED"
        assert send_calls == 0
        await runner.release_op(key, h2)

        # Case 3: cache invalidated before dispatch, bounded reload re-confirms unchanged path -> succeeds!
        runner.invalidate_codex_skills(paths.key)
        payload_v2 = TurnDispatchPayload(
            input_items=[{"type": "skill", "name": "deploy", "path": "/proj/deploy-v2/SKILL.md"}],
            skill_gen=gen1,
            skill_name="deploy",
            skill_path="/proj/deploy-v2/SKILL.md",
        )
        h3 = await runner.acquire_turn(key, "send")
        out = await runner.prepare_and_run_turn(
            key,
            h3,
            store,
            aid,
            runner.pooled_for(key).native_session_id,  # type: ignore[union-attr]
            send_turn,
            payload=payload_v2,
        )
        assert out == "sent" and send_calls == 1
        await runner.release_op(key, h3)
    finally:
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_l3_1b_with_session_rename_lock_retry_and_b4_eviction(paths):
    import sqlite3

    from agent_hub.logic.backends.codex import ThreadInfo
    from agent_hub.logic.sessions import Sessions

    store = Sessions(paths)
    rpcs: list[FakeRpc] = []
    rpc_log: list[str] = []
    commit_locked_started = asyncio.Event()
    commit_allow_succeed = asyncio.Event()

    class RenameBackend(FakeBackend):
        async def open_thread(self, cli, plan, previous, *, bind_session=None):
            return ThreadInfo(thread_id=previous or f"thr-{self.seq}", model="gpt-5.5")

    backend = RenameBackend(
        "codex",
        rpc_factory=lambda name, **kw: rpcs.append(FakeRpc(name=name, **kw)) or rpcs[-1],
    )
    plan_box = [_make_plan("codex", model="m1")]
    runner = Runner(
        lock_retry_delays=(0.01, 0.01, 0.01),
        backend_factory=lambda _s, _b, _a: backend,
        plan_compiler=lambda _s, _a: plan_box[0],
    )
    try:
        agent = store.create("Rename-A", {"backend": "codex"})
        aid = agent["agent_id"]
        sid = agent["active_session_id"]
        tid = store.reserve(aid, "hi", "send")
        store.bind_session(tid, "thr-rename-1")
        store.finish(tid, "completed", answer="ok", trace=[])
        key = (paths.key, aid)

        def make_start(new_title: str, *, mode: str = "ok"):
            def _start(_b, pooled, _plan):
                rpc_log.append(new_title)

                async def _reply():
                    if mode == "rpc_error":
                        raise HubError("CLI_RPC_ERROR", "invalid title")
                    if mode == "timeout":
                        raise HubError("RPC_TIMEOUT", "rename timed out")
                    return {"title": new_title}

                return _reply()

            return _start

        # 1. D3-3: /rename A hits SQLite lock in Stage 3; concurrent /rename B gets 409 AGENT_BUSY!
        a_attempts = 0

        def commit_a(parsed: Object) -> str:
            nonlocal a_attempts
            a_attempts += 1
            if not commit_allow_succeed.is_set():
                commit_locked_started.set()
                raise sqlite3.OperationalError("database is locked")
            with store.write():
                store.db.execute(
                    "UPDATE sessions SET title=? WHERE session_id=?", (parsed["title"], sid)
                )
            return parsed["title"]

        task_a = asyncio.create_task(
            runner.with_session(
                key,
                store,
                aid,
                "rename",
                make_start("A"),
                lambda _b, _p, _pl, raw: raw,
                commit_local=commit_a,
            )
        )
        await asyncio.wait_for(commit_locked_started.wait(), timeout=1.0)
        # While A is retrying SQLite inside EXCLUSIVE, B MUST be rejected with AGENT_BUSY and 0 RPC!
        with pytest.raises(HubError) as exc_b:
            await runner.with_session(
                key,
                store,
                aid,
                "rename",
                make_start("B"),
                lambda _b, _p, _pl, raw: raw,
            )
        assert exc_b.value.code == "AGENT_BUSY"
        assert rpc_log == ["A"]

        # Unblock SQLite lock -> A commits cleanly -> retry B succeeds -> strict A -> B order!
        commit_allow_succeed.set()
        assert await asyncio.wait_for(task_a, timeout=1.0) == "A"
        assert store.session(aid, sid)["title"] == "A"

        def commit_b(parsed: Object) -> str:
            with store.write():
                store.db.execute(
                    "UPDATE sessions SET title=? WHERE session_id=?", (parsed["title"], sid)
                )
            return parsed["title"]

        assert (
            await runner.with_session(
                key,
                store,
                aid,
                "rename",
                make_start("B"),
                lambda _b, _p, _pl, raw: raw,
                commit_local=commit_b,
            )
            == "B"
        )
        assert rpc_log == ["A", "B"]
        assert store.session(aid, sid)["title"] == "B"

        # 2. Exhausted SQLite lock retries -> 503 STORAGE_UNAVAILABLE, NEVER replays native RPC!
        def always_locked(_parsed: Object) -> str:
            raise sqlite3.OperationalError("database is locked")

        with pytest.raises(HubError) as exc_c:
            await runner.with_session(
                key,
                store,
                aid,
                "rename",
                make_start("C"),
                lambda _b, _p, _pl, raw: raw,
                commit_local=always_locked,
            )
        assert exc_c.value.code == "STORAGE_UNAVAILABLE"
        assert rpc_log == ["A", "B", "C"]  # Exactly 1 RPC for C, zero replay!
        assert store.session(aid, sid)["title"] == "B"

        # 3. Clean CLI_RPC_ERROR preserves warm process; RPC_TIMEOUT evicts process (B4).
        warm_before = runner.pooled_for(key)
        assert warm_before is not None and warm_before.rpc.is_alive
        with pytest.raises(HubError) as exc_rpc:
            await runner.with_session(
                key, store, aid, "rename", make_start("E1", mode="rpc_error"), lambda *_a: None
            )
        assert exc_rpc.value.code == "CLI_RPC_ERROR"
        assert runner.pooled_for(key) is warm_before and warm_before.rpc.is_alive

        with pytest.raises(HubError) as exc_to:
            await runner.with_session(
                key, store, aid, "rename", make_start("E2", mode="timeout"), lambda *_a: None
            )
        assert exc_to.value.code == "RPC_TIMEOUT"
        assert runner.pooled_for(key) is None and warm_before.rpc.closed
    finally:
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_l3_1b_exclusive_prepare_shutdown_aborts_ensure_process(paths, monkeypatch):
    import sys
    import time
    from contextlib import suppress

    from agent_hub.logic.backends.codex import Codex
    from agent_hub.logic.backends.rpc import Rpc
    from agent_hub.logic.sessions import Sessions

    # Real subprocess fake Codex that hangs on either initialize or thread/start.
    hang_script = paths.project / "fake_codex_hang_l3_1b.py"
    hang_script.write_text(
        "\n".join(
            [
                "import json, os, sys, time",
                "from pathlib import Path",
                "mode = sys.argv[1]",
                "marker = Path(sys.argv[2])",
                "def emit(obj): sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    mid, m = msg.get('id'), msg.get('method')",
                "    if m == 'initialize':",
                "        if mode == 'hang_init':",
                "            marker.write_text(str(os.getpid()))",
                "            time.sleep(60)",
                "        emit({'id': mid, 'result': {'ok': True}})",
                "    elif m in ('thread/start', 'thread/resume'):",
                "        marker.write_text(str(os.getpid()))",
                "        time.sleep(60)",
            ]
        ),
        encoding="utf-8",
    )

    store = Sessions(paths)
    try:
        agent = store.create("Codex-SD", {"backend": "codex"})
        aid = agent["agent_id"]
        tid = store.reserve(aid, "hi", "send")
        store.bind_session(tid, "thr-existing")
        store.finish(tid, "completed", answer="ok", trace=[])
        key = (paths.key, aid)

        # Part A: entry drain check rejects with_session immediately with 0 CLI spawns.
        runner_drain = Runner(plan_compiler=lambda _s, _a: _make_plan("codex"))
        spawned = 0

        def count_factory(_s, _b, _a):
            nonlocal spawned
            spawned += 1
            return FakeBackend("codex", rpc_factory=lambda name, **kw: FakeRpc(name=name, **kw))

        runner_drain._backend_factory = count_factory
        runner_drain.start_drain()
        with pytest.raises(HubError) as exc_d:
            await runner_drain.with_session(
                key, store, aid, "fork", lambda *_a: asyncio.sleep(0), lambda *_a: None
            )
        assert exc_d.value.code == "SERVICE_DRAINING"
        assert spawned == 0
        await runner_drain.shutdown(grace_sec=0.2)

        # Part B & C: shutdown while blocked in thread/resume OR initialize aborts immediately & reaps CLI.
        for mode in ("hang_thread", "hang_init"):
            marker = paths.project / f"{mode}.pid"
            codex = Codex(paths, aid)
            profile, _ = codex.prepare_home()
            env = codex._env_for(profile)
            monkeypatch.setattr(
                codex,
                "connect_resident",
                lambda *, on_exit=None, on_skills_changed=None, m=mode, mk=marker, e=env: Rpc(
                    [sys.executable, str(hang_script), m, str(mk)],
                    str(paths.project),
                    e,
                    resident=True,
                    on_exit=on_exit,
                    on_skills_changed=on_skills_changed,
                ),
            )
            runner = Runner(
                backend_factory=lambda _s, _b, _a, c=codex: c,
                plan_compiler=lambda _s, _a: _make_plan("codex"),
            )
            t0 = time.monotonic()
            task = asyncio.create_task(
                runner.with_session(
                    key,
                    store,
                    aid,
                    "fork",
                    lambda *_a: asyncio.sleep(0),
                    lambda *_a: None,
                )
            )
            try:
                await _wait_until(lambda mk=marker: mk.exists(), timeout=2.0)
                child_pid = int(marker.read_text().strip())

                runner.begin_shutdown(grace_sec=0.3)
                with pytest.raises(HubError) as exc_sd:
                    await asyncio.wait_for(task, timeout=2.0)
                assert exc_sd.value.code == "SERVICE_DRAINING"
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(BaseException):
                        await task
                await runner.shutdown(grace_sec=0.3)
            elapsed = time.monotonic() - t0
            assert elapsed < 2.5
            # Confirm subprocess is completely dead (zero orphan).
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
    finally:
        store.close()


async def test_l3_1b_agy_sync_command_invalidation_blocks_late_update(paths):
    import json

    from agent_hub.biz.service import Service
    from agent_hub.logic.sessions import Sessions

    bus = EventBus()
    store = Sessions(paths)
    rpcs: list[FakeRpc] = []
    close_gate = asyncio.Event()
    close_gate2 = asyncio.Event()

    def make_rpc(name: str, **kw):
        rpc = FakeRpc(name=name, close_gate=close_gate, **kw)
        rpcs.append(rpc)
        return rpc

    backend = FakeBackend("agy", rpc_factory=make_rpc, session_prefix="agy-ses")
    runner = Runner(
        events=bus,
        backend_factory=lambda _s, _b, _a: backend,
        plan_compiler=lambda _s, _a: _make_plan("agy"),
    )
    svc = Service(store, runner=runner, events=bus)
    try:
        agent = store.create("Agy-Cmd", {"backend": "agy"})
        aid = agent["agent_id"]
        key = (paths.key, aid)

        stream = bus.stream(project_key=paths.key, agent_id=aid)
        assert "connected" in await anext(stream)

        # Install AGY process and deliver normal@1 commands.
        h = await runner.acquire_turn(key, "send")
        try:
            await runner.ensure_process(runner.slot(key), h, store, agent, _make_plan("agy"), None)
        finally:
            await runner.release_op(key, h)

        rpc1 = rpcs[0]
        rpc1.set_commands("agy-ses-1", [{"name": "plan", "description": "Plan step"}])
        f1 = await asyncio.wait_for(anext(stream), timeout=1.0)
        d1 = json.loads(f1.split("data: ")[1])
        assert d1["commands"][0]["name"] == "plan"
        assert d1["commands"][0]["kind"] == "cli"
        assert svc._commands_for(aid) is not None and svc._commands_for(aid)[0]["name"] == "plan"  # type: ignore[index]

        # Begin eviction (paused in rpc.close() via close_gate): null@2 emits synchronously!
        evict_task = asyncio.create_task(runner.evict_slot(key))
        await asyncio.wait_for(rpc1.close_started.wait(), timeout=1.0)

        f2 = await asyncio.wait_for(anext(stream), timeout=1.0)
        d2 = json.loads(f2.split("data: ")[1])
        assert d2["commands"] is None
        assert svc._commands_for(aid) is None
        assert runner.agy_commands_for(key) is None

        # Late available_commands_update arrives while process is still closing -> MUST BE DROPPED!
        seq_after_null = bus.seq
        rpc1.set_commands("agy-ses-1", [{"name": "late-ghost"}])
        assert bus.seq == seq_after_null
        assert svc._commands_for(aid) is None
        assert runner.agy_commands_for(key) is None

        # Finish closing -> no duplicate null either.
        close_gate.set()
        assert await asyncio.wait_for(evict_task, timeout=1.0) is True
        assert bus.seq == seq_after_null

        # Also verify _on_cli_exit path revokes synchronously and ignores late updates without duplicate null.
        backend._rpc_factory = lambda name, **kw: (
            rpcs.append(FakeRpc(name=name, close_gate=close_gate2, **kw)) or rpcs[-1]
        )
        h2 = await runner.acquire_turn(key, "send")
        try:
            await runner.ensure_process(runner.slot(key), h2, store, agent, _make_plan("agy"), None)
        finally:
            await runner.release_op(key, h2)
        rpc2 = rpcs[1]
        rpc2.set_commands("agy-ses-2", [{"name": "learn"}])
        f3 = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert json.loads(f3.split("data: ")[1])["commands"][0]["name"] == "learn"

        rpc2.on_exit(HubError("CLI_EXITED", "boom"))
        f4 = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert json.loads(f4.split("data: ")[1])["commands"] is None
        seq_after_crash = bus.seq
        rpc2.set_commands("agy-ses-2", [{"name": "ghost-after-exit"}])
        assert bus.seq == seq_after_crash
        assert svc._commands_for(aid) is None
        close_gate2.set()
        await _wait_until(lambda: runner.slot(key).state == "IDLE")
        assert bus.seq == seq_after_crash

        await stream.aclose()
    finally:
        close_gate.set()
        close_gate2.set()
        await runner.shutdown(grace_sec=0.2)
        store.close()
