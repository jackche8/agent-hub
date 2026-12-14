"""Pure Codex/AGY slash-command parser, frozen whitelist, and skill resolver (L3, #32)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from ..logic.common import HubError, Object

BUILTIN_CODEX_ORDER: tuple[str, ...] = (
    "compact",
    "review",
    "new",
    "fork",
    "undo",
    "model",
    "mcp",
    "rename",
)
SUPPORTED_CODEX_COMMANDS: frozenset[str] = frozenset(BUILTIN_CODEX_ORDER)

# Frozen against codex-cli 0.177.3 binary table (60 primary commands + 4 aliases = 64).
CODEX_UNSUPPORTED_COMMANDS_VERSION = "0.177.3"
CODEX_UNSUPPORTED_PRIMARY_COMMANDS: frozenset[str] = frozenset(
    {
        "agents",
        "app",
        "approve",
        "apps",
        "archive",
        "btw",
        "cd",
        "clear",
        "config",
        "copy",
        "daemon",
        "daybreak",
        "debug-config",
        "debug-m-drop",
        "debug-m-update",
        "delete",
        "diff",
        "dot",
        "exit",
        "experimental",
        "export",
        "feedback",
        "goal",
        "hooks",
        "ide",
        "import",
        "init",
        "keymap",
        "logout",
        "memories",
        "mention",
        "permissions",
        "pets",
        "plan",
        "plugins",
        "presets",
        "ps",
        "pwd",
        "quit",
        "raw",
        "rc",
        "recap",
        "resume",
        "rollout",
        "setup-default-sandbox",
        "side",
        "skills",
        "status",
        "statusline",
        "stop",
        "subagents",
        "test-approval",
        "theme",
        "title",
        "tui",
        "usage",
        "vim",
        "voice",
        "warnings",
        "worktree",
    }
)
CODEX_UNSUPPORTED_ALIASES: dict[str, str] = {
    "clean": "stop",
    "cwd": "pwd",
    "pet": "pets",
    "remote": "rc",
}
UNSUPPORTED_CODEX_COMMANDS: frozenset[str] = CODEX_UNSUPPORTED_PRIMARY_COMMANDS | frozenset(
    CODEX_UNSUPPORTED_ALIASES
)
UNSUPPORTED_CODEX_COMMANDS_LIST: tuple[str, ...] = tuple(sorted(UNSUPPORTED_CODEX_COMMANDS))

_SCOPE_PRIORITY: dict[str, int] = {"repo": 0, "user": 1, "system": 2, "admin": 3}
_SINGLE_SLASH_RE = re.compile(r"^/([^\s/]+)(?:$|\s)")
_ESCAPED_SLASH_RE = re.compile(r"^\\/([^\s/]+)(?:$|\s)")
_TITLE_MAX_LEN = 72

_BUILTIN_META: dict[str, tuple[str, str | None]] = {
    "compact": ("压缩当前会话的上下文", None),
    "review": (
        "审查代码改动，默认审查未提交的改动",
        "[--base <分支> | --commit <sha> [标题] | <说明>]",
    ),
    "new": ("新建空白会话并切换过去", "[标题]"),
    "fork": ("从当前会话分叉出新会话", "[标题]"),
    "undo": ("撤销最近的回合，原文放回输入框", "[N]"),
    "model": ("查看或切换模型与推理强度", "[<模型> [强度]]"),
    "mcp": ("查看 MCP 服务与可用工具", "[服务]"),
    "rename": ("重命名当前会话", "<标题>"),
}


@dataclass(frozen=True)
class SkillMetadata:
    name: str
    path: str
    description: str
    scope: str | None
    enabled: bool
    default_prompt: str | None = None


@dataclass(frozen=True)
class ResolvedSkills:
    display_items: tuple[Object, ...]
    dispatchable: dict[str, SkillMetadata]
    ascii_index: dict[str, SkillMetadata]


@dataclass(frozen=True)
class PlainPrompt:
    prompt: str


@dataclass(frozen=True)
class EscapedPrompt:
    unescaped: str
    raw: str


@dataclass(frozen=True)
class BuiltinCommand:
    name: str
    raw_args: str
    raw_prompt: str


@dataclass(frozen=True)
class SkillCandidate:
    prefix: Literal["slash", "escaped"]
    name: str
    raw_args: str
    raw_prompt: str


@dataclass(frozen=True)
class UnsupportedCommand:
    name: str
    raw_prompt: str


type SlashResult = (
    PlainPrompt | EscapedPrompt | BuiltinCommand | SkillCandidate | UnsupportedCommand
)


def ascii_lower(token: str) -> str | None:
    """Lowercase pure ASCII tokens only; return None for any non-ASCII token (blocks /forK)."""
    return token.lower() if token.isascii() else None


def extract_candidate_token(prompt: str) -> tuple[Literal["slash", "escaped"], str, int] | None:
    """Extract a leading single-segment /token or \\/token candidate (no leading whitespace or secondary /)."""
    if m := _SINGLE_SLASH_RE.match(prompt):
        return "slash", m.group(1), m.end()
    if m := _ESCAPED_SLASH_RE.match(prompt):
        return "escaped", m.group(1), m.end()
    return None


def parse_codex_prompt(prompt: str) -> SlashResult:
    """Pure synchronous parser for Codex prompts; never strips plain text or skill arguments."""
    cand = extract_candidate_token(prompt)
    if cand is None:
        return PlainPrompt(prompt)
    prefix, token, end = cand
    ascii_name = ascii_lower(token)
    raw_args = prompt[end:]

    if ascii_name is not None and ascii_name in SUPPORTED_CODEX_COMMANDS:
        if prefix == "escaped":
            return EscapedPrompt(unescaped=prompt[1:], raw=prompt)
        return BuiltinCommand(name=ascii_name, raw_args=raw_args, raw_prompt=prompt)

    if ascii_name is not None and ascii_name in UNSUPPORTED_CODEX_COMMANDS:
        if prefix == "escaped":
            return EscapedPrompt(unescaped=prompt[1:], raw=prompt)
        return UnsupportedCommand(name=ascii_name, raw_prompt=prompt)

    return SkillCandidate(prefix=prefix, name=token, raw_args=raw_args, raw_prompt=prompt)


def _single_line(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _skill_description(raw: Object) -> str:
    iface = raw.get("interface")
    if isinstance(iface, dict) and (desc := _single_line(iface.get("shortDescription"))):
        return desc
    return _single_line(raw.get("shortDescription")) or _single_line(raw.get("description"))


def _skill_default_prompt(raw: Object) -> str | None:
    iface = raw.get("interface")
    if isinstance(iface, dict):
        dp = iface.get("defaultPrompt")
        if isinstance(dp, str) and dp.strip():
            return dp
    return None


def _skill_scope(raw: Object) -> str | None:
    scope = raw.get("scope")
    return scope if isinstance(scope, str) and scope in _SCOPE_PRIORITY else None


def _command_item(
    name: str,
    kind: Literal["builtin", "skill", "cli"],
    source: Literal["codex_builtin", "codex_skill", "agy_acp"],
    description: str,
    argument_hint: str | None,
    *,
    available: bool = True,
    unavailable_reason: str | None = None,
    scope: str | None = None,
) -> Object:
    return {
        "name": name,
        "kind": kind,
        "description": description,
        "argument_hint": argument_hint,
        "available": available,
        "unavailable_reason": None if available else unavailable_reason,
        "scope": scope,
        "source": source,
    }


def resolve_codex_skills(raw_skills: Sequence[Object]) -> ResolvedSkills:
    """Turn Codex skills/list output into display items and dispatchable skill lookup tables."""
    indexed: list[tuple[int, int, str, Object]] = []
    for idx, entry in enumerate(raw_skills):
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        scope = entry.get("scope")
        rank = _SCOPE_PRIORITY.get(scope, 4) if isinstance(scope, str) else 4
        indexed.append((rank, idx, name, entry))
    indexed.sort(key=lambda row: (row[0], row[1]))

    groups: dict[str, list[Object]] = {}
    for _, _, name, entry in indexed:
        groups.setdefault(name, []).append(entry)

    display_items: list[Object] = []
    dispatchable: dict[str, SkillMetadata] = {}

    for name, entries in groups.items():
        first_enabled = next((e for e in entries if bool(e.get("enabled"))), None)
        chosen = first_enabled or entries[0]
        desc = _skill_description(chosen)
        scope = _skill_scope(chosen)

        if any(ch.isspace() for ch in name) or "/" in name:
            reason = "技能名包含空白或 '/'，无法通过单段 /命令 触发"
        elif (low := ascii_lower(name)) is not None and low in SUPPORTED_CODEX_COMMANDS:
            reason = f"与内置命令 /{low} 同名，已保留内置命令"
        elif (low := ascii_lower(name)) is not None and low in UNSUPPORTED_CODEX_COMMANDS:
            reason = f"与 Codex 原生命令 /{low} 同名，无法通过 /命令 触发"
        else:
            enabled_with_path = next(
                (
                    e
                    for e in entries
                    if bool(e.get("enabled"))
                    and isinstance(e.get("path"), str)
                    and bool(e["path"].strip())
                ),
                None,
            )
            if enabled_with_path is not None:
                meta = SkillMetadata(
                    name=name,
                    path=enabled_with_path["path"],
                    description=_skill_description(enabled_with_path),
                    scope=_skill_scope(enabled_with_path),
                    enabled=True,
                    default_prompt=_skill_default_prompt(enabled_with_path),
                )
                dispatchable[name] = meta
                display_items.append(
                    _command_item(
                        name, "skill", "codex_skill", meta.description, None, scope=meta.scope
                    )
                )
                continue
            reason = (
                "该 skill 已在 Codex 配置中禁用"
                if first_enabled is None
                else "该 skill 缺少有效路径，无法调用"
            )
        display_items.append(
            _command_item(
                name,
                "skill",
                "codex_skill",
                desc,
                None,
                available=False,
                unavailable_reason=reason,
                scope=scope,
            )
        )

    ascii_buckets: dict[str, list[SkillMetadata]] = {}
    for exact_name, meta in dispatchable.items():
        if (low := ascii_lower(exact_name)) is not None:
            ascii_buckets.setdefault(low, []).append(meta)
    ascii_index = {low: items[0] for low, items in ascii_buckets.items() if len(items) == 1}
    return ResolvedSkills(tuple(display_items), dispatchable, ascii_index)


def lookup_dispatchable_skill(resolved: ResolvedSkills, token: str) -> SkillMetadata | None:
    """Exact lookup first; pure-ASCII unique case-insensitive fallback only."""
    if (exact := resolved.dispatchable.get(token)) is not None:
        return exact
    if (low := ascii_lower(token)) is not None:
        return resolved.ascii_index.get(low)
    return None


def resolve_skill_candidate(
    cand: SkillCandidate, raw_skills: Sequence[Object]
) -> list[Object] | None:
    """Resolve a SkillCandidate against live skills/list output; return None to send raw_prompt verbatim."""
    skill = lookup_dispatchable_skill(resolve_codex_skills(raw_skills), cand.name)
    if skill is None:
        return None
    if cand.prefix == "escaped":
        return [{"type": "text", "text": cand.raw_prompt[1:]}]
    return build_skill_input_items(skill, cand.raw_args)


def codex_builtin_commands(
    *,
    has_thread: bool,
    undo_available: bool,
    undo_reason: str | None = None,
) -> list[Object]:
    """Build the 8 Codex built-in CommandItem dicts in deterministic display order."""
    items: list[Object] = []
    for name in BUILTIN_CODEX_ORDER:
        desc, hint = _BUILTIN_META[name]
        available = True
        reason: str | None = None
        if name in ("compact", "fork") and not has_thread:
            available, reason = False, "请先发送至少一轮对话"
        elif name == "undo" and not undo_available:
            available, reason = False, undo_reason or "当前会话没有可撤销的回合"
        items.append(
            _command_item(
                name,
                "builtin",
                "codex_builtin",
                desc,
                hint,
                available=available,
                unavailable_reason=reason,
            )
        )
    return items


def normalize_agy_commands(raw_commands: Sequence[Object]) -> list[Object]:
    """Normalize ACP available_commands_update entries into the unified CommandItem shape."""
    items: list[Object] = []
    for entry in raw_commands:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        inp = entry.get("input")
        hint = _single_line(inp.get("hint")) if isinstance(inp, dict) else ""
        items.append(
            _command_item(
                name,
                "cli",
                "agy_acp",
                _single_line(entry.get("description")),
                hint or None,
            )
        )
    return items


def parse_compact_args(raw_args: str) -> None:
    if raw_args.strip():
        raise HubError("INVALID_PARAMS", "/compact 不接受额外参数")


def parse_review_args(raw_args: str) -> Object:
    text = raw_args.strip()
    if not text:
        return {"type": "uncommittedChanges"}
    head = text.split(None, 1)[0]
    if head == "--base":
        parts = text.split()
        if len(parts) != 2:
            raise HubError("INVALID_PARAMS", "用法：/review --base <分支名>")
        return {"type": "baseBranch", "branch": parts[1]}
    if head == "--commit":
        parts = text.split(None, 2)
        if len(parts) < 2:
            raise HubError("INVALID_PARAMS", "用法：/review --commit <sha> [标题]")
        target: Object = {"type": "commit", "sha": parts[1]}
        if len(parts) == 3 and (title := parts[2].strip()):
            target["title"] = title
        return target
    return {"type": "custom", "instructions": text}


def parse_title_args(raw_args: str, *, required: bool = False) -> str | None:
    cleaned = " ".join(raw_args.split())[:_TITLE_MAX_LEN]
    if not cleaned:
        if required:
            raise HubError("INVALID_PARAMS", "请提供非空标题")
        return None
    return cleaned


def parse_undo_args(raw_args: str) -> int:
    parts = raw_args.split()
    if not parts:
        return 1
    if len(parts) == 1 and parts[0].isascii() and parts[0].isdigit() and (n := int(parts[0])) >= 1:
        return n
    raise HubError("INVALID_PARAMS", "用法：/undo [正整数 N]")


def parse_model_args(raw_args: str) -> tuple[str | None, str | None]:
    parts = raw_args.split()
    if not parts:
        return None, None
    if len(parts) == 1:
        return parts[0], None
    if len(parts) == 2:
        return parts[0], parts[1]
    raise HubError("INVALID_PARAMS", "用法：/model [<模型> [推理强度]]")


def parse_mcp_args(raw_args: str) -> str | None:
    parts = raw_args.split()
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    raise HubError("INVALID_PARAMS", "用法：/mcp [服务名]")


def build_skill_input_items(skill: SkillMetadata, raw_args: str) -> list[Object]:
    """Assemble Codex turn/start input items for a resolved skill (preserving raw_args verbatim)."""
    items: list[Object] = [{"type": "skill", "name": skill.name, "path": skill.path}]
    if raw_args:
        items.append({"type": "text", "text": raw_args})
    elif skill.default_prompt:
        items.append({"type": "text", "text": skill.default_prompt})
    return items
