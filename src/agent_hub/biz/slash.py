"""Pure Codex/AGY slash-command parser, frozen whitelist, and skill resolver (L3)."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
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

# Allowlist of discovery-only failures that may degrade under D4-1.
# Shutdown (SERVICE_DRAINING) and permission/auth/policy/config errors MUST NEVER degrade.
DEGRADABLE_SKILL_DISCOVERY_ERRORS: frozenset[str] = frozenset(
    {
        "RPC_TIMEOUT",
        "CLI_EXITED",
        "CLI_RPC_ERROR",
        "CLI_START_FAILED",
        "PROTOCOL_ERROR",
        "SKILLS_UNAVAILABLE",
    }
)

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
    available_names: frozenset[str]


@dataclass(frozen=True)
class PlainPrompt:
    prompt: str
    notice: str | None = None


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
class SkillCommand:
    skill: SkillMetadata
    raw_args: str
    raw_prompt: str


@dataclass(frozen=True)
class UnsupportedCommand:
    name: str
    raw_prompt: str


type SlashResult = PlainPrompt | EscapedPrompt | BuiltinCommand | SkillCommand | UnsupportedCommand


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


def _single_line(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _skill_description(raw: Object) -> str:
    iface = raw.get("interface")
    if isinstance(iface, dict):
        if desc := _single_line(iface.get("shortDescription")):
            return desc
    if desc := _single_line(raw.get("shortDescription")):
        return desc
    return _single_line(raw.get("description"))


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
    """Single source of truth turning Codex skills/list output into display + dispatch views."""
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
    # Stable sort by scope priority (repo > user > system > admin), keeping original order within scope.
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
            display_items.append(
                _command_item(
                    name,
                    "skill",
                    "codex_skill",
                    desc,
                    None,
                    available=False,
                    unavailable_reason="技能名包含空白或 '/'，无法通过单段 /命令 触发，请改名或以普通文本 $skill 引用",
                    scope=scope,
                )
            )
            continue

        ascii_name = ascii_lower(name)
        if ascii_name is not None and ascii_name in SUPPORTED_CODEX_COMMANDS:
            display_items.append(
                _command_item(
                    name,
                    "skill",
                    "codex_skill",
                    desc,
                    None,
                    available=False,
                    unavailable_reason=f"与内置命令 /{ascii_name} 同名，已保留内置命令",
                    scope=scope,
                )
            )
            continue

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
        if enabled_with_path is None:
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
            continue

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
                name,
                "skill",
                "codex_skill",
                meta.description,
                None,
                available=True,
                scope=meta.scope,
            )
        )

    ascii_buckets: dict[str, list[SkillMetadata]] = {}
    available_names: set[str] = set()
    for exact_name, meta in dispatchable.items():
        available_names.add(exact_name)
        if (low := ascii_lower(exact_name)) is not None:
            available_names.add(low)
            ascii_buckets.setdefault(low, []).append(meta)
    ascii_index = {low: items[0] for low, items in ascii_buckets.items() if len(items) == 1}

    return ResolvedSkills(
        display_items=tuple(display_items),
        dispatchable=dispatchable,
        ascii_index=ascii_index,
        available_names=frozenset(available_names),
    )


def lookup_dispatchable_skill(resolved: ResolvedSkills, token: str) -> SkillMetadata | None:
    """Exact lookup first; pure-ASCII unique case-insensitive fallback only."""
    if (exact := resolved.dispatchable.get(token)) is not None:
        return exact
    if (low := ascii_lower(token)) is not None:
        return resolved.ascii_index.get(low)
    return None


def matches_available_name(token: str, available_names: frozenset[str]) -> bool:
    """Check whether token matches any exact or pure-ASCII lowercase name in available_names."""
    if token in available_names:
        return True
    low = ascii_lower(token)
    return low is not None and low in available_names


def classify_codex_prompt_sync(prompt: str, resolved: ResolvedSkills) -> SlashResult:
    """Classify a Codex prompt given an already-resolved skill snapshot (zero I/O)."""
    cand = extract_candidate_token(prompt)
    if cand is None:
        return PlainPrompt(prompt)
    prefix, token, end = cand
    ascii_name = ascii_lower(token)

    # Category 1: 8 built-in commands (highest priority, pure ASCII).
    if ascii_name is not None and ascii_name in SUPPORTED_CODEX_COMMANDS:
        if prefix == "escaped":
            return EscapedPrompt(unescaped=prompt[1:], raw=prompt)
        return BuiltinCommand(name=ascii_name, raw_args=prompt[end:].strip(), raw_prompt=prompt)

    # Category 3: currently available single-segment skills (higher priority than Category 2).
    if (matched_skill := lookup_dispatchable_skill(resolved, token)) is not None:
        if prefix == "escaped":
            return EscapedPrompt(unescaped=prompt[1:], raw=prompt)
        return SkillCommand(skill=matched_skill, raw_args=prompt[end:].strip(), raw_prompt=prompt)

    # Category 2: frozen 0.177.3 unsupported native Codex commands (pure ASCII).
    if ascii_name is not None and ascii_name in UNSUPPORTED_CODEX_COMMANDS:
        if prefix == "escaped":
            return EscapedPrompt(unescaped=prompt[1:], raw=prompt)
        return UnsupportedCommand(name=ascii_name, raw_prompt=prompt)

    return PlainPrompt(prompt)


def classify_on_discovery_failure(
    prompt: str,
    *,
    last_known_available_names: frozenset[str],
    reason: str,
) -> SlashResult:
    """D4-1 degraded classification when Codex skill discovery fails (never for shutdown/auth/policy)."""
    cand = extract_candidate_token(prompt)
    if cand is None:
        return PlainPrompt(prompt)
    prefix, token, end = cand
    ascii_name = ascii_lower(token)

    if ascii_name is not None and ascii_name in SUPPORTED_CODEX_COMMANDS:
        if prefix == "escaped":
            return EscapedPrompt(unescaped=prompt[1:], raw=prompt)
        return BuiltinCommand(name=ascii_name, raw_args=prompt[end:].strip(), raw_prompt=prompt)

    if matches_available_name(token, last_known_available_names):
        raise HubError(
            "SKILLS_UNAVAILABLE",
            f"Codex skills 发现失败（{reason}），无法确认 /{token} 是否仍可用，请稍后重试",
        )

    if ascii_name is not None and ascii_name in UNSUPPORTED_CODEX_COMMANDS:
        if prefix == "escaped":
            return EscapedPrompt(unescaped=prompt[1:], raw=prompt)
        return UnsupportedCommand(name=ascii_name, raw_prompt=prompt)

    return PlainPrompt(
        prompt,
        notice=f"Codex skills 发现失败（{reason}），已按普通文本发送",
    )


async def classify_codex_prompt(
    prompt: str,
    *,
    load_skills: Callable[[], Awaitable[ResolvedSkills | Sequence[Object]]],
    last_known_available_names: frozenset[str] = frozenset(),
) -> SlashResult:
    """Unified async classifier for / and \\/ candidates with zero-probe fast paths and D4-1 failure handling."""
    cand = extract_candidate_token(prompt)
    if cand is None:
        return PlainPrompt(prompt)
    prefix, token, end = cand
    ascii_name = ascii_lower(token)

    # Category 1: zero-probe fast path for both / and \/.
    if ascii_name is not None and ascii_name in SUPPORTED_CODEX_COMMANDS:
        if prefix == "escaped":
            return EscapedPrompt(unescaped=prompt[1:], raw=prompt)
        return BuiltinCommand(name=ascii_name, raw_args=prompt[end:].strip(), raw_prompt=prompt)

    # Non-Category-1 candidates (/ and \/) share the exact same skill discovery path (D2-2).
    try:
        loaded = await load_skills()
    except HubError as exc:
        if exc.code in DEGRADABLE_SKILL_DISCOVERY_ERRORS:
            return classify_on_discovery_failure(
                prompt,
                last_known_available_names=last_known_available_names,
                reason=str(exc),
            )
        raise

    resolved = loaded if isinstance(loaded, ResolvedSkills) else resolve_codex_skills(loaded)
    return classify_codex_prompt_sync(prompt, resolved)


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
            available = False
            reason = "请先发送至少一轮对话"
        elif name == "undo" and not undo_available:
            available = False
            reason = undo_reason or "当前会话没有可撤销的回合"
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
                available=True,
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
    if len(parts) > 1:
        raise HubError("INVALID_PARAMS", "用法：/undo [正整数 N]")
    tok = parts[0]
    if not (tok.isascii() and tok.isdigit()):
        raise HubError("INVALID_PARAMS", "用法：/undo [正整数 N]")
    n = int(tok)
    if n < 1:
        raise HubError("INVALID_PARAMS", "用法：/undo [正整数 N]")
    return n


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
