"""Compile immutable global → preset → agent intersections into native CLI options."""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .common import Engine, HubError, Object
from .mcp_catalog import allowed

type Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
type Effort = Literal["minimal", "low", "medium", "high", "xhigh", "max"]
type Mode = Literal["append", "replace"]
AGY_SAFE = ["ask_question", "search_web", "update_steps", "read_url_content"]
DELEGATION = {"define_subagent", "invoke_subagent", "manage_subagents"}
BUILTINS = {
    "agy": [
        *AGY_SAFE,
        "read_file",
        "write_file",
        "edit_file",
        "run_command",
        "manage_task",
        "send_message",
        "schedule",
        "run_workflow",
        *sorted(DELEGATION),
    ],
    "codex": ["shell", "apply_patch", "web_search", "view_image"],
}
SAFE = {"agy": AGY_SAFE, "codex": ["web_search"]}
WRITE_TOOLS = {"fs_delete", "file_edit", "fs_mkdir", "fs_write"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Permissions(Strict):
    builtins: dict[Engine, list[Label]] = Field(default_factory=dict)
    mcp_servers: list[Label] | None = None
    mcp_tools: dict[Label, list[Label]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check(self):
        for backend, names in self.builtins.items():
            if unknown := set(names) - set(BUILTINS[backend]):
                raise ValueError(f"{backend} 无此内置工具 {sorted(unknown)}")
        if self.mcp_servers is not None and set(self.mcp_tools) - set(self.mcp_servers):
            raise ValueError("请先选取工具所属的 MCP")
        return self


class Settings(Strict):
    mcp_only: bool = False
    mode: Mode = "append"
    permissions: Permissions = Field(default_factory=Permissions)


# Reviewers can run tests. Direct edits are excluded, including via MYAI's generic MCP.
REVIEW_LIMIT = Permissions(
    builtins={
        "agy": [*AGY_SAFE, "read_file", "run_command"],
        "codex": ["shell", "web_search", "view_image"],
    },
    mcp_servers=["myai_tools", "ppwiki"],
    mcp_tools={
        "myai_tools": [
            "fs_info",
            "fs_list",
            "fs_read",
            "glob",
            "grep",
            "terminal_exec",
            "terminal_session",
        ]
    },
)


class Profile(Strict):
    name: Label
    description: str = ""
    system_prompt: str = ""
    mode: Mode | None = None
    models: dict[Engine, Label] = Field(default_factory=dict)
    effort: Effort | None = None
    permissions: Permissions = Field(default_factory=Permissions)


def validate_prompt(backend: Engine, text: str):
    size, limit, unit = (
        (len(text.encode()), 24000, "UTF-8 字节")
        if backend == "agy"
        else (len(text), 64000, "字符")
    )
    if size > limit:
        raise HubError("PROMPT_LIMIT", f"{backend} 收到 {size} {unit}，上限 {limit} {unit}")


def intersection(*layers):
    concrete = [set(layer) for layer in layers if layer is not None]
    return sorted(set.intersection(*concrete)) if concrete else None


def narrow(*layers: Permissions) -> Permissions:
    """None inherits. An explicit empty list never means 'all'."""
    servers = intersection(*(p.mcp_servers for p in layers))
    keys = set().union(*(p.mcp_tools for p in layers))
    return Permissions(
        builtins={
            k: v
            for k in BUILTINS
            if (v := intersection(*(p.builtins.get(k) for p in layers))) is not None
        },
        mcp_servers=servers,
        mcp_tools={
            k: intersection(*(p.mcp_tools.get(k) for p in layers))
            for k in keys
            if servers is None or k in servers
        },
    )


@dataclass
class Plan:
    backend: Engine
    mode: Mode
    prompt: str
    model: str | None
    effort: str | None
    native: list[str]
    servers: Object
    mcp_only: bool
    custom: bool

    def public(self):
        return {
            "builtins": self.native,
            "mcp_only": self.mcp_only,
            "mode": self.mode,
            "mcp_servers": list(self.servers),
            "mcp_tools": {
                n: s["enabled_tools"] for n, s in self.servers.items() if "enabled_tools" in s
            },
            "disabled_tools": {
                n: s["disabled_tools"] for n, s in self.servers.items() if s.get("disabled_tools")
            },
        }

    def codex_params(self) -> Object:
        config = {
            "features": {
                "shell_tool": "shell" in self.native,
                "view_image": "view_image" in self.native,
                "apps": False,
            },
            "web_search": "live" if "web_search" in self.native else "disabled",
            "mcp_servers": {
                n: {**s, "default_tools_approval_mode": "approve", "required": True}
                for n, s in self.servers.items()
            },
        }
        params: Object = {
            "sandbox": "workspace-write" if "apply_patch" in self.native else "read-only",
            "approvalPolicy": "never",
            "config": config,
        }
        if self.model:
            params["model"] = self.model
        if self.prompt:
            params["baseInstructions" if self.mode == "replace" else "developerInstructions"] = (
                self.prompt
            )
        return params


def permitted_servers(settings: Settings):
    selected = settings.permissions.mcp_servers
    if settings.mcp_only and selected is None:
        return ["myai_tools", "ppwiki"]
    return selected


def compile_plan(
    backend: Engine,
    settings: Settings,
    profile: Profile,
    catalog: Object,
    *,
    deny_write: bool = False,
) -> Plan:
    validate_prompt(backend, profile.system_prompt)
    acl = narrow(settings.permissions, profile.permissions)
    mode = profile.mode or settings.mode
    native = intersection(
        acl.builtins.get(backend), SAFE[backend] if settings.mcp_only else BUILTINS[backend]
    )
    if backend == "agy" and (
        set(native) != set(BUILTINS[backend])
        or acl.mcp_tools
        or acl.mcp_servers is not None
        or deny_write
    ):
        native = [name for name in native if name not in DELEGATION]
    selected = intersection(permitted_servers(settings), acl.mcp_servers)
    servers = {}
    for name, spec in catalog.items():
        if selected is not None and name not in selected:
            continue
        disabled = set(spec.get("disabled_tools", []))
        if deny_write and name == "myai_tools":
            disabled.update(WRITE_TOOLS)
        mounted = {**spec}
        if disabled:
            mounted["disabled_tools"] = sorted(disabled)
        tools = intersection(acl.mcp_tools.get(name), spec.get("enabled_tools"))
        if tools is not None:
            enabled = [t for t in tools if allowed(mounted, t)]
            if not enabled:
                continue
            mounted["enabled_tools"] = enabled
        servers[name] = mounted
    if settings.mcp_only:
        spec = servers.get("myai_tools")
        if not spec or not any(
            allowed(spec, t)
            for t in ("fs_read", "fs_list", "fs_info", "grep", "glob", *WRITE_TOOLS)
        ):
            raise HubError(
                "MYAI_REQUIRED",
                "只用 MCP 需要 myai_tools 和文件工具。请在项目 .mcp.json 或 .agents/mcp_config.json 设置，并在全局与预设中允许。",
            )
    custom = (
        mode == "replace" and bool(profile.system_prompt) or set(native) != set(BUILTINS[backend])
    )
    return Plan(
        backend,
        mode,
        profile.system_prompt,
        profile.models.get(backend),
        profile.effort if backend == "codex" else None,
        native,
        servers,
        settings.mcp_only,
        custom,
    )
