"""App Server adapter, ported from codex-mcp RPC, turn projection and profile isolation."""

import asyncio
import json
import os
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..common import HubError, Object
from ..tool_policy import Plan
from .base import Backend, Result, describe
from .rpc import Rpc

_TOOL_KINDS = frozenset(
    {
        "commandExecution",
        "fileChange",
        "mcpToolCall",
        "webSearch",
        "collabAgentToolCall",
        "dynamicToolCall",
    }
)


def _tool_entry(item: Object, *, started: bool, previous: Object | None = None) -> Object:
    kind = item["type"]
    result = item.get("error") or item.get("result") or item.get("aggregatedOutput")
    failed = isinstance(result, dict) and result.get("isError")
    status = "running" if started else ("error" if failed else item.get("status") or "completed")
    arguments = describe(item.get("arguments") or item.get("query") or item.get("command"))
    if not arguments and previous:
        arguments = previous.get("arguments", "")
    return {
        "kind": kind,
        "tool": item.get("tool") or (previous.get("tool") if previous else None) or kind,
        "server": item.get("server", previous.get("server", "") if previous else ""),
        "status": status,
        "arguments": arguments,
        "output": describe(result),
    }


@dataclass
class _Message:
    key: str
    phase: str | None
    text: str
    seq: int
    completed: bool = False


@dataclass
class Turn:
    thread_id: str
    turn_id: str | None = None
    usage: Object | None = None
    trace: list[Object] = field(default_factory=list)
    error: str = ""
    _seq: int = 0
    _trace_seqs: list[int] = field(default_factory=list)
    _trace_index: dict[str, int] = field(default_factory=dict)
    _trace_cache: list[Object] = field(default_factory=list)
    _trace_dirty: bool = False
    _phases: dict[str, str | None] = field(default_factory=dict)
    _msg_seqs: dict[str, int] = field(default_factory=dict)
    _messages: dict[str, _Message] = field(default_factory=dict)
    _completed_ids: set[str] = field(default_factory=set)
    _archived: set[str] = field(default_factory=set)
    _candidate: _Message | None = None

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _msg_seq(self, key: str) -> int:
        if key not in self._msg_seqs:
            self._msg_seqs[key] = self._next_seq()
        return self._msg_seqs[key]

    def _trace_snapshot(self) -> list[Object]:
        if self._trace_dirty:
            self._trace_cache = [dict(entry) for entry in self.trace]
            self._trace_dirty = False
        return self._trace_cache

    def _archive(self, msg: _Message) -> bool:
        if msg.phase == "commentary" or not msg.text or msg.key in self._archived:
            return False
        self._archived.add(msg.key)
        if len(self.trace) >= 128:
            return False
        entry: Object = {
            "kind": "message",
            "tool": "message",
            "server": "",
            "status": "completed",
            "arguments": "",
            "output": describe(msg.text),
        }
        pos = len(self.trace)
        while pos > 0 and self._trace_seqs[pos - 1] > msg.seq:
            pos -= 1
        self.trace.insert(pos, entry)
        self._trace_seqs.insert(pos, msg.seq)
        for tid, idx in self._trace_index.items():
            if idx >= pos:
                self._trace_index[tid] = idx + 1
        self._trace_dirty = True
        return True

    def _select(self, msg: _Message, *, allow_empty: bool = False) -> bool:
        if self._candidate is None:
            if not msg.text and not allow_empty:
                return False
            self._candidate = msg
            return True
        if self._candidate.key == msg.key:
            return True
        if self._candidate.phase == "final_answer" and msg.phase != "final_answer":
            return False
        if not msg.text and not allow_empty:
            return False
        self._archive(self._candidate)
        self._candidate = msg
        return True

    def _recompute_candidate(self) -> None:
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

    def started(self, item: Object) -> bool:
        kind = item.get("type")
        item_id = item.get("id")
        if kind == "agentMessage":
            if item_id:
                self._phases[item_id] = item.get("phase")
                self._msg_seq(item_id)
            return False
        if kind in _TOOL_KINDS:
            if item_id and item_id in self._trace_index:
                idx = self._trace_index[item_id]
                self.trace[idx] = _tool_entry(item, started=True, previous=self.trace[idx])
                self._trace_dirty = True
                return True
            if len(self.trace) < 128:
                entry = _tool_entry(item, started=True)
                if item_id:
                    self._trace_index[item_id] = len(self.trace)
                self.trace.append(entry)
                self._trace_seqs.append(self._next_seq())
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
            msg = _Message(item_id, phase, text, self._msg_seq(item_id))
            self._messages[item_id] = msg
        else:
            msg.text += text
        return self._select(msg)

    def item(self, item: Object) -> bool:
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
            if phase == "commentary":
                if item_id and item_id in self._messages:
                    self._messages[item_id].phase = "commentary"
                    if self._candidate is not None and self._candidate.key == item_id:
                        self._recompute_candidate()
                        return True
                return False
            text = item.get("text")
            if not isinstance(text, str):
                return False
            key = item_id or f"__anon_{self._next_seq()}"
            prev_ans = self.answer()
            prev_trace_len = len(self.trace)
            msg = self._messages.get(key)
            if msg is None:
                msg = _Message(key, phase, text, self._msg_seq(key), completed=True)
                self._messages[key] = msg
            else:
                msg.phase = phase
                msg.text = text
                msg.completed = True
            self._select(msg, allow_empty=(phase == "final_answer"))
            return self.answer() != prev_ans or len(self.trace) != prev_trace_len
        if kind in _TOOL_KINDS:
            if item_id and item_id in self._trace_index:
                idx = self._trace_index[item_id]
                self.trace[idx] = _tool_entry(item, started=False, previous=self.trace[idx])
                self._trace_dirty = True
                return True
            if len(self.trace) < 128:
                entry = _tool_entry(item, started=False)
                if item_id:
                    self._trace_index[item_id] = len(self.trace)
                self.trace.append(entry)
                self._trace_seqs.append(self._next_seq())
                self._trace_dirty = True
                return True
        return False

    def answer(self) -> str:
        return self._candidate.text if self._candidate is not None else ""

    async def consume(
        self, cli: Rpc, progress: Callable[[str, list[Object]], None] | None = None
    ) -> str:
        while True:
            event = await cli.event()
            if not isinstance(event, dict):
                continue
            method, params = event["method"], event["params"]
            if params.get("threadId") != self.thread_id:
                continue
            turn = params.get("turn") or {}
            current = params.get("turnId") or turn.get("id")
            if not self.turn_id and method in {"turn/started", "turn/completed"}:
                self.turn_id = current  # thread/compact/start returns an empty acknowledgement.
            if not self.turn_id or self.turn_id != current:
                continue
            changed = False
            if method == "item/started":
                changed = self.started(params["item"])
            elif method == "item/agentMessage/delta":
                changed = self.delta(params["itemId"], params["delta"])
            elif method == "item/completed":
                changed = self.item(params["item"])
            elif method == "thread/tokenUsage/updated":
                self.usage = params["tokenUsage"].get("last")
            elif method == "error" and not params.get("willRetry"):
                self.error = str((params.get("error") or {}).get("message") or "")
            elif method == "turn/completed":
                if not (
                    self._candidate is not None
                    and self._candidate.phase == "final_answer"
                    and self._candidate.completed
                ):
                    for item in turn.get("items", []):
                        if item.get("type") == "agentMessage":
                            iid = item.get("id")
                            if iid and iid in self._completed_ids:
                                continue
                            self.item(item)
                status = turn.get("status")
                if status == "interrupted":
                    return "cancelled"
                if status == "completed":
                    return "completed"
                reason = (
                    (turn.get("error") or {}).get("message") or self.error or "Codex turn failed."
                )
                raise HubError("TURN_FAILED", str(reason)[:1500])
            if changed and progress is not None:
                progress(self.answer(), self._trace_snapshot())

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


class Codex(Backend):
    def connect(self):
        profile = self.paths.directory / "codex"
        profile.mkdir(mode=0o700, exist_ok=True)
        # Never import project-level .codex settings or persist into the login source.
        source = Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))
        if source.resolve() == profile.resolve():
            raise HubError("INVALID_PROFILE", "CODEX_HOME 必须与 Hub 私有设置目录分开")
        auth = source / "auth.json"
        local = profile / "auth.json"
        stamp = profile / ".login-source"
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
        content = "".join(
            f'[projects.{json.dumps(str(p), ensure_ascii=False)}]\ntrust_level = "untrusted"\n'
            for p in sorted(roots)
        )
        self.atomic(profile / "config.toml", content)
        env = {k: v for k, v in os.environ.items() if not k.startswith("CODEX_")}
        env.update(CODEX_HOME=str(profile), AGENT_HUB_CHILD="1")
        return Rpc(["codex", "app-server", "--listen", "stdio://"], str(cwd), env)

    async def thread(
        self,
        cli: Rpc,
        plan: Plan,
        previous: str | None = None,
        *,
        before: str | None = None,
        ephemeral=False,
    ):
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
        thread = response["thread"]
        tid = thread.get("id")
        if not tid or (previous and ((tid == previous) == bool(before))):
            raise HubError("THREAD_MISMATCH", "Codex 返回不符预期的会话")
        if before and any(t.get("id") == before for t in thread.get("turns", [])):
            raise HubError(
                "ROLLBACK_UNAVAILABLE", "Codex 未排除指定回合，请更新支持 beforeTurnId 的 CLI"
            )
        expected = {"read-only": "readOnly", "workspace-write": "workspaceWrite"}[params["sandbox"]]
        if response.get("sandbox", {}).get("type") != expected:
            raise HubError("SANDBOX_MISMATCH", "Codex 未应用要求的沙盒")
        if response.get("cwd") and Path(response["cwd"]).resolve() != self.paths.project:
            raise HubError("PROJECT_SCOPE", "Codex 返回其他项目目录")
        return tid

    async def rewind(self, plan: Plan, previous: str | None, turn_id: str | None):
        if not previous:
            return None
        if not turn_id:
            raise HubError("ROLLBACK_UNAVAILABLE", "找不到这一轮的 Codex 原生回合 ID，无法安全回退")
        async with self.connect() as cli:
            return await self.thread(cli, plan, previous, before=turn_id)

    async def run(self, plan, previous, prompt, bind, compact=False, progress=None):
        async with self.connect() as cli:
            tid = await self.thread(cli, plan, previous)
            turn = Turn(tid)
            if compact:
                await cli.request("thread/compact/start", {"threadId": tid})
            else:
                params = {"threadId": tid, "input": [{"type": "text", "text": prompt}]}
                if plan.effort:
                    params["effort"] = plan.effort
                response = await cli.request("turn/start", params)
                turn.turn_id = response["turn"]["id"]
            bind(tid, turn.turn_id)
            try:
                status = await turn.consume(cli, progress)
            except asyncio.CancelledError:
                await turn.interrupt(cli)
                raise
            return Result(status, turn.answer(), turn.trace, turn.usage)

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
                entries.append(
                    {
                        "id": item.get("model") or item["id"],
                        "label": item["displayName"],
                        "is_default": item["isDefault"],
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
