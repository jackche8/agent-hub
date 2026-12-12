"""App Server adapter, ported from codex-mcp RPC, turn projection and profile isolation."""

import asyncio
import json
import os
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..common import HubError, Object
from ..tool_policy import Plan
from .base import Backend, Result, describe
from .rpc import Rpc


@dataclass
class Turn:
    thread_id: str
    turn_id: str | None = None
    final: str | None = None
    last_message: str = ""
    deltas: dict[str, list[str]] = field(default_factory=dict)
    usage: Object | None = None
    trace: list[Object] = field(default_factory=list)
    error: str = ""

    def item(self, item: Object) -> None:
        kind = item.get("type")
        if kind == "agentMessage":
            item_id = item.get("id")
            if item_id:
                self.deltas.pop(item_id, None)
            if item.get("phase") == "commentary" or not isinstance(item.get("text"), str):
                return
            self.last_message = item["text"]
            if item.get("phase") == "final_answer":
                self.final = self.last_message
        elif (
            kind
            in {
                "commandExecution",
                "fileChange",
                "mcpToolCall",
                "webSearch",
                "collabAgentToolCall",
                "dynamicToolCall",
            }
            and len(self.trace) < 128
        ):
            result = item.get("error") or item.get("result") or item.get("aggregatedOutput")
            failed = isinstance(result, dict) and result.get("isError")
            self.trace.append(
                {
                    "kind": kind,
                    "tool": item.get("tool") or kind,
                    "server": item.get("server", ""),
                    "status": "error" if failed else item.get("status") or "completed",
                    "arguments": describe(
                        item.get("arguments") or item.get("query") or item.get("command")
                    ),
                    "output": describe(result),
                }
            )

    def answer(self) -> str:
        if self.final is not None:
            return self.final
        if self.last_message:
            return self.last_message
        return "".join(next(reversed(self.deltas.values()), []))

    async def consume(self, cli: Rpc) -> str:
        while True:
            event = await cli.event()
            method, params = event["method"], event["params"]
            if params.get("threadId") != self.thread_id:
                continue
            turn = params.get("turn") or {}
            current = params.get("turnId") or turn.get("id")
            if not self.turn_id and method in {"turn/started", "turn/completed"}:
                self.turn_id = current  # thread/compact/start returns an empty acknowledgement.
            if not self.turn_id or self.turn_id != current:
                continue
            if method == "item/agentMessage/delta":
                self.deltas.setdefault(params["itemId"], []).append(params["delta"])
            elif method == "item/completed":
                self.item(params["item"])
            elif method == "thread/tokenUsage/updated":
                self.usage = params["tokenUsage"].get("last")
            elif method == "error" and not params.get("willRetry"):
                self.error = str((params.get("error") or {}).get("message") or "")
            elif method == "turn/completed":
                if self.final is None:
                    for item in turn.get("items", []):
                        if item.get("type") == "agentMessage":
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

    async def run(self, plan, previous, prompt, bind, compact=False):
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
                status = await turn.consume(cli)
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
