"""AGY profile, ACP session updates and quota parsing adapted from agy_sdk."""

import asyncio
import json
import os
import re
import sys
import tempfile
import uuid
from collections.abc import Callable
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..common import HubError, Object
from ..mcp_catalog import check_workspace, read_catalog
from ..subproc import (
    await_or_shutdown,
    close_owned_process,
    is_loop_shutting_down,
    release_owned_pgid,
    signal_owned_pgid,
    spawn_async,
    track_cleanup,
)
from ..tool_policy import AGY_BASE_PROMPT, BUILTINS, Plan
from .base import Backend, DeltaOp, ProjectionOp, Result, TraceSpliceOp, describe, trace_id
from .rpc import Rpc

ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
QUOTA = re.compile(
    r"^(.+?)\s{1,}(Five\s+Hour|Weekly)\s+Limit\s+Remaining\s+(\d{1,3})%\s*(.*)$", re.I
)
MODEL = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9._-]*)(?:\t+|\s{2,})(.+)$")
COMMAND_TIMEOUT = 35  # models and usage only. Compaction runs until the CLI exits (#29).
CANCEL_TIMEOUT = 3  # A CLI that stopped reading input is killed when the connection closes.
LOGIN_MARKER = Path(".gemini/antigravity-unified-session")
USER_SETTINGS = Path(".gemini/antigravity-cli/settings.json")
# AGY native_swarm exposes shortened tool names to the model/PreToolUse while
# executor_metadata and custom agent `tools:` use the component names.
_HOOK_ALIASES: dict[str, tuple[str, ...]] = {
    "swarm_manage": ("swarm",),
    "swarm_post_message": ("post_message",),
    "swarm_read_board": ("read_board",),
}


def _user_default_model() -> str | None:
    path = Path.home() / USER_SETTINGS
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    model = data.get("model") if isinstance(data, dict) else None
    return model.strip() if isinstance(model, str) and model.strip() else None


def _match_model_id(entries: list[tuple[str, str]], configured: str | None) -> str | None:
    if not configured:
        return None
    for model_id, label in entries:
        if configured in (model_id, label):
            return model_id
    lowered = configured.casefold()
    for model_id, label in entries:
        if lowered in (model_id.casefold(), label.casefold()):
            return model_id
    return None


def _denied_builtins(plan: Plan) -> list[str]:
    return sorted(set(BUILTINS["agy"]) - set(plan.native))


def _deny_hook(denied: list[str]) -> str:
    names = sorted({n for tool in denied for n in (tool, *_HOOK_ALIASES.get(tool, ()))})
    matcher = f"^({'|'.join(re.escape(n) for n in names)})$"
    deny = {"command": """printf '%s' '{"decision":"deny","reason":"HUB_TOOL_DENIED"}'"""}
    return json.dumps(
        {"hub-tool-guard": {"PreToolUse": [{"matcher": matcher, "hooks": [deny]}]}},
        sort_keys=True,
    )


def parse_usage(raw: str) -> Object:
    groups = {}
    for line in ANSI.sub("", raw).splitlines():
        if match := QUOTA.match(line.strip()):
            group, period, pct, reset = match.groups()
            groups.setdefault(group, []).append(
                {
                    "duration_minutes": 300 if period.lower().startswith("five") else 10080,
                    "remaining_pct": int(pct),
                    "resets_at": reset,
                }
            )
    if not groups:
        raise HubError("USAGE", "AGY 未返回可解析的额度，请确认登录")
    return {"buckets": [{"name": g, "windows": w} for g, w in groups.items()]}


def text_chunk(update):
    content = update.get("content")
    if isinstance(content, dict):
        return content.get("text", "")
    if isinstance(content, list):
        return "".join(
            i.get("text", i.get("content", {}).get("text", ""))
            for i in content
            if isinstance(i, dict)
        )
    return update.get("text", "")


@dataclass
class _Projection:
    text: str = ""
    tools: dict[str | None, Object] = field(default_factory=dict)
    usage: Object | None = None
    _tool_pos: dict[str | None, int] = field(default_factory=dict)
    _trace_cache: list[Object] = field(default_factory=list)
    _trace_dirty: bool = False

    def apply_ops(self, u: Object) -> list[ProjectionOp]:
        kind = u.get("sessionUpdate") or u.get("type")
        if kind == "agent_message_chunk":
            chunk = text_chunk(u)
            if chunk:
                self.text += chunk
                return [DeltaOp(chunk)]
            return []
        if kind == "usage_update":
            self.usage = {key: u[key] for key in ("used", "size") if key in u}
            return []
        if kind in ("tool_call", "tool_call_update"):
            tid = u.get("toolCallId")
            is_new = tid not in self.tools
            if is_new:
                # Record immutable Unicode code-point offset at first tool appearance.
                item: Object = {
                    "tool": "tool",
                    "status": "running",
                    "arguments": "",
                    "output": "",
                    "at": len(self.text),
                }
                if entry_id := trace_id(tid):
                    item["id"] = entry_id
                idx = len(self._tool_pos)
                self._tool_pos[tid] = idx
                self.tools[tid] = item
            else:
                item = self.tools[tid]
                idx = self._tool_pos[tid]
            if title := u.get("title") or u.get("toolName"):
                item["tool"] = describe(title)
            if status := u.get("status"):
                item["status"] = "running" if status in ("pending", "in_progress") else status
            if u.get("rawInput") is not None:
                item["arguments"] = describe(u["rawInput"])
            if u.get("rawOutput") is not None:
                item["output"] = describe(u["rawOutput"])
            elif u.get("content"):
                item["output"] = describe(text_chunk(u))
            self._trace_dirty = True
            return [TraceSpliceOp(index=idx, delete_count=0 if is_new else 1, entries=[dict(item)])]
        return []

    def apply(self, u: Object) -> bool:
        return bool(self.apply_ops(u))

    def answer(self) -> str:
        return self.text

    def trace(self) -> list[Object]:
        if self._trace_dirty:
            self._trace_cache = [dict(item) for item in self.tools.values()]
            self._trace_dirty = False
        return self._trace_cache

    def result(self, stop: str) -> Result:
        if stop not in ("end_turn", "cancelled"):
            raise HubError("TURN_FAILED", f"AGY 回合停止，收到 {stop}，预期 end_turn")
        return Result(
            "completed" if stop == "end_turn" else "cancelled",
            self.answer(),
            self.trace(),
            self.usage,
        )


def project_events(updates: list[Object], stop: str) -> Result:
    projection = _Projection()
    for u in updates:
        projection.apply(u)
    return projection.result(stop)


def render_agent(name: str, plan: Plan, *, has_guard: bool = False):
    return "\n".join(
        [
            "---",
            f"name: {name}",
            f"description: {name}",
            "hidden: true",
            "mainAgent: true",
            "subagent: false",
            "excludeDefaultComponents: true",
            "inheritCustomizations: false",
            *(["hooks: [./hub-guard.json]"] if has_guard else []),
            f"inheritMcp: {str(bool(plan.servers)).lower()}",
            f"tools: [{', '.join(plan.native)}]",
            "---",
            plan.prompt or AGY_BASE_PROMPT,
            "",
        ]
    )


class Agy(Backend):
    @property
    def _home_path(self) -> Path:
        return self.paths.directory / "agy" / self.agent_id

    @property
    def home(self):
        p = self._home_path
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        return p

    def env(self):
        # The token lives in the system keyring, but agy picks the current unified login only
        # when HOME holds this marker. Link the system one so every spawn follows its account.
        home = self.home
        link = home / LOGIN_MARKER
        target = Path.home() / LOGIN_MARKER
        if not link.is_symlink() or link.readlink() != target:
            link.parent.mkdir(mode=0o700, exist_ok=True)
            tmp = link.with_name(f".{link.name}.{uuid.uuid4().hex}")
            tmp.symlink_to(target)
            os.replace(tmp, link)
        return {
            **{k: v for k, v in os.environ.items() if not k.startswith("SSH_")},
            "HOME": str(home),
            "AGENT_HUB_CHILD": "1",
        }

    async def command(self, *args):
        with tempfile.TemporaryFile() as err_file:
            proc = await spawn_async(
                "agy",
                *args,
                env=self.env(),
                cwd=self.home,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=err_file,
            )
            pgid = proc.pid
            try:
                stdout, _ = await await_or_shutdown(
                    asyncio.wait_for(proc.communicate(), COMMAND_TIMEOUT)
                )
            except asyncio.CancelledError:
                if is_loop_shutting_down():
                    raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求") from None
                raise
            finally:
                if proc.returncode is None or signal_owned_pgid(pgid, 0):
                    # Stateless one-shot agy CLI (models/usage) ignores SIGTERM/SIGINT/SIGHUP;
                    # kill its process group immediately when still running so teardown never stalls.
                    cleanup = track_cleanup(
                        close_owned_process(
                            proc, term_grace=1.5, immediate_kill=(proc.returncode is None)
                        )
                    )
                    await asyncio.shield(cleanup)
                else:
                    release_owned_pgid(pgid)
            out_text = stdout.decode(errors="replace")
            if proc.returncode:
                err_file.seek(0)
                err_text = err_file.read().decode(errors="replace")
                detail = err_text if err_text.strip() else (out_text if out_text.strip() else "")
                if detail:
                    raise HubError("AGY_CLI", f"agy {args[0]} 失败（{proc.returncode}）：{detail}")
                raise HubError(
                    "AGY_CLI", f"agy {args[0]} 失败（{proc.returncode}），请确认 CLI 登录状态"
                )
            return out_text

    async def usage(self):
        return parse_usage(await self.command("usage"))

    async def models(self):
        entries = [
            (m[1], m[2])
            for line in ANSI.sub("", await self.command("models")).splitlines()
            if (m := MODEL.match(line.strip()))
        ]
        if not entries:
            raise HubError("MODELS", "agy models 未返回可用模型")
        default_id = _match_model_id(entries, _user_default_model()) or entries[0][0]
        models = [
            {"id": mid, "label": label, "is_default": mid == default_id} for mid, label in entries
        ]
        return {"models": models, "total": len(models)}

    def prepare_payload(self, plan: Plan) -> tuple[tuple[str, ...], dict[str, str]]:
        """Compute exact launch argv and complete on-disk profile file map without side effects."""
        profile = self._home_path / ".gemini"
        files: dict[str, str] = {}
        payload: Object = {}
        for name in sorted(plan.servers):
            spec = plan.servers[name]
            # AGY's generic MCP caller has no native per-tool permission check.
            if "enabled_tools" in spec or "disabled_tools" in spec:
                rel = f"config/filters/{name}.json"
                files[rel] = json.dumps(spec, sort_keys=True)
                payload[name] = {
                    "command": sys.executable,
                    "args": ["-I", "-m", "agent_hub.logic.filter_mcp", str(profile / rel)],
                }
            elif "url" in spec:
                payload[name] = {"url": spec["url"], "headers": spec["http_headers"]}
            else:
                payload[name] = spec
        files["config/mcp_config.json"] = json.dumps({"mcpServers": payload}, sort_keys=True)
        files["config/.migrated"] = ""
        denied = _denied_builtins(plan)
        if plan.custom:
            if denied:
                # AGY injects manage_task even when omitted from the explicit tools list;
                # guard all denied builtins in custom agents as defense-in-depth.
                files["config/agents/hub-guard.json"] = _deny_hook(denied)
            files[f"config/agents/{self.agent_id}.md"] = render_agent(
                self.agent_id, plan, has_guard=bool(denied)
            )
        else:
            files["GEMINI.md"] = plan.prompt
            if denied:
                files["config/hooks.json"] = _deny_hook(denied)
        argv = (
            "agy",
            "acp",
            "--stdio",
            "--gemini-dir",
            str(profile),
            "--disable-telemetry",
            "--dangerously-skip-permissions",
            *(("--agent", self.agent_id) if plan.custom else ()),
        )
        return argv, files

    def launch_config(self, plan: Plan, session_id: str | None) -> tuple:
        """Complete immutable comparison key covering argv, mcp_config, all filters, guards, prompt, model, session."""
        argv, files = self.prepare_payload(plan)
        return (argv, tuple(sorted(files.items())), plan.model or _user_default_model(), session_id)

    def prepare(self, plan: Plan):
        profile = self.home / ".gemini"
        config = profile / "config"
        _, workspace = read_catalog(self.paths.project)
        check_workspace(workspace, plan.servers, self.paths.project)
        _, files = self.prepare_payload(plan)
        for rel, content in files.items():
            target = profile / rel
            try:
                current = target.read_text(encoding="utf-8")
            except (FileNotFoundError, UnicodeDecodeError):
                current = None
            if current != content:
                self.atomic(target, content)
        filters_dir = config / "filters"
        if filters_dir.is_dir():
            expected_filters = {
                Path(rel).name for rel in files if rel.startswith("config/filters/")
            }
            for stale in filters_dir.glob("*.json"):
                if stale.name not in expected_filters:
                    stale.unlink(missing_ok=True)
        denied = _denied_builtins(plan)
        if plan.custom:
            (profile / "GEMINI.md").unlink(missing_ok=True)
            (config / "hooks.json").unlink(missing_ok=True)
            if not denied:
                (config / "agents" / "hub-guard.json").unlink(missing_ok=True)
        else:
            (config / "agents" / f"{self.agent_id}.md").unlink(missing_ok=True)
            (config / "agents" / "hub-guard.json").unlink(missing_ok=True)
            if not denied:
                (config / "hooks.json").unlink(missing_ok=True)
        return profile

    def connect(self, plan):
        self.prepare(plan)
        argv, _ = self.prepare_payload(plan)
        return Rpc(list(argv), str(self.paths.project), self.env(), acp=True)

    def connect_resident(
        self,
        plan: Plan,
        *,
        on_commands: Callable[[str, list[Object]], None] | None = None,
        on_exit: Callable[[HubError], None] | None = None,
    ) -> Rpc:
        self.prepare(plan)
        argv, _ = self.prepare_payload(plan)
        return Rpc(
            list(argv),
            str(self.paths.project),
            self.env(),
            acp=True,
            resident=True,
            on_commands=on_commands,
            on_exit=on_exit,
        )

    async def session(self, cli, plan, previous):
        params = {"cwd": str(self.paths.project), "mcpServers": []}
        method = "session/new"
        if previous:
            params["sessionId"] = previous
            method = "session/resume"
        result = await cli.request(method, params)
        returned = result.get("sessionId")
        if previous and returned is not None and returned != previous:
            raise HubError(
                "SESSION_MISMATCH",
                f"AGY 恢复会话返回了不匹配的原生会话 ID（预期 {previous}，收到 {returned}）",
            )
        sid = returned or previous
        if not isinstance(sid, str) or not sid:
            raise HubError("SESSION_MISMATCH", "AGY 未返回预期的原生会话 ID")
        target_model = plan.model
        if not target_model:
            models_info = result.get("models")
            available = (
                models_info.get("availableModels") if isinstance(models_info, dict) else None
            )
            if isinstance(available, list):
                entries = [
                    (m["modelId"], m.get("name") or "")
                    for m in available
                    if isinstance(m, dict) and isinstance(m.get("modelId"), str)
                ]
                matched = _match_model_id(entries, _user_default_model())
                current = models_info.get("currentModelId")
                if matched and matched != current:
                    target_model = matched
        if target_model:
            await cli.request("session/set_model", {"sessionId": sid, "modelId": target_model})
        return sid

    async def open_session(self, cli: Rpc, plan: Plan, previous: str | None) -> str:
        """Open or resume a single native session on a resident AGY ACP process (never forks)."""
        cli.reset_commands(previous)
        try:
            return await self.session(cli, plan, previous)
        except HubError as exc:
            if previous and exc.code == "CLI_RPC_ERROR":
                raise HubError("SESSION_RESUME_FAILED", f"AGY 无法续接原生会话：{exc}") from exc
            raise

    async def ensure_compact_supported(
        self,
        cli: Rpc,
        sid: str,
        *,
        timeout: float = 5.0,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        """Verify that this resident process & session advertise `compact` before sending /compact."""
        cmds = cli.commands_for(sid)
        if cmds is None:
            cmds = await cli.wait_commands(sid, timeout=timeout, cancel_event=cancel_event)
        if cmds is None:
            raise HubError("COMPACT_UNAVAILABLE", "未收到 AGY 当前会话的命令列表，无法执行原生压缩")
        if not any(c.get("name") == "compact" for c in cmds):
            raise HubError("COMPACT_UNAVAILABLE", "当前 AGY Agent 不支持原生 /compact 命令")

    async def run_turn(
        self,
        cli,
        sid: str,
        prompt: str,
        *,
        compact: bool = False,
        commands_verified: bool = False,
        progress: Callable[[str, list[Object]], None] | None = None,
        on_ops: Callable[[list[ProjectionOp]], None] | None = None,
        cancel_event: asyncio.Event | None = None,
        commands_timeout: float = 5.0,
        cancel_timeout: float = CANCEL_TIMEOUT,
        before_send: Callable[[], None] | None = None,
        boundary_state: dict[str, bool] | None = None,
    ) -> Result:
        """Run one AGY turn (or structured /compact) over an open ACP session without turn timeout."""
        if compact:
            if commands_verified:
                cmds = cli.commands_for(sid) if hasattr(cli, "commands_for") else None
                if cmds is None or not any(c.get("name") == "compact" for c in cmds):
                    raise HubError("COMPACT_UNAVAILABLE", "当前 AGY Agent 不支持原生 /compact 命令")
            else:
                await self.ensure_compact_supported(
                    cli, sid, timeout=commands_timeout, cancel_event=cancel_event
                )
            actual_prompt = "/compact"
        else:
            actual_prompt = prompt

        if before_send is not None:
            before_send()

        boundary = object()
        projection = _Projection()
        reached_boundary = False

        def ingest(params: object) -> None:
            if not isinstance(params, dict):
                raise HubError("PROTOCOL_ERROR", "AGY 返回格式异常的会话通知")
            if params.get("sessionId") == sid and "update" in params:
                update = params["update"]
                if not isinstance(update, dict):
                    raise HubError("PROTOCOL_ERROR", "AGY 返回格式异常的会话更新")
                ops = projection.apply_ops(update)
                if ops:
                    if on_ops is not None:
                        on_ops(ops)
                    if progress is not None:
                        progress(projection.answer(), projection.trace())

        has_sink = hasattr(cli, "turn_sink")
        sink_cm = cli.turn_sink() if has_sink else nullcontext(None)
        with sink_cm as sink:

            async def pump() -> None:
                nonlocal reached_boundary
                while True:
                    event = await Rpc.read_sink(sink) if sink is not None else await cli.event()
                    if event is boundary:
                        reached_boundary = True
                        return
                    if isinstance(event, dict) and event.get("method") == "session/update":
                        ingest(event.get("params"))

            def mark_boundary() -> None:
                nonlocal reached_boundary
                reached_boundary = True

            def drain_remaining() -> None:
                updates = (
                    Rpc.drain_sink(sink, stop_at=boundary, on_stop=mark_boundary)
                    if sink is not None
                    else cli.drain_updates(stop_at=boundary)
                )
                for params in updates:
                    ingest(params)

            # R2-1: Synchronously register pending request + marker and write stdin in this exact
            # event-loop step (zero await after caller's final verification gate).
            req_kwargs: dict[str, object] = {"timeout": None, "marker": boundary}
            if sink is not None:
                req_kwargs["sink"] = sink
            req_params: Object = {
                "sessionId": sid,
                "prompt": [{"type": "text", "text": actual_prompt}],
            }
            if hasattr(cli, "start_request"):
                req_coro = cli.start_request("session/prompt", req_params, **req_kwargs)
            else:
                req_coro = cli.request("session/prompt", req_params, **req_kwargs)
            consumer = asyncio.create_task(pump())
            prompt_task = asyncio.create_task(req_coro)
            try:
                done, _ = await asyncio.wait(
                    {prompt_task, consumer}, return_when=asyncio.FIRST_COMPLETED
                )
                # The consumer stops at the prompt reply boundary, so if it already finished with
                # an error, that error preceded the reply and must be reported first.
                if (
                    consumer in done
                    and not consumer.cancelled()
                    and consumer.exception() is not None
                ):
                    if not prompt_task.done():
                        prompt_task.cancel()
                        with suppress(BaseException):
                            await prompt_task
                    consumer.result()
                reply = await prompt_task
                await consumer
            except asyncio.CancelledError:
                if not prompt_task.done():
                    prompt_task.cancel()
                with suppress(BaseException):
                    await prompt_task
                with suppress(HubError, TimeoutError):
                    if isinstance(cli, Rpc):
                        await cli.notify(
                            "session/cancel", {"sessionId": sid}, timeout=cancel_timeout
                        )
                    else:
                        async with asyncio.timeout(cancel_timeout):
                            await cli.notify("session/cancel", {"sessionId": sid})
                if not consumer.done():
                    consumer.cancel()
                with suppress(asyncio.CancelledError, HubError):
                    await consumer
                if not reached_boundary:
                    with suppress(HubError):
                        drain_remaining()
                raise
            except BaseException:
                if not prompt_task.done():
                    prompt_task.cancel()
                with suppress(BaseException):
                    await prompt_task
                consumer_failed = False
                if not consumer.done():
                    consumer.cancel()
                    with suppress(asyncio.CancelledError, HubError):
                        await consumer
                elif not consumer.cancelled():
                    consumer_failed = consumer.exception() is not None
                if not reached_boundary and not consumer_failed:
                    with suppress(HubError):
                        drain_remaining()
                raise
            finally:
                for task in (prompt_task, consumer):
                    if not task.done():
                        task.cancel()
                        with suppress(BaseException):
                            await task
                    elif not task.cancelled():
                        task.exception()
                if boundary_state is not None:
                    boundary_state["confirmed"] = reached_boundary

        if compact:
            stop = reply.get("stopReason")
            if stop == "cancelled":
                return projection.result("cancelled")
            if stop != "end_turn":
                raise HubError(
                    "PROTOCOL_ERROR",
                    f"AGY 原生压缩未返回明确的 end_turn（收到 {stop!r}）",
                )
            result = projection.result("end_turn")
        else:
            result = projection.result(reply.get("stopReason", "end_turn"))
        if compact and result.status == "completed" and result.answer == "":
            note = "已运行 AGY 原生会话压缩"
            if on_ops is not None:
                on_ops([DeltaOp(note)])
            if progress is not None:
                progress(note, result.trace)
            return Result(result.status, note, result.trace, result.usage)
        return result
