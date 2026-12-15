"""App Server adapter, ported from codex-mcp RPC, turn projection and profile isolation."""

import asyncio
import json
import os
from collections.abc import Callable, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..common import HubError, Object
from ..tool_policy import Plan
from .base import (
    AnswerOp,
    Backend,
    DeltaOp,
    ProjectionOp,
    Result,
    TraceSpliceOp,
    describe,
    diff_trace_splice,
    trace_id,
)
from .rpc import Rpc

type _Slot = str | tuple[str, ...]
type _Spec = tuple[_Slot, ...]

# Input/output field projection for all tool-like ThreadItem variants in Codex v2 schema.
# Each slot in a spec is either a single field name or a priority tuple (first non-None wins);
# multiple matched slots are merged into a dict, while a single matched slot keeps its raw value.
_TOOL_FIELDS: dict[str, tuple[_Spec, _Spec]] = {
    "commandExecution": (("command",), ("aggregatedOutput",)),
    "fileChange": ((), ("changes",)),
    "mcpToolCall": (("arguments",), (("error", "result"),)),
    "webSearch": ((("action", "query"),), ("results",)),
    "collabAgentToolCall": ((("prompt", "receiverThreadIds"),), ("agentsStates",)),
    "dynamicToolCall": (("arguments",), ("contentItems",)),
    "imageView": (("path",), ()),
    "imageGeneration": (
        ("revisedPrompt", "inputImages", "transparentBackground"),
        ("failure", "savedPath", "imageMetadata", ("fileId", "result")),
    ),
    "functionCallOutput": ((), ("output",)),
    "sleep": (("durationMs",), ()),
    "subAgentActivity": (("agentPath", "kind", "agentThreadId", "model", "reasoningEffort"), ()),
}
_TOOL_KINDS = frozenset(_TOOL_FIELDS)
_MISSING = object()


def _pick(item: Object, spec: _Spec) -> object:
    picked: list[tuple[str, object]] = []
    for slot in spec:
        keys = (slot,) if isinstance(slot, str) else slot
        for key in keys:
            if key in item and item[key] is not None:
                picked.append((key, item[key]))
                break
    if not picked:
        return _MISSING
    if len(picked) == 1:
        return picked[0][1]
    return dict(picked)


def _tool_entry(item: Object, *, started: bool, previous: Object | None = None) -> Object:
    kind = item["type"]
    in_spec, out_spec = _TOOL_FIELDS[kind]
    raw_in = _pick(item, in_spec)
    raw_out = _pick(item, out_spec)
    # Legacy compatibility: retain isError dict check alongside schema status="failed".
    failed = isinstance(raw_out, dict) and raw_out.get("isError")
    status = "running" if started else ("error" if failed else item.get("status") or "completed")
    arguments = (
        (previous.get("arguments", "") if previous else "")
        if raw_in is _MISSING
        else describe(raw_in)
    )
    output = (
        (previous.get("output", "") if started and previous else "")
        if raw_out is _MISSING
        else describe(raw_out)
    )
    entry_id = trace_id(item.get("id")) or (previous.get("id") if previous else None)
    entry: Object = {
        "kind": kind,
        "tool": item.get("tool")
        or item.get("name")
        or (previous.get("tool") if previous else None)
        or kind,
        "server": item.get("server", previous.get("server", "") if previous else ""),
        "status": status,
        "arguments": arguments,
        "output": output,
    }
    if entry_id:
        entry["id"] = entry_id
    return entry


@dataclass
class _Message:
    key: str
    phase: str | None
    text: str
    seq: int
    item_id: str | None = None
    completed: bool = False
    was_candidate: bool = False


@dataclass
class Turn:
    thread_id: str
    turn_id: str | None = None
    usage: Object | None = None
    error: str = ""
    seen_turn_ids: set[str] | None = None
    on_turn_claimed: Callable[[str], None] | None = None
    _seq: int = 0
    _tools: list[tuple[int, Object]] = field(default_factory=list)
    _tool_index: dict[str, int] = field(default_factory=dict)
    _trace_cache: list[Object] = field(default_factory=list)
    _trace_dirty: bool = False
    _phases: dict[str, str | None] = field(default_factory=dict)
    _msg_seqs: dict[str, int] = field(default_factory=dict)
    _messages: dict[str, _Message] = field(default_factory=dict)
    _completed_ids: set[str] = field(default_factory=set)
    _candidate: _Message | None = None
    _emitted_answer: str = ""
    _emitted_trace: list[Object] = field(default_factory=list)
    _review_text: str = ""
    _failure: str = ""

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _msg_seq(self, key: str) -> int:
        if key not in self._msg_seqs:
            self._msg_seqs[key] = self._next_seq()
        return self._msg_seqs[key]

    @property
    def trace(self) -> list[Object]:
        """Derive process trace deterministically from tools and displaced messages.

        All tool entries and previously displayed non-current candidate messages are kept
        and merged chronologically by first-occurrence order (seq).
        """
        if self._trace_dirty:
            merged: list[tuple[int, Object]] = [(seq, dict(entry)) for seq, entry in self._tools]
            for msg in self._messages.values():
                if msg.was_candidate and msg is not self._candidate and msg.text:
                    entry: Object = {
                        "kind": "message",
                        "tool": "message",
                        "server": "",
                        "status": "completed",
                        "arguments": "",
                        "output": describe(msg.text),
                    }
                    if msg.item_id:
                        entry["id"] = msg.item_id
                    merged.append((msg.seq, entry))
            merged.sort(key=lambda pair: pair[0])
            self._trace_cache = [entry for _, entry in merged]
            self._trace_dirty = False
        return self._trace_cache

    def _mark_candidate(self, msg: _Message | None) -> None:
        if msg is not None and msg.text:
            msg.was_candidate = True

    def _select(self, msg: _Message, *, allow_empty: bool = False) -> bool:
        if self._candidate is None:
            if not msg.text and not allow_empty:
                return False
            self._candidate = msg
            self._mark_candidate(msg)
            return True
        if self._candidate.key == msg.key:
            self._mark_candidate(msg)
            return True
        if self._candidate.phase == "final_answer" and msg.phase != "final_answer":
            return False
        if not msg.text and not allow_empty:
            return False
        prev = self._candidate
        self._candidate = msg
        self._mark_candidate(msg)
        if prev.was_candidate and prev.text:
            self._trace_dirty = True
        return True

    def _recompute_candidate(self) -> None:
        prev = self._candidate
        final_msg = None
        fallback = None
        for msg in self._messages.values():
            if msg.phase == "commentary":
                continue
            if msg.phase == "final_answer" and (msg.completed or msg.text):
                final_msg = msg
            elif msg.completed or msg.text:
                fallback = msg
        self._candidate = final_msg or fallback
        self._mark_candidate(self._candidate)
        if prev is not self._candidate:
            self._trace_dirty = True

    def started(self, item: Object) -> bool:
        kind = item.get("type")
        item_id = item.get("id")
        if kind == "agentMessage":
            if item_id:
                self._phases[item_id] = item.get("phase")
                self._msg_seq(item_id)
            return False
        if kind in _TOOL_KINDS:
            if item_id and item_id in self._tool_index:
                idx = self._tool_index[item_id]
                seq, prev = self._tools[idx]
                self._tools[idx] = (seq, _tool_entry(item, started=True, previous=prev))
                self._trace_dirty = True
                return True
            entry = _tool_entry(item, started=True)
            if item_id:
                self._tool_index[item_id] = len(self._tools)
            self._tools.append((self._next_seq(), entry))
            self._trace_dirty = True
            return True
        return False

    def delta(self, item_id: str, text: str) -> bool:
        if not text:
            return False
        phase = self._phases.get(item_id)
        if phase == "commentary":
            return False
        msg = self._messages.get(item_id)
        if msg is None:
            msg = _Message(item_id, phase, text, self._msg_seq(item_id), item_id=trace_id(item_id))
            self._messages[item_id] = msg
        else:
            msg.text += text
        if self._select(msg):
            return True
        if msg.was_candidate and msg is not self._candidate:
            self._trace_dirty = True
            return True
        return False

    def item(self, item: Object, *, preserve_longer: bool = False) -> bool:
        kind = item.get("type")
        item_id = item.get("id")
        if kind == "agentMessage":
            phase = item.get("phase")
            if item_id:
                if phase is not None:
                    self._phases[item_id] = phase
                else:
                    phase = self._phases.get(item_id)
                self._completed_ids.add(item_id)
            text = item.get("text")
            if phase == "commentary":
                if item_id and item_id in self._messages:
                    msg = self._messages[item_id]
                    msg.phase = "commentary"
                    msg.completed = True
                    changed = False
                    if isinstance(text, str) and text:
                        if not preserve_longer or len(text) > len(msg.text):
                            if msg.text != text:
                                msg.text = text
                                changed = True
                    if self._candidate is msg:
                        self._recompute_candidate()
                        return True
                    if msg.was_candidate and changed:
                        self._trace_dirty = True
                        return True
                return False
            if not isinstance(text, str):
                return False
            entry_id = trace_id(item_id)
            key = item_id if entry_id else f"__anon_{self._next_seq()}"
            prev_ans = self.answer()
            prev_candidate = self._candidate
            msg = self._messages.get(key)
            text_changed = False
            if msg is None:
                msg = _Message(
                    key, phase, text, self._msg_seq(key), item_id=entry_id, completed=True
                )
                self._messages[key] = msg
                text_changed = bool(text)
            else:
                msg.phase = phase
                msg.completed = True
                if not preserve_longer or len(text) > len(msg.text):
                    if msg.text != text:
                        msg.text = text
                        text_changed = True
            selected = self._select(
                msg, allow_empty=(phase == "final_answer" and not preserve_longer)
            )
            if not selected and msg.was_candidate and msg is not self._candidate and text_changed:
                self._trace_dirty = True
                return True
            if self._candidate is not prev_candidate:
                return True
            return self.answer() != prev_ans
        if kind in _TOOL_KINDS:
            if item_id and item_id in self._tool_index:
                idx = self._tool_index[item_id]
                seq, prev = self._tools[idx]
                self._tools[idx] = (seq, _tool_entry(item, started=False, previous=prev))
                self._trace_dirty = True
                return True
            entry = _tool_entry(item, started=False)
            if item_id:
                self._tool_index[item_id] = len(self._tools)
            self._tools.append((self._next_seq(), entry))
            self._trace_dirty = True
            return True
        if kind == "exitedReviewMode":
            review = item.get("review")
            if isinstance(review, str) and review:
                self._review_text = review
                return True
            return False
        return False

    def answer(self) -> str:
        if self._candidate is not None and self._candidate.text:
            return self._candidate.text
        return self._review_text

    def _emit_ops(self) -> list[ProjectionOp]:
        """Compute minimal incremental ops since last emission; bundle trace+answer atomically."""
        new_ans = self.answer()
        ans_changed = new_ans != self._emitted_answer
        splice: tuple[int, int, list[Object]] | None = None
        if self._trace_dirty:
            new_trace = self.trace
            splice = diff_trace_splice(self._emitted_trace, new_trace)
            self._emitted_trace = [dict(e) for e in new_trace]
        if splice is not None:
            index, delete_count, entries = splice
            self._emitted_answer = new_ans
            return [
                TraceSpliceOp(
                    index=index,
                    delete_count=delete_count,
                    entries=entries,
                    answer=new_ans if ans_changed else None,
                )
            ]
        if ans_changed:
            old_ans = self._emitted_answer
            self._emitted_answer = new_ans
            if new_ans.startswith(old_ans):
                return [DeltaOp(new_ans[len(old_ans) :])]
            return [AnswerOp(new_ans)]
        return []

    def apply_event(self, event: object) -> tuple[str | None, list[ProjectionOp]]:
        """Process one Codex notification under strict threadId + turnId ownership."""
        if not isinstance(event, dict):
            return None, []
        method = event.get("method")
        params = event.get("params")
        if not isinstance(method, str) or not isinstance(params, dict):
            return None, []
        if params.get("threadId") != self.thread_id:
            return None, []
        turn = params.get("turn")
        turn_obj = turn if isinstance(turn, dict) else {}

        if not self.turn_id:
            # thread/compact/start returns {}. Claim ONLY a fresh turn/started matching this threadId.
            if method != "turn/started":
                return None, []
            claimed = turn_obj.get("id")
            if not isinstance(claimed, str) or not claimed:
                return None, []
            if self.seen_turn_ids is not None and claimed in self.seen_turn_ids:
                return None, []
            self.turn_id = claimed
            if self.seen_turn_ids is not None:
                self.seen_turn_ids.add(claimed)
            if self.on_turn_claimed is not None:
                self.on_turn_claimed(claimed)
            return None, []

        current = params.get("turnId") or turn_obj.get("id")
        if current != self.turn_id:
            return None, []

        if method == "item/started":
            self.started(params["item"])
            return None, self._emit_ops()
        if method == "item/agentMessage/delta":
            self.delta(params["itemId"], params["delta"])
            return None, self._emit_ops()
        if method == "item/completed":
            self.item(params["item"])
            return None, self._emit_ops()
        if method == "thread/tokenUsage/updated":
            # Context occupancy: the last request's tokens against the model window when known.
            tokens = params["tokenUsage"]
            self.usage = {"used": tokens["last"]["totalTokens"]}
            if tokens.get("modelContextWindow") is not None:
                self.usage["size"] = tokens["modelContextWindow"]
            return None, []
        if method == "error" and not params.get("willRetry"):
            self.error = str((params.get("error") or {}).get("message") or "")
            return None, []
        if method == "turn/completed":
            status = turn_obj.get("status")
            interrupted = status == "interrupted"
            if not (
                self._candidate is not None
                and self._candidate.phase == "final_answer"
                and self._candidate.completed
            ):
                for item in turn_obj.get("items", []):
                    if item.get("type") in ("agentMessage", "exitedReviewMode"):
                        iid = item.get("id")
                        if iid and iid in self._completed_ids:
                            continue
                        self.item(item, preserve_longer=interrupted)
            final_ops = self._emit_ops()
            if status == "interrupted":
                return "cancelled", final_ops
            if status == "completed":
                return "completed", final_ops
            self._failure = str(
                (turn_obj.get("error") or {}).get("message") or self.error or "Codex turn failed."
            )
            return "failed", final_ops
        return None, []

    async def consume(
        self,
        cli,
        progress: Callable[[str, list[Object]], None] | None = None,
        *,
        on_ops: Callable[[list[ProjectionOp]], None] | None = None,
        sink: asyncio.Queue[object] | None = None,
    ) -> str:
        while True:
            event = await Rpc.read_sink(sink) if sink is not None else await cli.event()
            terminal, ops = self.apply_event(event)
            if ops:
                if on_ops is not None:
                    on_ops(ops)
                if progress is not None:
                    progress(self.answer(), self.trace)
            if terminal == "failed":
                raise HubError("TURN_FAILED", self._failure or "Codex turn failed.")
            if terminal is not None:
                return terminal

    async def interrupt(self, cli: Rpc) -> None:
        if self.turn_id:
            with suppress(HubError):
                await cli.request(
                    "turn/interrupt",
                    {
                        "threadId": self.thread_id,
                        "turnId": self.turn_id,
                    },
                    timeout=3,
                )


@dataclass(frozen=True)
class ThreadInfo:
    thread_id: str
    model: str | None = None
    reasoning_effort: str | None = None


class Codex(Backend):
    def _auth_source(self) -> Path:
        return Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))

    def extra_skill_roots(self) -> tuple[str, ...]:
        """Host personal skill directories for Codex discovery (discovery only, not a sandbox rule)."""
        candidates = (
            self._auth_source() / "skills",
            Path.home() / ".agents" / "skills",
        )
        roots: list[str] = []
        seen: set[str] = set()
        for raw in candidates:
            normalized = str(raw.expanduser().resolve(strict=False))
            if normalized not in seen:
                seen.add(normalized)
                roots.append(normalized)
        return tuple(roots)

    def auth_version(self) -> str | None:
        auth = self._auth_source() / "auth.json"
        if not auth.is_file():
            return None
        stat = auth.stat()
        return f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}"

    def launch_config(
        self,
        plan: Plan,
        session_id: str | None,
        *,
        auth_version: object = _MISSING,
    ) -> tuple[str, str | None, str | None]:
        """Complete immutable comparison key covering codex_params, login source version, and session."""
        ver = self.auth_version() if auth_version is _MISSING else auth_version
        return (
            json.dumps(plan.codex_params(), sort_keys=True),
            ver if isinstance(ver, str) else None,
            session_id,
        )

    def prepare_home(self) -> tuple[Path, str | None]:
        profile = self.paths.directory / "codex"
        profile.mkdir(mode=0o700, exist_ok=True)
        # Never import project-level .codex settings or persist into the login source.
        source = self._auth_source()
        if source.resolve() == profile.resolve():
            raise HubError("INVALID_PROFILE", "CODEX_HOME 必须与 Hub 私有设置目录分开")
        auth = source / "auth.json"
        local = profile / "auth.json"
        stamp = profile / ".login-source"
        version: str | None = None
        if auth.is_file():
            # Refresh only on a change at the login source. The CLI can rotate the private copy.
            stat = auth.stat()
            version = f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}"
            if not local.exists() or not stamp.exists() or stamp.read_text() != version:
                self.atomic(local, auth.read_text())
                self.atomic(stamp, version)
        elif stamp.exists():
            local.unlink(missing_ok=True)
            stamp.unlink()
        cache = source / "models_cache.json"
        if cache.is_file() and not (profile / cache.name).exists():
            self.atomic(profile / cache.name, cache.read_text())
        cwd = self.paths.project
        roots = {cwd, *[p for p in cwd.parents if (p / ".git").exists()]}
        # Disable Codex's background remote plugin sync so <skills_instructions> never races with
        # turn/start or jumps across restarts; keep project roots untrusted (#37).
        content = "[features]\nplugins = false\n" + "".join(
            f'[projects.{json.dumps(str(p), ensure_ascii=False)}]\ntrust_level = "untrusted"\n'
            for p in sorted(roots)
        )
        cfg = profile / "config.toml"
        try:
            current = cfg.read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            current = None
        if current != content:
            self.atomic(cfg, content)
        return profile, version

    def _env_for(self, profile: Path) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CODEX_")}
        env.update(CODEX_HOME=str(profile), AGENT_HUB_CHILD="1")
        return env

    def connect(self):
        profile, _ = self.prepare_home()
        return Rpc(
            ["codex", "app-server", "--listen", "stdio://"],
            str(self.paths.project),
            self._env_for(profile),
        )

    def connect_resident(
        self,
        *,
        on_exit: Callable[[HubError], None] | None = None,
    ) -> Rpc:
        profile, version = self.prepare_home()
        rpc = Rpc(
            ["codex", "app-server", "--listen", "stdio://"],
            str(self.paths.project),
            self._env_for(profile),
            resident=True,
            on_exit=on_exit,
        )
        rpc.spawn_auth_version = version  # type: ignore[attr-defined]
        return rpc

    async def set_extra_skill_roots(
        self,
        cli: Rpc,
        roots: tuple[str, ...] | list[str] | None = None,
    ) -> tuple[str, ...]:
        """Configure extra skill discovery roots on a Codex app-server process."""
        target = tuple(self.extra_skill_roots() if roots is None else roots)
        await cli.request("skills/extraRoots/set", {"extraRoots": list(target)})
        return target

    async def skills_list(
        self,
        cli: Rpc | None = None,
        *,
        force_reload: bool = False,
    ) -> list[Object]:
        """Query Codex skills/list (read-only on warm cli; sets extraRoots once on cold Rpc)."""

        async def _query(conn: Rpc) -> list[Object]:
            response = await conn.request(
                "skills/list",
                {"cwds": [str(self.paths.project)], "forceReload": force_reload},
            )
            skills: list[Object] = []
            for entry in response.get("data", []):
                if not isinstance(entry, dict):
                    continue
                for item in entry.get("skills", []):
                    if isinstance(item, dict):
                        skills.append(dict(item))
            return skills

        if cli is not None:
            return await _query(cli)
        async with self.connect() as conn:
            await self.set_extra_skill_roots(conn)
            return await _query(conn)

    def _parse_thread_response(
        self,
        response: Object,
        *,
        sandbox: str,
        previous: str | None = None,
        before: str | None = None,
        expect_new_id: bool = False,
    ) -> ThreadInfo:
        thread = response["thread"]
        tid = thread.get("id")
        if not isinstance(tid, str) or not tid:
            raise HubError("THREAD_MISMATCH", "Codex 返回不符预期的会话")
        if expect_new_id:
            if previous and tid == previous:
                raise HubError("THREAD_MISMATCH", "Codex 分叉未返回新的会话 ID")
        elif previous and ((tid == previous) == bool(before)):
            raise HubError("THREAD_MISMATCH", "Codex 返回不符预期的会话")
        if before and any(t.get("id") == before for t in thread.get("turns", [])):
            raise HubError(
                "ROLLBACK_UNAVAILABLE", "Codex 未排除指定回合，请更新支持 beforeTurnId 的 CLI"
            )
        expected = {"read-only": "readOnly", "workspace-write": "workspaceWrite"}[sandbox]
        if response.get("sandbox", {}).get("type") != expected:
            raise HubError("SANDBOX_MISMATCH", "Codex 未应用要求的沙盒")
        if response.get("cwd") and Path(response["cwd"]).resolve() != self.paths.project:
            raise HubError("PROJECT_SCOPE", "Codex 返回其他项目目录")
        model = response.get("model")
        effort = response.get("reasoningEffort")
        return ThreadInfo(
            thread_id=tid,
            model=model if isinstance(model, str) and model else None,
            reasoning_effort=effort if isinstance(effort, str) and effort else None,
        )

    async def thread(
        self,
        cli: Rpc,
        plan: Plan,
        previous: str | None = None,
        *,
        before: str | None = None,
        ephemeral=False,
    ) -> ThreadInfo:
        params = plan.codex_params()
        params["cwd"] = str(self.paths.project)
        method = "thread/start"
        if before:
            method = "thread/fork"
            params.update(threadId=previous, beforeTurnId=before)
        elif previous:
            method = "thread/resume"
            params.update(threadId=previous, excludeTurns=True)
        elif ephemeral:
            params["ephemeral"] = True
        response = await cli.request(method, params)
        return self._parse_thread_response(
            response, sandbox=params["sandbox"], previous=previous, before=before
        )

    async def fork_thread(self, cli: Rpc, plan: Plan, previous: str) -> ThreadInfo:
        """Fork an entire Codex thread with excludeTurns=True and validate sandbox/cwd/new ID."""
        params = plan.codex_params()
        params["cwd"] = str(self.paths.project)
        params.update(threadId=previous, excludeTurns=True)
        response = await cli.request("thread/fork", params, timeout=30)
        return self._parse_thread_response(
            response, sandbox=params["sandbox"], previous=previous, expect_new_id=True
        )

    async def rename_thread(self, cli: Rpc, thread_id: str, name: str) -> None:
        await cli.request("thread/name/set", {"threadId": thread_id, "name": name}, timeout=30)

    async def mcp_status(self, cli: Rpc, thread_id: str) -> list[Object]:
        """Paginate mcpServerStatus/list over an existing Rpc and return raw server status entries."""
        cursor: str | None = None
        entries: list[Object] = []
        while True:
            params: Object = {"threadId": thread_id}
            if cursor:
                params["cursor"] = cursor
            page = await cli.request("mcpServerStatus/list", params, timeout=30)
            entries.extend(item for item in page.get("data", []) if isinstance(item, dict))
            cursor = page.get("nextCursor")
            if not cursor:
                return entries

    async def open_thread(
        self,
        cli: Rpc,
        plan: Plan,
        previous: str | None = None,
        *,
        bind_session: Callable[[str], None] | None = None,
    ) -> ThreadInfo:
        """Configure extra skill roots once, then open/resume a Codex thread on a resident process."""
        await self.set_extra_skill_roots(cli)
        try:
            info = await self.thread(cli, plan, previous)
        except HubError as exc:
            if previous and exc.code == "CLI_RPC_ERROR":
                raise HubError("SESSION_RESUME_FAILED", f"Codex 无法续接原生会话：{exc}") from exc
            raise
        if not previous and bind_session is not None:
            bind_session(info.thread_id)
        return info

    async def run_turn(
        self,
        cli,
        tid: str,
        plan: Plan,
        prompt: str,
        *,
        compact: bool = False,
        input_items: Sequence[Object] | None = None,
        review_target: Object | None = None,
        seen_turn_ids: set[str] | None = None,
        bind_turn: Callable[[str], None] | None = None,
        progress: Callable[[str, list[Object]], None] | None = None,
        on_ops: Callable[[list[ProjectionOp]], None] | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> Result:
        """Run one Codex turn, review, or compact on a resident thread; binds native_turn per turn."""
        if before_send is not None:
            before_send()
        has_sink = hasattr(cli, "turn_sink")
        sink_cm = cli.turn_sink() if has_sink else nullcontext(None)
        with sink_cm as sink:
            turn = Turn(tid, seen_turn_ids=seen_turn_ids, on_turn_claimed=bind_turn)
            if compact:
                await cli.request("thread/compact/start", {"threadId": tid})
            elif review_target is not None:
                response = await cli.request(
                    "review/start",
                    {"threadId": tid, "target": review_target, "delivery": "inline"},
                )
                review_tid = response.get("reviewThreadId")
                if review_tid and review_tid != tid:
                    raise HubError("THREAD_MISMATCH", "Codex review 返回不符预期的会话")
                claimed = response["turn"]["id"]
                turn.turn_id = claimed
                if seen_turn_ids is not None:
                    seen_turn_ids.add(claimed)
                if bind_turn is not None:
                    bind_turn(claimed)
            else:
                items = (
                    list(input_items)
                    if input_items is not None
                    else [{"type": "text", "text": prompt}]
                )
                params: Object = {"threadId": tid, "input": items}
                if plan.model:
                    params["model"] = plan.model
                if plan.effort:
                    params["effort"] = plan.effort
                response = await cli.request("turn/start", params)
                claimed = response["turn"]["id"]
                turn.turn_id = claimed
                if seen_turn_ids is not None:
                    seen_turn_ids.add(claimed)
                if bind_turn is not None:
                    bind_turn(claimed)
            try:
                status = await turn.consume(cli, progress, on_ops=on_ops, sink=sink)
            except asyncio.CancelledError:
                await turn.interrupt(cli)
                raise
            return Result(status, turn.answer(), turn.trace, turn.usage)

    async def rewind(self, plan: Plan, previous: str | None, turn_id: str | None) -> str | None:
        if not previous:
            return None
        if not turn_id:
            raise HubError("ROLLBACK_UNAVAILABLE", "找不到这一轮的 Codex 原生回合 ID，无法安全回退")
        async with self.connect() as cli:
            info = await self.thread(cli, plan, previous, before=turn_id)
            return info.thread_id

    async def tool_names(self, cli: Rpc, tid: str, names: list[str]) -> dict[str, list[str]]:
        """Return discovered names only. Never expose provider credentials or tool content."""
        params: Object = {"threadId": tid}
        tools: dict[str, list[str]] = {}
        while True:
            page = await cli.request("mcpServerStatus/list", params)
            for server in page["data"]:
                if server["name"] in names:
                    tools[server["name"]] = sorted(server.get("tools", {}))
            if not page.get("nextCursor"):
                return tools
            params["cursor"] = page["nextCursor"]

    async def models(self) -> Object:
        entries = []
        params: Object = {}
        while True:
            async with self.connect() as cli:
                page = await cli.request("model/list", params)
            for item in page["data"]:
                default_effort = item.get("defaultReasoningEffort")
                entries.append(
                    {
                        "id": item.get("model") or item["id"],
                        "label": item["displayName"],
                        "is_default": item["isDefault"],
                        "default_effort": (
                            default_effort
                            if isinstance(default_effort, str) and default_effort
                            else None
                        ),
                        "efforts": [
                            x["reasoningEffort"] for x in item.get("supportedReasoningEfforts", [])
                        ],
                    }
                )
            if not page.get("nextCursor"):
                break
            params["cursor"] = page["nextCursor"]
        return {"models": entries, "total": len(entries)}

    async def usage(self) -> Object:
        async with self.connect() as cli:
            info = await cli.request("account/rateLimits/read", {})
        rates = info.get("rateLimitsByLimitId") or {"default": info.get("rateLimits", {})}
        buckets = []
        for name, data in rates.items():
            windows = []
            for key in ("primary", "secondary"):
                if window := data.get(key):
                    windows.append(
                        {
                            "duration_minutes": window.get("windowDurationMins"),
                            "remaining_pct": max(0, 100 - window["usedPercent"]),
                            "resets_at": window.get("resetsAt"),
                        }
                    )
            buckets.append({"name": data.get("limitName") or name, "windows": windows})
        if not any(b["windows"] for b in buckets):
            raise HubError("USAGE", "Codex 未返回额度，请确认登录")
        return {"buckets": buckets}
