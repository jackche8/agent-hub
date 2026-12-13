"""Fast unit and reverse-acceptance tests for L2 S3a (biz/runner.py pool & concurrency kernel)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from agent_hub.biz.events import EventBus
from agent_hub.biz.runner import DEFAULT_IDLE_MINUTES, PooledCli, Runner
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
    # Real on_exit from proc3 clears slot.pooled cleanly.
    assert proc3.on_exit is not None
    proc3.on_exit(HubError("CLI_EXITED", "real exit"))
    assert runner.pooled_for(key) is None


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
