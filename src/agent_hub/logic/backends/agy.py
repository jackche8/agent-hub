"""AGY profile, ACP session updates and quota parsing adapted from agy_sdk."""

import asyncio
import json
import os
import re
import sys
from contextlib import suppress

from ..common import HubError, Object
from ..mcp_catalog import check_workspace, read_catalog
from ..tool_policy import Plan
from .base import Backend, Result, describe
from .rpc import Rpc

ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
QUOTA = re.compile(
    r"^(.+?)\s{1,}(Five\s+Hour|Weekly)\s+Limit\s+Remaining\s+(\d{1,3})%\s*(.*)$", re.I
)
MODEL = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9._-]*)(?:\t+|\s{2,})(.+)$")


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


def project_events(updates: list[Object], stop: str) -> Result:
    chunks, tools, usage = [], {}, None
    for u in updates:
        kind = u.get("sessionUpdate") or u.get("type")
        if kind == "agent_message_chunk":
            chunks.append(text_chunk(u))
        elif kind == "usage_update":
            usage = {
                key: u[key] for key in ("inputTokens", "outputTokens", "used", "size") if key in u
            }
        elif kind in ("tool_call", "tool_call_update"):
            item = tools.setdefault(
                u.get("toolCallId"),
                {"tool": "tool", "status": "running", "arguments": "", "output": ""},
            )
            if title := u.get("title") or u.get("toolName"):
                item["tool"] = describe(title)
            if u.get("status"):
                item["status"] = u["status"]
            if u.get("rawInput") is not None:
                item["arguments"] = describe(u["rawInput"])
            if u.get("rawOutput") is not None or u.get("content"):
                item["output"] = describe(u.get("rawOutput") or text_chunk(u))
    if stop not in ("end_turn", "cancelled"):
        raise HubError("TURN_FAILED", f"AGY 回合停止，收到 {stop}，预期 end_turn")
    return Result(
        "completed" if stop == "end_turn" else "cancelled",
        "".join(chunks),
        list(tools.values()),
        usage,
    )


def render_agent(name: str, plan: Plan):
    exclude = plan.mcp_only or plan.mode == "replace"
    prompt = plan.prompt
    if plan.mcp_only and plan.mode == "append":
        prompt = "Assist the user in this project." + ("\n\n" + prompt if prompt else "")
    return "\n".join(
        [
            "---",
            f"name: {name}",
            f"description: {name}",
            "hidden: true",
            "mainAgent: true",
            "subagent: false",
            f"excludeDefaultComponents: {str(exclude).lower()}",
            "inheritCustomizations: false",
            *(["hooks: [./hub-guard.json]"] if plan.mcp_only else []),
            f"inheritMcp: {str(bool(plan.servers)).lower()}",
            f"tools: [{', '.join(plan.native)}]",
            "---",
            prompt or "Assist the user in this project.",
            "",
        ]
    )


class Agy(Backend):
    @property
    def home(self):
        p = self.paths.directory / "agy" / self.agent_id
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        return p

    def env(self):
        return {
            **{k: v for k, v in os.environ.items() if not k.startswith("SSH_")},
            "HOME": str(self.home),
            "AGENT_HUB_CHILD": "1",
        }

    async def command(self, *args):
        proc = await asyncio.create_subprocess_exec(
            "agy",
            *args,
            env=self.env(),
            cwd=self.home,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), 35)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise HubError(
                "AGY_CLI", f"agy {args[0]} 失败（{proc.returncode}），请确认 CLI 登录状态"
            )
        return stdout.decode(errors="replace")

    async def usage(self):
        return parse_usage(await self.command("usage"))

    async def models(self):
        models = []
        for line in ANSI.sub("", await self.command("models")).splitlines():
            if m := MODEL.match(line.strip()):
                models.append(
                    {"id": m[1], "label": m[2], "is_default": m[1] == "gemini-4-neon-xhigh"}
                )
        if not models:
            raise HubError("MODELS", "agy models 未返回可用模型")
        return {"models": models, "total": len(models)}

    def prepare(self, plan: Plan):
        profile = self.home / ".gemini"
        config = profile / "config"
        _, workspace = read_catalog(self.paths.project)
        check_workspace(workspace, plan.servers)
        payload = {}
        for name, spec in plan.servers.items():
            # AGY's generic MCP caller has no native per-tool permission check.
            if "enabled_tools" in spec or "disabled_tools" in spec:
                private = config / "filters" / f"{name}.json"
                self.atomic(private, json.dumps(spec))
                payload[name] = {
                    "command": sys.executable,
                    "args": ["-I", "-m", "agent_hub.logic.filter_mcp", str(private)],
                }
            elif "url" in spec:
                payload[name] = {"url": spec["url"], "headers": spec["http_headers"]}
            else:
                payload[name] = spec
        self.atomic(config / "mcp_config.json", json.dumps({"mcpServers": payload}))
        self.atomic(config / ".migrated", "")
        rules = profile / "GEMINI.md"
        custom = config / "agents" / f"{self.agent_id}.md"
        if plan.mcp_only:
            # AGY injects manage_task even when omitted from the explicit tools list.
            deny = {"command": """printf '%s' '{"decision":"deny","reason":"HUB_MCP_ONLY"}'"""}
            guard = {"matcher": "^manage_task$", "hooks": [deny]}
            self.atomic(
                custom.with_name("hub-guard.json"),
                json.dumps({"hub-mcp-only": {"PreToolUse": [guard]}}),
            )
        if plan.custom:
            rules.unlink(missing_ok=True)
            self.atomic(custom, render_agent(self.agent_id, plan))
        else:
            custom.unlink(missing_ok=True)
            self.atomic(rules, plan.prompt)
        return profile

    def connect(self, plan):
        profile = self.prepare(plan)
        argv = [
            "agy",
            "acp",
            "--stdio",
            "--gemini-dir",
            str(profile),
            "--disable-telemetry",
            "--dangerously-skip-permissions",
        ]
        if plan.custom:
            argv += ["--agent", self.agent_id]
        return Rpc(argv, str(self.paths.project), self.env(), acp=True)

    async def session(self, cli, plan, previous, *, fork=True):
        params = {"cwd": str(self.paths.project), "mcpServers": []}
        method = "session/new"
        if previous:
            params["sessionId"] = previous
            method = "session/fork" if fork else "session/resume"
            if fork and "fork" not in cli.hello["agentCapabilities"].get("sessionCapabilities", {}):
                raise HubError(
                    "ROLLBACK_UNAVAILABLE", "当前 AGY 不支持 session/fork，无法保留回退点"
                )
        result = await cli.request(method, params)
        sid = result.get("sessionId") or (previous if not fork else None)
        if not sid or (previous and (sid == previous) == fork):
            raise HubError("SESSION_MISMATCH", "AGY 未返回预期的原生分支")
        if plan.model:
            await cli.request("session/set_model", {"sessionId": sid, "modelId": plan.model})
        return sid

    async def rewind(self, plan, previous, turn_id):
        # The previous native session was never mutated by later turns.
        if not previous:
            return None
        async with self.connect(plan) as cli:
            return await self.session(cli, plan, previous, fork=False)

    async def run(self, plan, previous, prompt, bind, compact=False):
        async with self.connect(plan) as cli:
            sid = await self.session(cli, plan, previous)
            bind(sid, None)
            if not compact:
                try:
                    reply = await cli.request(
                        "session/prompt",
                        {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]},
                        timeout=1800,
                    )
                except asyncio.CancelledError:
                    with suppress(HubError):
                        await cli.notify("session/cancel", {"sessionId": sid})
                    raise
                events = [
                    p["update"]
                    for p in cli.drain_updates()
                    if p.get("sessionId") == sid and "update" in p
                ]
                return project_events(events, reply.get("stopReason", "end_turn"))
        await self.command("conversations", "compact", "--yes", sid)
        return Result("completed", "已运行 AGY 原生会话压缩", [], None)
