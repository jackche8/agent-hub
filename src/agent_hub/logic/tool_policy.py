"""Compile immutable global → preset → agent intersections into native CLI options."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .common import Engine, HubError, Object
from .mcp_catalog import allowed

type Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
type Effort = Label
type Mode = Literal["append", "replace"]
type FileToolsState = Literal["native", "mcp_verified", "mcp_unverified", "none"]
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
FILE_TOOLS = {"fs_read", "fs_list", "fs_info", "grep", "glob", *WRITE_TOOLS}
NATIVE_FILE_TOOLS = {
    "agy": {"read_file", "write_file", "edit_file", "run_command"},
    "codex": {"shell", "apply_patch"},
}
AGY_BASE_PROMPT = "Assist the user in this project."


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


# Reviewers can run tests (Codex uses workspace-write when shell is enabled;
# workspace changes are reported after each turn). Direct edits are excluded,
# including via MYAI's generic MCP.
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


def agy_prompt(text: str, *, mode: Mode = "append", mcp_only: bool = False) -> str:
    if mcp_only and mode == "append":
        return AGY_BASE_PROMPT + ("\n\n" + text if text else "")
    return text


def validate_prompt(backend: Engine, text: str, *, mode: Mode = "append", mcp_only: bool = False):
    rendered = agy_prompt(text, mode=mode, mcp_only=mcp_only) if backend == "agy" else text
    size, limit, unit = (
        (len(rendered.encode()), 24000, "UTF-8 字节")
        if backend == "agy"
        else (len(rendered), 64000, "字符")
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
    conflict: Object | None = None
    file_tools: FileToolsState = "none"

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
            "conflict": self.conflict,
            "file_tools": self.file_tools,
        }

    def codex_params(self) -> Object:
        config: Object = {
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
        if self.effort:
            config["model_reasoning_effort"] = self.effort
        writable = "shell" in self.native or "apply_patch" in self.native
        params: Object = {
            "sandbox": "workspace-write" if writable else "read-only",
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


def native_tools(backend: Engine, settings: Settings, acl: Permissions, deny_write: bool):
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
    return native


def widened(
    before: Settings, after: Settings, old: Object | None = None, new: Object | None = None
):
    """Compare both backends and open-ended MCP allow-lists, not one project's catalog."""

    def effective(settings, preset):
        acl = settings.permissions
        deny = False
        if preset:
            acl = narrow(acl, Permissions.model_validate(preset["permissions"]))
            deny = preset["deny_write"]
        return acl, deny, intersection(permitted_servers(settings), acl.mcp_servers)

    previous, was_denied, prior = effective(before, old)
    current, denied, selected = effective(after, new)
    changes = []
    if before.mcp_only and not after.mcp_only:
        changes.append("关闭只用 MCP")
    for backend in BUILTINS:
        added = set(native_tools(backend, after, current, denied)).difference(
            native_tools(backend, before, previous, was_denied)
        )
        if added:
            changes.append(f"{backend}: {', '.join(sorted(added))}")
    if prior is not None and selected is None:
        changes.append("MCP 服务改为全部")
    # None includes future names. Check every exception to inheritance as well.
    for name in sorted(
        set(selected or []) | previous.mcp_tools.keys() | current.mcp_tools.keys() | {"myai_tools"}
    ):
        if selected is not None and name not in selected:
            continue
        left = previous.mcp_tools.get(name)
        if prior is not None and name not in prior:
            left = []
        right = current.mcp_tools.get(name)
        if right is None:
            if left is not None or (name == "myai_tools" and was_denied and not denied):
                changes.append(f"{name}: 放宽工具限制")
            continue
        prior_spec = {"enabled_tools": left} if left is not None else {}
        if name == "myai_tools" and was_denied:
            prior_spec["disabled_tools"] = WRITE_TOOLS
        added = {t for t in right if not allowed(prior_spec, t)}
        if name == "myai_tools" and denied:
            added -= WRITE_TOOLS
        if added:
            changes.append(f"{name}: {', '.join(sorted(added))}")
    return changes


def mount_tools(name: str, spec: Object, acl: Permissions, deny_write: bool):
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
            return None
        mounted["enabled_tools"] = enabled
    return mounted


def mounted_servers(
    settings: Settings, acl: Permissions, catalog: Object, deny_write: bool
) -> Object:
    selected = intersection(permitted_servers(settings), acl.mcp_servers)
    servers = {}
    for name, spec in catalog.items():
        if selected is not None and name not in selected:
            continue
        if (mounted := mount_tools(name, spec, acl, deny_write)) is not None:
            servers[name] = mounted
    return servers


def myai_conflict(settings: Settings, servers: Object) -> Object | None:
    if settings.mcp_only:
        spec = servers.get("myai_tools")
        if not spec or not any(allowed(spec, t) for t in FILE_TOOLS):
            return HubError(
                "MYAI_REQUIRED",
                "只用 MCP 需要 myai_tools 和文件工具。请在项目 .mcp.json 或 .agents/mcp_config.json 设置，并在全局与预设中允许。",
            ).payload()
    return None


def spec_digest(spec: Object) -> str:
    return hashlib.sha256(
        json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def configured_mcp_files(servers: Object) -> Object | None:
    spec = servers.get("myai_tools")
    if spec and any(allowed(spec, t) for t in FILE_TOOLS):
        return spec
    return None


def file_tools_state(
    backend: Engine,
    native: list[str],
    servers: Object,
    probe: Callable[[str, str], bool | None] | None = None,
) -> FileToolsState:
    if NATIVE_FILE_TOOLS[backend].intersection(native):
        return "native"
    spec = configured_mcp_files(servers)
    if not spec:
        return "none"
    verified = probe("myai_tools", spec_digest(spec)) if probe else None
    if verified is True:
        return "mcp_verified"
    if verified is False:
        return "none"
    return "mcp_unverified"


def has_file_tools(plan: Plan) -> bool:
    return bool(
        NATIVE_FILE_TOOLS[plan.backend].intersection(plan.native)
        or configured_mcp_files(plan.servers)
    )


def plan_warnings(
    plan: Plan, *, verified_empty: bool = False, probe_error: str | None = None
) -> list[str]:
    native_names = "/".join(sorted(NATIVE_FILE_TOOLS[plan.backend]))
    if verified_empty:
        return [
            f"已检查 myai_tools，该 Agent 没有文件读写工具：当前有效权限未开启内置文件/命令工具（{native_names}），"
            "且 myai_tools 实际未提供允许的文件工具。如需访问项目文件，请检查项目 .mcp.json 中 myai_tools 的配置和工具权限，"
            "或改用带文件或终端能力的预设（如 coder、reviewer）。"
        ]
    if probe_error:
        return [
            f"按配置推断 myai_tools 可能提供文件工具，但探测失败（{probe_error}）；"
            f"当前有效权限未开启内置文件/命令工具（{native_names}）。如需访问项目文件，"
            "请检查项目 .mcp.json 中 myai_tools 的服务状态，或改用带文件或终端能力的预设（如 coder、reviewer）。"
        ]
    if has_file_tools(plan):
        return []
    return [
        f"按配置推断，该 Agent 没有文件读写工具：当前有效权限未开启内置文件/命令工具（{native_names}），"
        "且配置中未包含 myai_tools 的文件工具。如需访问项目文件，请改用带文件或终端能力的预设"
        "（如 coder、reviewer），或放开对应内置工具，或在项目 .mcp.json 登记并允许 myai_tools。"
    ]


def compile_plan(
    backend: Engine,
    settings: Settings,
    profile: Profile,
    catalog: Object,
    *,
    deny_write: bool = False,
    strict: bool = True,
    probe: Callable[[str, str], bool | None] | None = None,
) -> Plan:
    mode = profile.mode or settings.mode
    validate_prompt(backend, profile.system_prompt, mode=mode, mcp_only=settings.mcp_only)
    acl = narrow(settings.permissions, profile.permissions)
    native = native_tools(backend, settings, acl, deny_write)
    servers = mounted_servers(settings, acl, catalog, deny_write)
    conflict = myai_conflict(settings, servers)
    if conflict and strict:
        raise HubError(conflict["code"], conflict["message"])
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
        conflict,
        file_tools_state(backend, native, servers, probe),
    )
