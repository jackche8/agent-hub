"""Shared application operations for the MCP and first-party local console."""

import asyncio
import inspect
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Annotated, Literal, get_args

from pydantic import ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

from ..logic import claude_presets
from ..logic.common import Engine, HubError, Object
from ..logic.desktop import confirm_desktop
from ..logic.mcp_catalog import allowed, discover, read_catalog
from ..logic.sessions import Sessions, TraceMode
from ..logic.tool_policy import (
    BUILTINS,
    NATIVE_FILE_TOOLS,
    SAFE,
    Effort,
    Label,
    Mode,
    Permissions,
    Plan,
    Profile,
    Settings,
    Strict,
    file_tools_state,
    mount_tools,
    mounted_servers,
    narrow,
    native_tools,
    permitted_servers,
    spec_digest,
    validate_prompt,
)
from .access import Access
from .events import EventBus
from .runner import (
    Runner,
    TurnDispatchPayload,
    TurnOpKind,
    _agent_summary_payload,
    _await_cancellable,
)
from .runtime import (
    driver,
    needs_summary_catalog,
    plan_for,
    require_files,
    resolve_summary_conflict,
    verify_file_tools,
)
from .slash import (
    BUILTIN_CODEX_ORDER,
    UNSUPPORTED_CODEX_COMMANDS_LIST,
    BuiltinCommand,
    EscapedPrompt,
    SkillCandidate,
    UnsupportedCommand,
    codex_builtin_commands,
    parse_codex_prompt,
    parse_compact_args,
    parse_mcp_args,
    parse_model_args,
    parse_review_args,
    parse_title_args,
    parse_undo_args,
    resolve_codex_skills,
)

AgentOp = Literal[
    "list",
    "get",
    "commands",
    "create",
    "run",
    "send",
    "wait",
    "cancel",
    "messages",
    "close",
    "reopen",
    "delete",
    "help",
]
SessionOp = Literal["list", "create", "switch", "compact", "rollback", "help"]
McpOp = Literal["catalog", "tools", "status", "restrict", "help"]
HubOp = Literal[
    "status",
    "models",
    "usage",
    "settings",
    "preset_list",
    "preset_create",
    "preset_update",
    "preset_delete",
    "preset_import",
    "help",
]
OPS = {
    "agent": get_args(AgentOp),
    "session": get_args(SessionOp),
    "mcp": get_args(McpOp),
    "hub": get_args(HubOp),
}
_DRAIN_ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        ("agent", "list"),
        ("agent", "get"),
        ("agent", "commands"),
        ("agent", "messages"),
        ("agent", "wait"),
        ("agent", "cancel"),
        ("agent", "help"),
        ("session", "list"),
        ("session", "help"),
        ("mcp", "catalog"),
        ("mcp", "tools"),
        ("mcp", "status"),
        ("mcp", "help"),
        ("hub", "status"),
        ("hub", "models"),
        ("hub", "usage"),
        ("hub", "settings"),
        ("hub", "preset_list"),
        ("hub", "help"),
    }
)
Prompt = Annotated[str, StringConstraints(min_length=1, max_length=500000, pattern=r"\S")]
Timeout = Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)]
type Source = Literal["mcp", "console"]
_SOURCE: ContextVar[Source | None] = ContextVar("hub_source", default=None)


class ToolPreview(Strict):
    server: Label
    operator_mode: bool = False
    role: Permissions = Field(default_factory=Permissions)
    deny_write: bool = False


def as_profile(row):
    return Profile.model_validate({k: row[k] for k in Profile.model_fields})


def _plan_signature(plan: Plan) -> tuple:
    return (
        plan.backend,
        plan.mode,
        plan.prompt,
        plan.model,
        plan.effort,
        tuple(plan.native),
        plan.mcp_only,
        plan.custom,
        plan.servers,
        plan.conflict,
    )


def validation(exc):
    detail = ", ".join(
        ".".join(map(str, e["loc"])) + " " + e["msg"]
        for e in exc.errors(include_input=False, include_url=False)[:5]
    )
    return HubError("INVALID_PARAMS", detail)


_UNSET: object = object()


class Service:
    def __init__(
        self,
        store: Sessions,
        confirm=confirm_desktop,
        *,
        runner: Runner | None = None,
        events: EventBus | None = None,
    ):
        self.store = store
        if events is not None:
            self.events = events
        elif runner is not None and runner.events is not None:
            self.events = runner.events
        else:
            self.events = EventBus()
        self.runner = runner if runner is not None else Runner(self.events)
        self.access = Access(
            store,
            confirm,
            before_write=self.runner.require_not_draining,
            track=self.runner.track_mutation,
        )

    def _slot_key(self, agent_id: str) -> tuple[str, str]:
        return (self.store.paths.key, agent_id)

    def _publish_agent_updated(
        self,
        agent: Object,
        *,
        conflict: Object | None | object = _UNSET,
        deleted: bool = False,
    ) -> None:
        key = self._slot_key(agent["agent_id"])
        if deleted:
            resolved_conflict: Object | None = None
            overlaid = agent
        else:
            base_conflict = (
                self.runner.resolve_agent_conflict(key, self.store, agent)
                if conflict is _UNSET
                else conflict
            )
            overlaid = self.runner.overlay_agent_sync(key, {**agent, "conflict": base_conflict})
            resolved_conflict = overlaid["conflict"]
        self.events.publish(
            "agent.updated",
            _agent_summary_payload(
                self.store.paths.key,
                overlaid,
                status=overlaid.get("status"),
                active_turn_id=overlaid.get("active_turn_id"),
                active_started_at=overlaid.get("active_started_at"),
                last_finished_at=overlaid.get("last_finished_at"),
                conflict=resolved_conflict,
                deleted=deleted,
            ),
        )

    def publish_project_summaries(self) -> int:
        """Broadcast fresh agent.updated summaries for all open agents in this project."""
        raw = self.store.agents(include_closed=False)
        if not raw:
            return 0
        settings = self.store.settings()
        by_backend: dict[Engine, list[Object]] = {"agy": [], "codex": []}
        for agent in raw:
            backend = agent.get("backend")
            if backend in by_backend:
                by_backend[backend].append(agent)
        published = 0
        for backend, items in by_backend.items():
            if not items:
                continue
            needs_catalog = needs_summary_catalog(self.store, backend, settings)
            catalog, workspace, catalog_error = {}, set(), None
            if needs_catalog:
                try:
                    catalog, workspace = read_catalog(self.store.paths.project)
                except HubError as exc:
                    catalog_error = exc.payload()
            for agent in items:
                conflict = resolve_summary_conflict(
                    self.store,
                    agent,
                    settings=settings,
                    needs_catalog=needs_catalog,
                    catalog=catalog,
                    workspace=workspace,
                    catalog_error=catalog_error,
                )
                self._publish_agent_updated(agent, conflict=conflict)
                published += 1
        return published

    def schema(self, domain, op):
        if domain not in OPS or op not in OPS[domain]:
            raise HubError("INVALID_OPERATION", f"没有 {domain}.{op} 操作，请用 help 查找")
        func = self.help if op == "help" else getattr(self, f"{domain}_{op}")
        return TypeAdapter(func, config=ConfigDict(strict=True))

    def help(self, op: Label | None = None):
        return op

    async def call(
        self,
        domain: str,
        op: str,
        backend: Engine,
        params: Object | None = None,
        *,
        source: Source | None = None,
    ):
        if backend not in ("agy", "codex"):
            raise HubError("BACKEND", f"收到 {backend}，需要 agy 或 codex")
        token = _SOURCE.set(source)
        try:
            args = params if params is not None else {}
            if not isinstance(args, dict) or "backend" in args:
                raise HubError("INVALID_PARAMS", "params 须为对象，backend 请在外层指定")
            if op == "help":
                target = self.schema(domain, op).validate_python(args)
                return {
                    "operations": {
                        name: self.schema(domain, name).json_schema()
                        for name in ([target] if target else OPS[domain])
                    }
                }
            if self.runner.draining and (domain, op) not in _DRAIN_ALLOWED:
                raise HubError("SERVICE_DRAINING", "服务正在排空或停机，暂不接受新变更。")
            if aid := args.get("agent_id"):
                if not isinstance(aid, str) or self.store.agent(aid)["backend"] != backend:
                    raise HubError("AGENT_SCOPE", "Agent 不属于所选后端")
                if (domain == "agent" and op in ("get", "commands", "messages")) or (
                    domain == "mcp" and op == "status"
                ):
                    await self.runner.flush_dirty_finish(self._slot_key(aid), force=True)
            elif domain == "agent" and op == "list":
                await self.runner.flush_all_dirty_once(force=True)
            result = self.schema(domain, op).validate_python({"backend": backend, **args})
            return await result if inspect.isawaitable(result) else result
        except ValidationError as exc:
            raise validation(exc) from exc
        finally:
            _SOURCE.reset(token)

    def agent_list(self, backend: Engine, include_closed: bool = False):
        raw = [a for a in self.store.agents(include_closed) if a["backend"] == backend]
        settings = self.store.settings() if raw else None
        needs_conflict_catalog = bool(raw) and needs_summary_catalog(self.store, backend, settings)
        prepared = []
        needs_mcp_files = False
        for a in raw:
            profile = a.pop("profile")
            acl = narrow(settings.permissions, Profile.model_validate(profile).permissions)
            native = native_tools(backend, settings, acl, a["deny_write"])
            if not NATIVE_FILE_TOOLS[backend].intersection(native):
                needs_mcp_files = True
            prepared.append((a, profile, acl, native))
        catalog, workspace, catalog_error = {}, set(), None
        if needs_conflict_catalog or needs_mcp_files:
            try:
                catalog, workspace = read_catalog(self.store.paths.project)
            except HubError as exc:
                catalog_error = exc.payload()
        agents = []
        for a, profile, acl, native in prepared:
            servers = (
                mounted_servers(settings, acl, catalog, a["deny_write"])
                if (needs_conflict_catalog or needs_mcp_files) and not catalog_error
                else {}
            )
            conflict = resolve_summary_conflict(
                self.store,
                a,
                settings=settings,
                needs_catalog=needs_conflict_catalog,
                catalog=catalog,
                workspace=workspace,
                catalog_error=catalog_error,
                servers=servers,
            )
            ft = file_tools_state(backend, native, servers, self.store.probe_result)
            entry = {
                **a,
                "model": profile["models"].get(backend),
                "conflict": conflict,
                "file_tools": ft,
            }
            agents.append(self.runner.overlay_agent_sync(self._slot_key(a["agent_id"]), entry))
        result: Object = {"agents": agents, **self.events.sync_meta()}
        if needs_conflict_catalog and catalog_error:
            result["warnings"] = [catalog_error["message"]]
        return result

    def _codex_builtins(self, agent_id: str, sid: str) -> list[Object]:
        sess = self.store.session(agent_id, sid)
        undo_ok, undo_reason = self.store.default_undo_state(agent_id, sid)
        return codex_builtin_commands(
            has_thread=bool(sess["thread_id"]),
            undo_available=undo_ok,
            undo_reason=undo_reason,
        )

    def agent_get(self, backend: Engine, agent_id: Label):
        """Return agent details, effective permissions, conflict, file_tools, last_turn, commands, and sync_meta."""
        key = self._slot_key(agent_id)
        a = self.store.agent(agent_id)
        plan = plan_for(self.store, a, enforce=False)
        effective = plan.public()
        merged_agent = self.runner.overlay_agent_sync(
            key,
            {
                **a,
                "effective": effective,
                "conflict": effective["conflict"],
                "file_tools": plan.file_tools,
            },
        )
        last = self.store.last_turn(agent_id, a["active_session_id"])
        if last is not None:
            overlaid_last, _ = self.runner.overlay_messages_sync(
                key, {"items": [last]}, include_trace=False
            )
            last = overlaid_last["items"][0]
            last.pop("prompt", None)
        if backend == "codex":
            commands: list[Object] | None = self._codex_builtins(agent_id, a["active_session_id"])
            skills_loaded = False
            unsupported: list[str] = list(UNSUPPORTED_CODEX_COMMANDS_LIST)
        else:
            commands = self.runner.agy_commands_for(key)
            skills_loaded = True
            unsupported = []
        return {
            **merged_agent,
            "last_turn": last,
            "commands": commands,
            "skills_loaded": skills_loaded,
            "unsupported_commands": unsupported,
            **self.events.sync_meta(),
        }

    async def agent_commands(
        self, backend: Engine, agent_id: Label, force_reload: bool = False
    ) -> Object:
        """Query slash commands for display (AGY latest update; Codex builtins + live skills/list)."""
        _ = force_reload
        a = self.store.agent(agent_id)
        if backend == "agy":
            return {
                "commands": self.runner.agy_commands_for(self._slot_key(agent_id)),
                "skills_loaded": True,
                "unsupported_commands": [],
            }
        builtins = self._codex_builtins(agent_id, a["active_session_id"])
        raw_skills = await self.runner.list_codex_skills(self.store.paths.key, self.store, agent_id)
        skills = [dict(c) for c in resolve_codex_skills(raw_skills).display_items]
        return {
            "commands": [*builtins, *skills],
            "skills_loaded": True,
            "unsupported_commands": list(UNSUPPORTED_CODEX_COMMANDS_LIST),
        }

    async def _verify_stable_plan(
        self,
        get_agent: Callable[[], Object],
        *,
        full_verify: bool,
        verified_myai_digest: str | None = None,
        retry_message: str,
    ) -> tuple[Plan, list[str], str | None]:
        """Bounded 2-round verification matching Runner.prepare_and_run_turn; zero await after final check."""
        current_digest = verified_myai_digest
        for attempt in range(2):
            self.runner.require_not_draining()
            plan = plan_for(self.store, get_agent())
            digest = spec_digest(plan.servers["myai_tools"]) if plan.mcp_only else None
            warnings: list[str] = []
            probed = False
            try:
                if full_verify:
                    warnings = await _await_cancellable(
                        verify_file_tools(self.store, plan),
                        self.runner.shutdown_event,
                    )
                    current_digest = digest
                    probed = True
                elif plan.mcp_only and digest != current_digest:
                    await _await_cancellable(
                        require_files(plan, self.store),
                        self.runner.shutdown_event,
                    )
                    current_digest = digest
                    probed = True
                elif not plan.mcp_only:
                    current_digest = None
            except asyncio.CancelledError:
                if self.runner.shutting_down:
                    raise HubError("SERVICE_DRAINING", "服务正在停机，已中止工具探测") from None
                raise
            except HubError as exc:
                if self.runner.shutting_down or exc.code == "SERVICE_DRAINING":
                    raise HubError("SERVICE_DRAINING", "服务正在停机，已中止工具探测") from exc
                raise

            self.runner.require_not_draining()
            if not probed:
                return plan, warnings, current_digest

            fresh_plan = plan_for(self.store, get_agent())
            fresh_digest = (
                spec_digest(fresh_plan.servers["myai_tools"]) if fresh_plan.mcp_only else None
            )
            if (
                _plan_signature(fresh_plan) == _plan_signature(plan)
                and fresh_digest == current_digest
            ):
                return plan, warnings, current_digest
            if attempt == 1:
                raise HubError("CONFIG_CHANGED", retry_message)
        raise AssertionError("unreachable")

    async def _create_agent(
        self,
        backend: Engine,
        name: Label | None = None,
        preset_id: Label | None = None,
        model: Label | None = None,
        effort: Effort | None = None,
        system_prompt: str | None = None,
        mode: Mode | None = None,
        permissions: Permissions | None = None,
    ) -> tuple[Object, str | None]:
        preset = self.store.preset(preset_id) if preset_id else None
        profile = as_profile(preset) if preset else Profile(name=name or backend.upper())
        profile.name = name or profile.name
        if system_prompt is not None:
            profile.system_prompt = system_prompt
        if model:
            profile.models[backend] = model
        profile.effort = effort or profile.effort
        profile.mode = mode or profile.mode
        profile.permissions = narrow(profile.permissions, permissions or Permissions())
        config = {
            "backend": backend,
            "profile": profile.model_dump(),
            "preset_id": preset_id,
            "deny_write": bool(preset and preset["deny_write"]),
        }
        with self.runner.track_mutation():
            plan, warnings, verified_digest = await self._verify_stable_plan(
                lambda: config,
                full_verify=True,
                retry_message="创建期间权限配置连续变更，未创建 Agent，请重试",
            )
            created = self.store.create(profile.name, config, source=_SOURCE.get())
        self._publish_agent_updated({**created, "model": profile.models.get(backend)})
        return (
            {
                **created,
                "effective": plan.public(),
                "file_tools": plan.file_tools,
                "warnings": warnings,
            },
            verified_digest,
        )

    async def agent_create(
        self,
        backend: Engine,
        name: Label | None = None,
        preset_id: Label | None = None,
        model: Label | None = None,
        effort: Effort | None = None,
        system_prompt: str | None = None,
        mode: Mode | None = None,
        permissions: Permissions | None = None,
    ):
        created, _ = await self._create_agent(
            backend, name, preset_id, model, effort, system_prompt, mode, permissions
        )
        return created

    def _unsupported_command_error(self, name: str) -> HubError:
        supported = ", ".join(f"/{c}" for c in BUILTIN_CODEX_ORDER)
        return HubError(
            "UNSUPPORTED_COMMAND",
            f"/{name} 是 Codex 原生命令，Hub 暂不支持。"
            f"支持的命令：{supported}（及已启用的 skills）；"
            f'如需按普通文字发送请改用 \\/{name}（MCP JSON 写 "\\\\/{name}"）。',
        )

    def _command_result(self, command: str, raw_args: str, summary: str, data: Object) -> Object:
        return {
            "kind": "command",
            "command": command,
            "args": raw_args.strip(),
            "status": "ok",
            "summary": summary,
            "data": data,
        }

    async def _dispatch_send(
        self,
        agent_id: Label,
        prompt: Prompt,
        wait: bool,
        timeout_sec: Timeout,
        interrupt: bool,
        *,
        action: TurnOpKind = "send",
        payload: TurnDispatchPayload | None = None,
        verified_myai_digest: str | None = None,
    ):
        with self.runner.track_mutation():
            _, _, verified_myai_digest = await self._verify_stable_plan(
                lambda: self.store.agent(agent_id),
                full_verify=False,
                verified_myai_digest=verified_myai_digest,
                retry_message="发送前权限配置连续变更，未派发回合，请重试",
            )
        key = self._slot_key(agent_id)
        dispatched = await self.runner.dispatch_turn(
            key,
            self.store,
            agent_id,
            prompt,
            action,
            source=_SOURCE.get(),
            interrupt=interrupt,
            verified_myai_digest=verified_myai_digest,
            payload=payload,
        )
        if not wait:
            return {
                "agent_id": agent_id,
                "turn_id": dispatched["turn_id"],
                "action": action,
                "status": "running",
                "source": _SOURCE.get(),
            }
        return await self.runner.wait_turn(
            key, self.store, agent_id, dispatched["turn_id"], timeout_sec
        )

    async def agent_run(
        self,
        backend: Engine,
        prompt: Prompt,
        name: Label | None = None,
        preset_id: Label | None = None,
        model: Label | None = None,
        effort: Effort | None = None,
        system_prompt: str | None = None,
        mode: Mode | None = None,
        permissions: Permissions | None = None,
        wait: bool = True,
        timeout_sec: Timeout = 120,
    ):
        # Parse BEFORE _create_agent() so rejected slash commands never leave orphan agents.
        action: TurnOpKind = "send"
        payload: TurnDispatchPayload | None = None
        if backend == "codex":
            parsed = parse_codex_prompt(prompt)
            if isinstance(parsed, UnsupportedCommand):
                raise self._unsupported_command_error(parsed.name)
            if isinstance(parsed, BuiltinCommand):
                if parsed.name == "review":
                    action = "review"
                    payload = TurnDispatchPayload(review_target=parse_review_args(parsed.raw_args))
                else:
                    raise HubError(
                        "INVALID_PARAMS",
                        f"agent.run 不支持 /{parsed.name}，请先创建 Agent 后通过 agent.send 使用",
                    )
            elif isinstance(parsed, EscapedPrompt):
                payload = TurnDispatchPayload(
                    input_items=[{"type": "text", "text": parsed.unescaped}]
                )
            elif isinstance(parsed, SkillCandidate):
                payload = TurnDispatchPayload(skill_candidate=parsed)

        a, verified_digest = await self._create_agent(
            backend, name, preset_id, model, effort, system_prompt, mode, permissions
        )
        turn = await self._dispatch_send(
            a["agent_id"],
            prompt,
            wait,
            timeout_sec,
            False,
            action=action,
            payload=payload,
            verified_myai_digest=verified_digest,
        )
        return {**turn, "warnings": a["warnings"], "file_tools": a["file_tools"]}

    async def agent_send(
        self,
        backend: Engine,
        agent_id: Label,
        prompt: Prompt,
        wait: bool = True,
        timeout_sec: Timeout = 120,
        interrupt: bool = False,
    ):
        # Decision #27: AGY prompts pass through verbatim with zero parsing or unescaping.
        if backend != "codex":
            return await self._dispatch_send(agent_id, prompt, wait, timeout_sec, interrupt)
        self.store.agent(agent_id)
        parsed = parse_codex_prompt(prompt)
        if isinstance(parsed, UnsupportedCommand):
            raise self._unsupported_command_error(parsed.name)
        if isinstance(parsed, BuiltinCommand):
            name = parsed.name
            if name == "compact":
                parse_compact_args(parsed.raw_args)
                return await self.session_compact(
                    "codex", agent_id, wait=wait, timeout_sec=timeout_sec
                )
            if name == "review":
                target = parse_review_args(parsed.raw_args)
                return await self._dispatch_send(
                    agent_id,
                    parsed.raw_prompt,
                    wait,
                    timeout_sec,
                    interrupt,
                    action="review",
                    payload=TurnDispatchPayload(review_target=target),
                )
            if name == "new":
                return await self._cmd_new(agent_id, parsed.raw_args)
            if name == "fork":
                return await self._cmd_fork(agent_id, parsed.raw_args)
            if name == "undo":
                return await self._cmd_undo(agent_id, parsed.raw_args)
            if name == "model":
                return await self._cmd_model(agent_id, parsed.raw_args)
            if name == "mcp":
                return await self._cmd_mcp(agent_id, parsed.raw_args)
            if name == "rename":
                return await self._cmd_rename(agent_id, parsed.raw_args)
        if isinstance(parsed, EscapedPrompt):
            return await self._dispatch_send(
                agent_id,
                parsed.raw,
                wait,
                timeout_sec,
                interrupt,
                payload=TurnDispatchPayload(
                    input_items=[{"type": "text", "text": parsed.unescaped}]
                ),
            )
        if isinstance(parsed, SkillCandidate):
            return await self._dispatch_send(
                agent_id,
                parsed.raw_prompt,
                wait,
                timeout_sec,
                interrupt,
                payload=TurnDispatchPayload(skill_candidate=parsed),
            )
        return await self._dispatch_send(agent_id, prompt, wait, timeout_sec, interrupt)

    async def _cmd_new(self, agent_id: Label, raw_args: str) -> Object:
        title = parse_title_args(raw_args, required=False) or ""
        sess = await self.session_create("codex", agent_id, title=title)
        return self._command_result(
            "new",
            raw_args,
            f"已新建会话「{sess['title']}」",
            {"session_id": sess["session_id"], "title": sess["title"]},
        )

    async def _cmd_fork(self, agent_id: Label, raw_args: str) -> Object:
        title = parse_title_args(raw_args, required=False)
        if self.store.agent(agent_id)["status"] == "closed":
            raise HubError("AGENT_CLOSED", "Reopen this agent before forking a session.")

        async def _do_fork(backend, pooled, plan):
            agent = self.store.agent(agent_id, idle=True)
            if agent["status"] == "closed":
                raise HubError("AGENT_CLOSED", "Reopen this agent before forking a session.")
            info = await backend.fork_thread(pooled.rpc, plan, pooled.native_session_id)
            return self.store.fork_session(
                agent_id, agent["active_session_id"], info.thread_id, title=title
            )

        forked = await self.runner.run_with_session(
            self._slot_key(agent_id),
            self.store,
            agent_id,
            "fork",
            _do_fork,
            require_native_session=True,
            verify_file_tools=True,
            evict_after=True,
        )
        self.events.publish_session_changed(
            self.store.paths.key, agent_id, forked["session_id"], "created"
        )
        self._publish_agent_updated(self.store.agent(agent_id))
        return self._command_result(
            "fork",
            raw_args,
            f"已分叉新会话「{forked['title']}」（复制 {forked['copied_turns']} 条只读历史）",
            {
                "session_id": forked["session_id"],
                "title": forked["title"],
                "parent_session_id": forked["parent_session_id"],
                "copied_turns": forked["copied_turns"],
            },
        )

    async def _cmd_undo(self, agent_id: Label, raw_args: str) -> Object:
        n = parse_undo_args(raw_args)
        key = self._slot_key(agent_id)
        if self.runner.slot(key).owner is not None:
            raise HubError("AGENT_BUSY", "该 Agent 正在执行操作，请稍候或先取消当前回合")
        agent = self.store.agent(agent_id, idle=True)
        sid = agent["active_session_id"]
        target_tid = self.store.nth_last_rollback_turn(agent_id, sid, n)
        self.store.rollback_target(agent_id, target_tid)

        res = await self._rollback_codex(agent_id, nth_last=n)
        return self._command_result(
            "undo",
            raw_args,
            f"已撤销 {res['undone_count']} 轮对话，原文已放回输入框",
            {
                "session_id": res["session_id"],
                "turn_id": res["turn_id"],
                "undone_count": res["undone_count"],
                "draft": res["draft"],
            },
        )

    async def _cmd_rename(self, agent_id: Label, raw_args: str) -> Object:
        title = parse_title_args(raw_args, required=True)
        assert title is not None
        agent = self.store.agent(agent_id)
        if agent["status"] == "closed":
            raise HubError("AGENT_CLOSED", "Reopen this agent before renaming a session.")
        key = self._slot_key(agent_id)
        sess = self.store.session(agent_id, agent["active_session_id"])

        renamed: Object | None = None
        if not sess["thread_id"]:

            def _rename_empty() -> Object | None:
                fresh = self.store.agent(agent_id, idle=True)
                if fresh["status"] == "closed":
                    raise HubError("AGENT_CLOSED", "Reopen this agent before renaming a session.")
                fresh_sess = self.store.session(agent_id, fresh["active_session_id"])
                if fresh_sess["thread_id"]:
                    return None
                return self.store.rename_session(agent_id, fresh_sess["session_id"], title)

            renamed = await self.runner.run_exclusive(
                key, "rename", _rename_empty, evict_process=False
            )

        if renamed is None:

            async def _do_rename(backend, pooled, _plan):
                fresh = self.store.agent(agent_id, idle=True)
                if fresh["status"] == "closed":
                    raise HubError("AGENT_CLOSED", "Reopen this agent before renaming a session.")
                await backend.rename_thread(pooled.rpc, pooled.native_session_id, title)
                return self.store.rename_session(agent_id, fresh["active_session_id"], title)

            renamed = await self.runner.run_with_session(
                key,
                self.store,
                agent_id,
                "rename",
                _do_rename,
                require_native_session=True,
                evict_after=False,
            )

        self.events.publish_session_changed(
            self.store.paths.key, agent_id, renamed["session_id"], "titled"
        )
        return self._command_result(
            "rename",
            raw_args,
            f"已将会话重命名为「{renamed['title']}」",
            {"session_id": renamed["session_id"], "title": renamed["title"]},
        )

    async def _cmd_model(self, agent_id: Label, raw_args: str) -> Object:
        model_id, req_effort = parse_model_args(raw_args)
        catalog = await self.runner.run_shared_probe(
            self.store.paths.key,
            "models",
            "codex",
            lambda: self.runner._backend_factory(self.store, "codex", agent_id).models(),
        )
        models: list[Object] = list(catalog.get("models", []))
        default_entry = next((m for m in models if m.get("is_default")), None)
        catalog_default_model = default_entry["id"] if default_entry else None
        catalog_default_effort = default_entry.get("default_effort") if default_entry else None

        if model_id is None:
            agent = self.store.agent(agent_id)
            profile = Profile.model_validate(agent["profile"])
            cfg_model = profile.models.get("codex")
            cfg_effort = profile.effort
            pooled = self.runner.pooled_for(self._slot_key(agent_id))
            runtime_model = pooled.runtime_model if pooled is not None else None
            runtime_effort = pooled.runtime_effort if pooled is not None else None
            target_entry = (
                next((m for m in models if m["id"] == cfg_model), None)
                if cfg_model
                else default_entry
            )
            ref_effort = (
                target_entry.get("default_effort") if target_entry else catalog_default_effort
            )
            summary = f"配置：{cfg_model or '跟随目录默认'} / {cfg_effort or '模型默认'}"
            if runtime_model:
                summary += f"；当前线程：{runtime_model}" + (
                    f" / {runtime_effort}" if runtime_effort else ""
                )
            return self._command_result(
                "model",
                raw_args,
                summary,
                {
                    "mode": "get",
                    "configured_model": cfg_model,
                    "configured_effort": cfg_effort,
                    "runtime_model": runtime_model,
                    "runtime_effort": runtime_effort,
                    "catalog_default_model": catalog_default_model,
                    "catalog_default_effort": ref_effort,
                    "models": models,
                },
            )

        entry = next((m for m in models if m["id"] == model_id), None)
        if entry is None:
            raise HubError("MODEL_NOT_FOUND", f"未找到模型 {model_id}，请先执行 /model 查看列表")
        supported_efforts: list[str] = list(entry.get("efforts") or [])
        if req_effort is not None and req_effort not in supported_efforts:
            raise HubError(
                "EFFORT_UNSUPPORTED",
                f"模型 {model_id} 不支持推理强度 {req_effort}，可选："
                f"{', '.join(supported_efforts) or '无'}",
            )

        prev_m, prev_e, new_e, effort_reset = self.store.set_model(
            agent_id,
            "codex",
            model_id,
            req_effort,
            supported_efforts=supported_efforts,
        )
        changed = (prev_m != model_id) or (prev_e != new_e)
        if changed:
            self._publish_agent_updated(self.store.agent(agent_id))
        if not changed:
            summary = f"模型配置未变化：{model_id} / {new_e or '模型默认'}"
        elif effort_reset:
            summary = f"已切换模型为 {model_id}（原推理强度不兼容已重置为默认，下一回合生效）"
        else:
            summary = f"已切换模型为 {model_id} / {new_e or '模型默认'}（下一回合生效）"
        return self._command_result(
            "model",
            raw_args,
            summary,
            {
                "mode": "set",
                "configured_model": model_id,
                "configured_effort": new_e,
                "catalog_default_effort": entry.get("default_effort"),
                "effort_reset": effort_reset,
                "changed": changed,
                "previous_configured_model": prev_m,
                "previous_configured_effort": prev_e,
            },
        )

    async def _cmd_mcp(self, agent_id: Label, raw_args: str) -> Object:
        server_filter = parse_mcp_args(raw_args)
        initial_plan = plan_for(self.store, self.store.agent(agent_id), enforce=False)
        if server_filter is not None and server_filter not in initial_plan.servers:
            raise HubError("MCP_NOT_ALLOWED", f"{server_filter} 未挂载到当前 Agent")

        async def _inspect(backend, pooled, plan) -> tuple[Plan, list[Object]]:
            entries = await backend.mcp_status(pooled.rpc, pooled.native_session_id)
            return plan, entries

        out_plan, live_entries = await self.runner.run_with_session(
            self._slot_key(agent_id),
            self.store,
            agent_id,
            "inspect",
            _inspect,
            require_native_session=False,
            verify_file_tools=False,
            evict_after=False,
        )
        if server_filter is not None and server_filter not in out_plan.servers:
            raise HubError("MCP_NOT_ALLOWED", f"{server_filter} 未挂载到当前 Agent")

        live_by_name = {e["name"]: e for e in live_entries if isinstance(e.get("name"), str)}
        target_names = [server_filter] if server_filter is not None else list(out_plan.servers)
        servers: list[Object] = []
        for name in target_names:
            spec = out_plan.servers[name]
            cfg_tools = spec.get("enabled_tools")
            entry = live_by_name.get(name)
            if entry is not None:
                raw_tools = entry.get("tools")
                live_tools: list[str] | None = (
                    sorted(t for t in raw_tools if allowed(spec, t))
                    if isinstance(raw_tools, dict)
                    else None
                )
                runtime_status = entry.get("runtimeStatus")
                auth_status = entry.get("authStatus")
                tools_error = entry.get("toolsError")
            else:
                live_tools = None
                runtime_status = None
                auth_status = None
                tools_error = None
            servers.append(
                {
                    "name": name,
                    "configured_tools": list(cfg_tools) if cfg_tools is not None else None,
                    "live_tools": live_tools,
                    "runtime_status": runtime_status,
                    "auth_status": auth_status,
                    "tools_error": tools_error,
                }
            )
        summary = f"当前挂载 {len(servers)} 个 MCP 服务（文件工具：{out_plan.file_tools}）"
        return self._command_result(
            "mcp",
            raw_args,
            summary,
            {"live": True, "file_tools": out_plan.file_tools, "servers": servers},
        )

    async def agent_wait(
        self, backend: Engine, agent_id: Label, turn_id: Label, timeout_sec: Timeout = 120
    ):
        return await self.runner.wait_turn(
            self._slot_key(agent_id), self.store, agent_id, turn_id, timeout_sec
        )

    async def agent_cancel(self, backend: Engine, agent_id: Label, turn_id: Label | None = None):
        key = self._slot_key(agent_id)
        slot = self.runner.slot(key)
        owner = slot.owner
        active_in_runner = owner.turn_id if owner and owner.is_turn else None
        active_in_db = self.store.agent(agent_id)["active_turn_id"]
        active = active_in_runner or active_in_db
        if turn_id and active != turn_id:
            raise HubError("TURN_NOT_RUNNING", "That turn is no longer active.")
        cancelled = await self.runner.request_cancel(
            key,
            persist_cancel=lambda tid: self.store.cancel(agent_id, tid) if tid else None,
        )
        if cancelled is None and active_in_db:
            cancelled = self.store.cancel(agent_id, turn_id)
        return {"cancel_requested": cancelled}

    def agent_messages(
        self,
        backend: Engine,
        agent_id: Label,
        session_id: Label | None = None,
        turn_id: Label | None = None,
        limit: Annotated[int, Field(ge=1, le=10000)] = 200,
        include_trace: TraceMode = True,
        before: Label | None = None,
    ):
        raw = self.store.messages(
            agent_id, session_id, turn_id, limit, include_trace, before=before
        )
        overlaid, meta = self.runner.overlay_messages_sync(
            self._slot_key(agent_id), raw, include_trace=include_trace
        )
        return {**overlaid, **meta}

    async def agent_close(self, backend: Engine, agent_id: Label):
        result = await self.runner.run_exclusive(
            self._slot_key(agent_id),
            "lifecycle",
            lambda: self.store.lifecycle(agent_id, "close"),
            evict_process=True,
        )
        self._publish_agent_updated(result)
        return result

    async def agent_reopen(self, backend: Engine, agent_id: Label):
        result = await self.runner.run_exclusive(
            self._slot_key(agent_id),
            "lifecycle",
            lambda: self.store.lifecycle(agent_id, "reopen"),
            evict_process=True,
        )
        self._publish_agent_updated(result)
        return result

    async def agent_delete(self, backend: Engine, agent_id: Label):
        before: dict[str, Object] = {}

        def _delete():
            before["agent"] = self.store.agent(agent_id)
            return self.store.lifecycle(agent_id, "delete")

        result = await self.runner.run_exclusive(
            self._slot_key(agent_id),
            "lifecycle",
            _delete,
            evict_process=True,
        )
        if "agent" in before:
            self._publish_agent_updated(before["agent"], deleted=True)
        return result

    def session_list(self, backend: Engine, agent_id: Label):
        return {**self.store.sessions(agent_id), **self.events.sync_meta()}

    async def session_create(self, backend: Engine, agent_id: Label, title: str = ""):
        result = await self.runner.run_exclusive(
            self._slot_key(agent_id),
            "switch",
            lambda: self.store.activate(agent_id, title=title),
            evict_process=True,
        )
        self.events.publish_session_changed(
            self.store.paths.key, agent_id, result["session_id"], "created"
        )
        self._publish_agent_updated(self.store.agent(agent_id))
        return result

    async def session_switch(self, backend: Engine, agent_id: Label, session_id: Label):
        result = await self.runner.run_exclusive(
            self._slot_key(agent_id),
            "switch",
            lambda: self.store.activate(agent_id, session_id),
            evict_process=True,
        )
        self.events.publish_session_changed(
            self.store.paths.key, agent_id, result["session_id"], "switched"
        )
        self._publish_agent_updated(self.store.agent(agent_id))
        return result

    async def session_compact(
        self, backend: Engine, agent_id: Label, wait: bool = True, timeout_sec: Timeout = 120
    ):
        with self.runner.track_mutation():
            _, _, digest = await self._verify_stable_plan(
                lambda: self.store.agent(agent_id),
                full_verify=False,
                retry_message="压缩前权限配置连续变更，未派发回合，请重试",
            )
        key = self._slot_key(agent_id)
        dispatched = await self.runner.dispatch_turn(
            key,
            self.store,
            agent_id,
            "",
            "compact",
            source=_SOURCE.get(),
            verified_myai_digest=digest,
        )
        if not wait:
            return {
                "agent_id": agent_id,
                "turn_id": dispatched["turn_id"],
                "action": "compact",
                "status": "running",
                "source": _SOURCE.get(),
            }
        return await self.runner.wait_turn(
            key, self.store, agent_id, dispatched["turn_id"], timeout_sec
        )

    async def _rollback_codex(
        self,
        agent_id: Label,
        *,
        turn_id: Label | None = None,
        nth_last: int | None = None,
    ) -> Object:
        async def _rollback():
            target_id = turn_id
            if target_id is None:
                assert nth_last is not None
                agent = self.store.agent(agent_id, idle=True)
                target_id = self.store.nth_last_rollback_turn(
                    agent_id, agent["active_session_id"], nth_last
                )
            row = self.store.rollback_target(agent_id, target_id)
            try:
                plan = plan_for(self.store, self.store.agent(agent_id))
                cli = self.runner._backend_factory(self.store, "codex", agent_id)
                branch = await _await_cancellable(
                    cli.rewind(plan, row["previous"], row["native_turn"]),
                    self.runner.shutdown_event,
                )
                if self.runner.shutting_down:
                    raise HubError("SERVICE_DRAINING", "服务正在停机，回退已中止，原对话保持不变")
                undone_count = self.store.restore(row, branch)
                return {
                    "session_id": row["session_id"],
                    "draft": row["prompt"],
                    "turn_id": target_id,
                    "undone_count": undone_count,
                }
            except asyncio.CancelledError:
                if self.runner.shutting_down:
                    raise HubError(
                        "SERVICE_DRAINING", "服务正在停机，回退已中止，原对话保持不变"
                    ) from None
                raise
            except HubError as exc:
                if self.runner.shutting_down or exc.code == "SERVICE_DRAINING":
                    raise HubError(
                        "SERVICE_DRAINING", "服务正在停机，回退已中止，原对话保持不变"
                    ) from exc
                raise HubError(
                    "ROLLBACK_UNAVAILABLE", f"codex 无法回退，对话保持原状。{exc}"
                ) from exc

        result = await self.runner.run_exclusive(
            self._slot_key(agent_id),
            "rollback",
            _rollback,
            evict_process=True,
        )
        self.events.publish_session_changed(
            self.store.paths.key, agent_id, result["session_id"], "rolled_back"
        )
        self._publish_agent_updated(self.store.agent(agent_id))
        return result

    async def session_rollback(self, backend: Engine, agent_id: Label, turn_id: Label):
        # Decision #26: AGY no longer forks per turn or supports rollback; one Agent = one native session.
        if backend == "agy":
            raise HubError("ROLLBACK_UNAVAILABLE", "AGY 不支持回退，每个 Agent 对应一个原生会话。")
        res = await self._rollback_codex(agent_id, turn_id=turn_id)
        return {
            "session_id": res["session_id"],
            "draft": res["draft"],
            "turn_id": res["turn_id"],
        }

    def mcp_catalog(self, backend: Engine):
        catalog, _ = read_catalog(self.store.paths.project)
        names = permitted_servers(self.store.settings())
        return {"servers": [n for n in catalog if names is None or n in names]}

    async def mcp_tools(self, backend: Engine, server: Label):
        if server not in self.mcp_catalog(backend)["servers"]:
            raise HubError("MCP_NOT_ALLOWED", f"{server} 不在可选列表")
        tools = await self.operator_tools(server)
        allow = self.store.settings().permissions.mcp_tools.get(server)
        return {"tools": [t for t in tools if allow is None or t in allow]}

    async def operator_tools(self, server):
        catalog, _ = read_catalog(self.store.paths.project)
        if server not in catalog:
            raise HubError("MCP_NOT_FOUND", "请指定项目内的 MCP 名称")
        return await discover(server, catalog[server])

    async def operator_preview(self, body):
        """Display hints only. Creation and dispatch always resolve their own policy."""
        try:
            preview = ToolPreview.model_validate(body)
        except ValidationError as exc:
            raise validation(exc) from exc
        name = preview.server
        settings = Settings() if preview.operator_mode else self.store.settings()
        acl = narrow(settings.permissions, preview.role)
        selected = permitted_servers(settings)
        outside = (selected is not None and name not in selected) or (
            acl.mcp_servers is not None and name not in acl.mcp_servers
        )
        if outside and not preview.operator_mode:
            return {"tools": [], "allowed": []}
        tools = await self.operator_tools(name)
        if outside:
            return {"tools": tools, "allowed": []}
        spec = mount_tools(name, {"enabled_tools": tools}, acl, preview.deny_write)
        return {"tools": tools, "allowed": spec["enabled_tools"] if spec else []}

    def mcp_status(self, backend: Engine, agent_id: Label):
        return self.agent_get(backend, agent_id)["effective"]

    async def mcp_restrict(self, backend: Engine, agent_id: Label, permissions: Permissions):
        def _restrict():
            with self.store.write():
                agent = self.store.agent(agent_id, idle=True)
                p = Profile.model_validate(agent["profile"])
                p.permissions = narrow(p.permissions, permissions)
                agent["profile"] = p.model_dump()
                plan = plan_for(self.store, agent, enforce=False)
                self.store.set_profile(agent_id, agent["profile"])
            return agent, plan.public()

        updated_agent, public = await self.runner.run_exclusive(
            self._slot_key(agent_id),
            "restrict",
            _restrict,
            evict_process=True,
        )
        self._publish_agent_updated(updated_agent)
        return public

    def hub_status(self, backend: Engine):
        return {
            "project": self.store.paths.project.name,
            "backend": backend,
            "settings": self.store.settings().model_dump(),
        }

    async def hub_models(self, backend: Engine):
        return await driver(self.store, backend).models()

    async def hub_usage(self, backend: Engine):
        data = await driver(self.store, backend).usage()
        return {**data, "updated_at": int(time.time())}

    def hub_settings(self, backend: Engine):
        return {"settings": self.store.settings().model_dump(), "builtins": BUILTINS, "safe": SAFE}

    def hub_preset_list(self, backend: Engine):
        return {"presets": self.store.presets()}

    def _validate_preset_prompt(self, backend: Engine, profile: Profile):
        settings = self.store.settings()
        validate_prompt(
            backend,
            profile.system_prompt,
            mode=profile.mode or settings.mode,
            mcp_only=settings.mcp_only,
        )

    async def hub_preset_create(self, backend: Engine, profile: Profile):
        self._validate_preset_prompt(backend, profile)
        return await self.access.presets(lambda: self.store.save(profile))

    async def hub_preset_update(self, backend: Engine, preset_id: Label, profile: Profile):
        self._validate_preset_prompt(backend, profile)
        return await self.access.presets(lambda: self.store.save(profile, preset_id), preset_id)

    def hub_preset_delete(self, backend: Engine, preset_id: Label):
        return self.store.delete(preset_id)

    async def hub_preset_import(self, backend: Engine):
        entries = claude_presets.discover()
        return await self.access.presets(lambda: self.store.import_all(entries))

    async def operator_preset(self, op: str, body: Object):
        """Global changes are explicit console actions, outside the project MCP surface."""
        if self.runner.draining:
            raise HubError("SERVICE_DRAINING", "服务正在排空或停机，暂不接受新变更。")
        if op == "preset_import":
            entries = claude_presets.discover()
            return await self.access.presets(lambda: self.store.import_all(entries, operator=True))
        try:
            pid = TypeAdapter(Label).validate_python(body.get("preset_id"), strict=True)
            if op == "preset_delete":
                return self.store.delete(pid, shared=True)
            if op == "preset_update":
                profile = Profile.model_validate(body.get("profile"))
                self._validate_preset_prompt("agy", profile)
                return await self.access.presets(
                    lambda: self.store.save(profile, pid, shared=True), pid
                )
        except ValidationError as exc:
            raise validation(exc) from exc
        raise HubError("INVALID_OPERATION", "不支持的全局预设操作")

    async def sync_roles_report(
        self, *, check=False, accept_existing=False, keep_custom=False
    ) -> Object:
        roles = claude_presets.installed_roles()
        if keep_custom:
            with self.store.write() as transaction:
                settings = self.store.settings()
                previous = self.access.preset_snapshot()
                self.store.db.execute("SAVEPOINT sync_preview")
                changed, conflicts = self.store.sync_roles(
                    check=False, accept_existing=False, keep_custom=True, roles=roles
                )
                saved = [
                    p
                    for p in self.store.presets()
                    if p["scope"] == "global" and p["name"] in changed
                ]
                widened_rows = self.access.preset_widening(saved, settings, previous)
                skipped = {row["name"]: added for row, added in widened_rows}
                if check:
                    changed = [name for name in changed if name not in skipped]
                    transaction.rollback()
                elif skipped:
                    self.store.db.execute("ROLLBACK TO SAVEPOINT sync_preview")
                    self.store.db.execute("RELEASE SAVEPOINT sync_preview")
                    safe_roles = {k: v for k, v in roles.items() if k not in skipped}
                    changed, conflicts = self.store.sync_roles(
                        check=False, accept_existing=False, keep_custom=True, roles=safe_roles
                    )
                else:
                    self.store.db.execute("RELEASE SAVEPOINT sync_preview")
            return {"changed": changed, "conflicts": conflicts, "skipped_widening": skipped}

        if check:
            changed, conflicts = self.store.sync_roles(
                check=True, accept_existing=accept_existing, keep_custom=False, roles=roles
            )
            return {"changed": changed, "conflicts": conflicts, "skipped_widening": {}}

        def apply():
            changed, conflicts = self.store.sync_roles(
                check=False, accept_existing=accept_existing, keep_custom=False, roles=roles
            )
            wrote = not conflicts or accept_existing
            saved = (
                [p for p in self.store.presets() if p["scope"] == "global" and p["name"] in changed]
                if wrote
                else []
            )
            return {"presets": saved, "changed": changed, "conflicts": conflicts}

        result = await self.access.presets(apply)
        return {
            "changed": result["changed"],
            "conflicts": result["conflicts"],
            "skipped_widening": {},
        }

    async def sync_roles(self, *, check=False, accept_existing=False, keep_custom=False):
        report = await self.sync_roles_report(
            check=check, accept_existing=accept_existing, keep_custom=keep_custom
        )
        return report["changed"], report["conflicts"]

    async def operator(
        self,
        settings: Object | None = None,
        *,
        on_configured: Callable[[], None] | None = None,
    ):
        # Deliberately outside OPS. The operator owns the global ceiling, never the MCP caller.
        if settings is not None:
            if self.runner.draining:
                raise HubError("SERVICE_DRAINING", "服务正在排空或停机，暂不接受新变更。")
            try:
                await self.access.configure(Settings.model_validate(settings))
            except ValidationError as exc:
                raise validation(exc) from exc
            await self.runner.evict_all_idle()
            if on_configured is not None:
                on_configured()
            else:
                self.publish_project_summaries()
        catalog, catalog_error = {}, None
        try:
            catalog, _ = read_catalog(self.store.paths.project)
        except HubError as exc:
            catalog_error = exc.payload()
        result: Object = {
            **self.hub_settings("agy"),
            "servers": list(catalog),
            "project": self.store.paths.project.name,
        }
        if catalog_error:
            result["catalog_error"] = catalog_error
            result["warnings"] = [catalog_error["message"]]
        return result
