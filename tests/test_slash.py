"""Unit tests for L3 pure slash-command parser, frozen whitelist, escaping, and skill resolver."""

from __future__ import annotations

import pytest

from agent_hub.biz.slash import (
    BUILTIN_CODEX_ORDER,
    CODEX_UNSUPPORTED_ALIASES,
    CODEX_UNSUPPORTED_COMMANDS_VERSION,
    CODEX_UNSUPPORTED_PRIMARY_COMMANDS,
    DEGRADABLE_SKILL_DISCOVERY_ERRORS,
    SUPPORTED_CODEX_COMMANDS,
    UNSUPPORTED_CODEX_COMMANDS,
    UNSUPPORTED_CODEX_COMMANDS_LIST,
    BuiltinCommand,
    EscapedPrompt,
    PlainPrompt,
    ResolvedSkills,
    SkillCommand,
    SkillMetadata,
    UnsupportedCommand,
    ascii_lower,
    build_skill_input_items,
    classify_codex_prompt,
    classify_codex_prompt_sync,
    codex_builtin_commands,
    extract_candidate_token,
    lookup_dispatchable_skill,
    normalize_agy_commands,
    parse_compact_args,
    parse_mcp_args,
    parse_model_args,
    parse_review_args,
    parse_title_args,
    parse_undo_args,
    resolve_codex_skills,
)
from agent_hub.logic.common import HubError


def _raw_skill(
    name: str,
    *,
    path: str = "/skills/SKILL.md",
    scope: str = "repo",
    enabled: bool = True,
    description: str = "desc",
    short_description: str | None = None,
    interface: dict | None = None,
) -> dict:
    item: dict = {
        "name": name,
        "path": path,
        "scope": scope,
        "enabled": enabled,
        "description": description,
    }
    if short_description is not None:
        item["shortDescription"] = short_description
    if interface is not None:
        item["interface"] = interface
    return item


def test_whitelist_frozen_invariants():
    assert CODEX_UNSUPPORTED_COMMANDS_VERSION == "0.177.3"
    assert len(BUILTIN_CODEX_ORDER) == 8
    assert SUPPORTED_CODEX_COMMANDS == frozenset(
        {"compact", "review", "new", "fork", "undo", "model", "mcp", "rename"}
    )
    assert len(CODEX_UNSUPPORTED_PRIMARY_COMMANDS) == 60
    assert CODEX_UNSUPPORTED_ALIASES == {
        "clean": "stop",
        "cwd": "pwd",
        "pet": "pets",
        "remote": "rc",
    }
    assert set(CODEX_UNSUPPORTED_ALIASES.values()) <= CODEX_UNSUPPORTED_PRIMARY_COMMANDS
    assert len(UNSUPPORTED_CODEX_COMMANDS) == 64
    assert UNSUPPORTED_CODEX_COMMANDS_LIST == tuple(sorted(UNSUPPORTED_CODEX_COMMANDS))
    assert SUPPORTED_CODEX_COMMANDS.isdisjoint(UNSUPPORTED_CODEX_COMMANDS)
    for name in SUPPORTED_CODEX_COMMANDS | UNSUPPORTED_CODEX_COMMANDS:
        assert name.isascii() and name == name.lower()
        assert "/" not in name and not any(ch.isspace() for ch in name)


def test_misclassification_corpus_and_ascii_rules():
    empty = resolve_codex_skills([])

    # Paths, URLs, Chinese text, code, /tmp 请看, Unicode confusables must ALL stay PlainPrompt.
    plain_samples = [
        # Paths
        "/usr/bin/x",
        "/usr/bin/env python3",
        "/var/log/syslog 请看",
        "/tmp 请看",
        "/tmp",
        "/.env",
        "/.gitignore 检查",
        "./scripts/gate.py",
        "../README.md",
        r"\/usr/bin/x",
        r"\/tmp 请看",
        r"\/.env",
        # URLs
        "https://example.com/compact",
        "http://127.0.0.1:4320/api/health",
        "file:///tmp/a.txt",
        # Chinese text
        "请看 /tmp 和 /compact",
        "帮我执行 /status",
        "/中文不存在 说明",
        "你好世界",
        r"\/中文不存在 说明",
        # Code / comments / whitespace / bare slashes
        "// TODO: fix this",
        "/* block comment */",
        "/a/b/c",
        "  /compact",
        "\t/fork",
        "\n/review",
        "/",
        "/ ",
        r"\/",
        r"\/ ",
        "/abc/g 匹配正则",
        # Unicode confusables (Kelvin sign U+212A, Turkish dotted I U+0130)
        "/for\u212a",
        "/for\u212a 标题",
        r"\/for\u212a",
        "/\u0130nit",
        "/st\u00e4tus",
    ]
    for sample in plain_samples:
        res = classify_codex_prompt_sync(sample, empty)
        assert res == PlainPrompt(sample), f"misclassified {sample!r} -> {res!r}"

    # Pure ASCII case-insensitivity: /forK (ASCII 'K' U+004B) -> builtin fork; /StAtUs -> unsupported status.
    assert ascii_lower("forK") == "fork"
    assert ascii_lower("for\u212a") is None
    assert classify_codex_prompt_sync("/forK 新分支", empty) == BuiltinCommand(
        name="fork", raw_args="新分支", raw_prompt="/forK 新分支"
    )
    assert classify_codex_prompt_sync("/COMPACT", empty) == BuiltinCommand(
        name="compact", raw_args="", raw_prompt="/COMPACT"
    )
    assert classify_codex_prompt_sync("/StAtUs now", empty) == UnsupportedCommand(
        name="status", raw_prompt="/StAtUs now"
    )
    assert classify_codex_prompt_sync("/REMOTE", empty) == UnsupportedCommand(
        name="remote", raw_prompt="/REMOTE"
    )

    # Confirm extraction boundaries on multiline and trailing whitespace.
    assert extract_candidate_token("/review\nline1\n  line2") == ("slash", "review", 8)
    assert classify_codex_prompt_sync("/review\nline1\n  line2", empty) == BuiltinCommand(
        name="review", raw_args="line1\n  line2", raw_prompt="/review\nline1\n  line2"
    )


def test_resolve_codex_skills_rules_and_priority():
    raw = [
        # Same name across scopes: repo (.agents before .codex) > user > system > admin.
        _raw_skill("deploy", path="/sys/deploy/SKILL.md", scope="system", enabled=True),
        _raw_skill("deploy", path="/user/deploy/SKILL.md", scope="user", enabled=True),
        _raw_skill(
            "deploy",
            path="/proj/.agents/skills/deploy/SKILL.md",
            scope="repo",
            enabled=False,
        ),
        _raw_skill(
            "deploy",
            path="/proj/.codex/skills/deploy/SKILL.md",
            scope="repo",
            enabled=True,
            description="fallback desc",
            short_description="legacy short",
            interface={"shortDescription": "优先短描述\n换行", "defaultPrompt": "默认提示"},
        ),
        # All disabled -> greyed out in display_items, MUST NOT enter dispatchable (D2-1).
        _raw_skill("tmp", path="/proj/tmp/SKILL.md", scope="repo", enabled=False),
        _raw_skill("plan", path="/proj/plan/SKILL.md", scope="repo", enabled=False),
        # Enabled skill shadowing an unsupported native command ("diff") -> Category 3 beats Category 2.
        _raw_skill("diff", path="/proj/diff/SKILL.md", scope="repo", enabled=True),
        # Builtin name collision -> greyed out, builtin keeps priority.
        _raw_skill("Review", path="/proj/review/SKILL.md", scope="repo", enabled=True),
        # Invalid single-segment names (whitespace or '/') -> greyed out, excluded from dispatchable.
        _raw_skill("my skill", path="/proj/s1/SKILL.md", scope="repo", enabled=True),
        _raw_skill("a/b", path="/proj/s2/SKILL.md", scope="repo", enabled=True),
        # Enabled but empty path -> unavailable, excluded from dispatchable.
        _raw_skill("broken-path", path="   ", scope="repo", enabled=True),
        # Valid non-ASCII / digit / dot / colon names.
        _raw_skill("校对", path="/proj/proofread/SKILL.md", scope="repo", enabled=True),
        _raw_skill("3d-render", path="/proj/3d/SKILL.md", scope="user", enabled=True),
        _raw_skill("foo.bar", path="/proj/fb/SKILL.md", scope="user", enabled=True),
        _raw_skill("ns:act", path="/proj/na/SKILL.md", scope="admin", enabled=True),
        # Two distinct exact ASCII names differing only by case -> exact lookup works, ASCII fallback suppressed.
        _raw_skill("Echo", path="/proj/Echo/SKILL.md", scope="repo", enabled=True),
        _raw_skill("echo", path="/proj/echo/SKILL.md", scope="repo", enabled=True),
        # Malformed entries safely skipped.
        {"name": "", "path": "/x", "enabled": True},
        "not-a-dict",  # type: ignore[list-item]
    ]

    resolved = resolve_codex_skills(raw)
    by_name = {item["name"]: item for item in resolved.display_items}

    # Repo .codex enabled won over disabled .agents and over user/system; only 1 display item emitted.
    assert [i["name"] for i in resolved.display_items].count("deploy") == 1
    assert resolved.dispatchable["deploy"].path == "/proj/.codex/skills/deploy/SKILL.md"
    assert resolved.dispatchable["deploy"].description == "优先短描述 换行"
    assert resolved.dispatchable["deploy"].default_prompt == "默认提示"
    assert by_name["deploy"]["available"] is True
    assert by_name["deploy"]["unavailable_reason"] is None
    assert by_name["deploy"]["scope"] == "repo"
    assert by_name["deploy"]["source"] == "codex_skill"

    # Disabled skills stay visible & greyed out, never enter dispatchable.
    for disabled_name in ("tmp", "plan"):
        assert disabled_name not in resolved.dispatchable
        assert by_name[disabled_name]["available"] is False
        assert "禁用" in by_name[disabled_name]["unavailable_reason"]

    # Builtin collision, whitespace/'/', empty path stay greyed out and non-dispatchable.
    assert "Review" not in resolved.dispatchable
    assert by_name["Review"]["available"] is False
    assert "/review" in by_name["Review"]["unavailable_reason"]
    for bad in ("my skill", "a/b", "broken-path"):
        assert bad not in resolved.dispatchable
        assert by_name[bad]["available"] is False

    # Category priority & lookup behavior.
    assert classify_codex_prompt_sync("/tmp 请看", resolved) == PlainPrompt("/tmp 请看")
    assert classify_codex_prompt_sync("/plan", resolved) == UnsupportedCommand(
        name="plan", raw_prompt="/plan"
    )
    diff_cmd = classify_codex_prompt_sync("/diff HEAD~1", resolved)
    assert isinstance(diff_cmd, SkillCommand) and diff_cmd.skill.name == "diff"
    assert diff_cmd.raw_args == "HEAD~1"

    review_cmd = classify_codex_prompt_sync("/Review --base main", resolved)
    assert review_cmd == BuiltinCommand(
        name="review", raw_args="--base main", raw_prompt="/Review --base main"
    )

    # Exact + pure-ASCII unique case-insensitive lookup vs ambiguous ASCII case collision.
    assert lookup_dispatchable_skill(resolved, "DEPLOY") == resolved.dispatchable["deploy"]
    assert lookup_dispatchable_skill(resolved, "deplo\u212a") is None
    assert lookup_dispatchable_skill(resolved, "校对") == resolved.dispatchable["校对"]
    assert lookup_dispatchable_skill(resolved, "3d-render") == resolved.dispatchable["3d-render"]
    assert lookup_dispatchable_skill(resolved, "foo.bar") == resolved.dispatchable["foo.bar"]
    assert lookup_dispatchable_skill(resolved, "ns:act") == resolved.dispatchable["ns:act"]
    assert lookup_dispatchable_skill(resolved, "Echo").path == "/proj/Echo/SKILL.md"  # type: ignore[union-attr]
    assert lookup_dispatchable_skill(resolved, "echo").path == "/proj/echo/SKILL.md"  # type: ignore[union-attr]
    assert lookup_dispatchable_skill(resolved, "ECHO") is None
    assert "echo" in resolved.available_names and "Echo" in resolved.available_names


async def test_classify_async_escaping_symmetry_and_zero_probe():
    calls = 0
    raw = [
        _raw_skill("校对", path="/proj/proofread/SKILL.md", scope="repo", enabled=True),
        _raw_skill("tmp", path="/proj/tmp/SKILL.md", scope="repo", enabled=False),
    ]

    async def loader():
        nonlocal calls
        calls += 1
        return raw

    # Non-candidate and Category 1 (/ and \/) MUST NOT invoke loader (zero-probe fast path).
    assert await classify_codex_prompt("普通消息", load_skills=loader) == PlainPrompt("普通消息")
    assert await classify_codex_prompt("/usr/bin/x", load_skills=loader) == PlainPrompt(
        "/usr/bin/x"
    )
    assert await classify_codex_prompt("/compact", load_skills=loader) == BuiltinCommand(
        name="compact", raw_args="", raw_prompt="/compact"
    )
    assert await classify_codex_prompt(r"\/compact  ", load_skills=loader) == EscapedPrompt(
        unescaped="/compact  ", raw=r"\/compact  "
    )
    assert calls == 0

    # Non-Category-1 / and \/ share the exact same discovery path (D2-2 cold/warm symmetry).
    r_skill = await classify_codex_prompt("/校对 这段话", load_skills=loader)
    assert isinstance(r_skill, SkillCommand) and r_skill.skill.name == "校对"
    assert r_skill.raw_args == "这段话"
    assert calls == 1

    r_escaped_skill = await classify_codex_prompt(r"\/校对 这段话", load_skills=loader)
    assert r_escaped_skill == EscapedPrompt(unescaped="/校对 这段话", raw=r"\/校对 这段话")
    assert calls == 2

    # Escaped unsupported command strips leading backslash; non-whitelist \/tmp stays verbatim.
    assert await classify_codex_prompt(r"\/status 解释", load_skills=loader) == EscapedPrompt(
        unescaped="/status 解释", raw=r"\/status 解释"
    )
    assert await classify_codex_prompt(r"\/tmp 请看", load_skills=loader) == PlainPrompt(
        r"\/tmp 请看"
    )
    assert calls == 4

    # Pre-resolved ResolvedSkills also accepted directly (for O(1) cache path in L3-1b).
    resolved = resolve_codex_skills(raw)

    async def resolved_loader() -> ResolvedSkills:
        return resolved

    r_pre = await classify_codex_prompt("/校对 ok", load_skills=resolved_loader)
    assert isinstance(r_pre, SkillCommand) and r_pre.skill.name == "校对"


async def test_classify_d4_1_discovery_failure_handling():
    last_known = frozenset({"Deploy", "deploy", "校对", "plan"})

    async def timeout_loader():
        raise HubError("RPC_TIMEOUT", "skills/list timed out")

    # 1. Hitting last_known_available_names (/ or \/, exact or ASCII case-insensitive) -> 503 retry prompt.
    for blocked in ("/deploy prod", "/DEPLOY prod", r"\/deploy prod", "/校对 原文", "/plan"):
        with pytest.raises(HubError) as exc:
            await classify_codex_prompt(
                blocked, load_skills=timeout_loader, last_known_available_names=last_known
            )
        assert exc.value.code == "SKILLS_UNAVAILABLE"

    # 2. Fixed 64 unsupported commands still enforced when not in last_known_available_names.
    assert await classify_codex_prompt(
        "/status", load_skills=timeout_loader, last_known_available_names=last_known
    ) == UnsupportedCommand(name="status", raw_prompt="/status")
    assert await classify_codex_prompt(
        r"\/status", load_skills=timeout_loader, last_known_available_names=last_known
    ) == EscapedPrompt(unescaped="/status", raw=r"\/status")

    # 3. Other non-whitelist text (/tmp 请看, /.env, \/tmp, /forK) sends verbatim with failure notice.
    for fallback_text in ("/tmp 请看", "/.env", r"\/tmp", "/for\u212a"):
        res = await classify_codex_prompt(
            fallback_text, load_skills=timeout_loader, last_known_available_names=last_known
        )
        assert isinstance(res, PlainPrompt)
        assert res.prompt == fallback_text
        assert res.notice and "发现失败" in res.notice

    # 4. Shutdown / permission / policy errors MUST NEVER degrade.
    for fatal_code in ("SERVICE_DRAINING", "PERMISSION_DENIED", "MYAI_REQUIRED", "CONFIG_CHANGED"):
        assert fatal_code not in DEGRADABLE_SKILL_DISCOVERY_ERRORS

        async def fatal_loader(code: str = fatal_code):
            raise HubError(code, "cannot degrade")

        with pytest.raises(HubError) as exc:
            await classify_codex_prompt(
                "/tmp 请看", load_skills=fatal_loader, last_known_available_names=last_known
            )
        assert exc.value.code == fatal_code


def test_argument_parsers_and_command_builders():
    # /compact
    parse_compact_args("")
    parse_compact_args("   ")
    with pytest.raises(HubError) as exc:
        parse_compact_args("extra")
    assert exc.value.code == "INVALID_PARAMS"

    # /review
    assert parse_review_args("") == {"type": "uncommittedChanges"}
    assert parse_review_args("--base main") == {"type": "baseBranch", "branch": "main"}
    assert parse_review_args("--commit 3f9c2ab") == {"type": "commit", "sha": "3f9c2ab"}
    assert parse_review_args("--commit 3f9c2ab Fix auth bug") == {
        "type": "commit",
        "sha": "3f9c2ab",
        "title": "Fix auth bug",
    }
    assert parse_review_args("重点看金额\n第二行") == {
        "type": "custom",
        "instructions": "重点看金额\n第二行",
    }
    assert parse_review_args("--base-check ok") == {
        "type": "custom",
        "instructions": "--base-check ok",
    }
    for bad_review in ("--base", "--base a b", "--commit"):
        with pytest.raises(HubError) as exc:
            parse_review_args(bad_review)
        assert exc.value.code == "INVALID_PARAMS"

    # /new, /fork, /rename titles
    assert parse_title_args("   ") is None
    assert parse_title_args("  a \n  b  ") == "a b"
    assert len(parse_title_args("x" * 100) or "") == 72
    with pytest.raises(HubError) as exc:
        parse_title_args("   ", required=True)
    assert exc.value.code == "INVALID_PARAMS"

    # /undo
    assert parse_undo_args("") == 1
    assert parse_undo_args("  3 ") == 3
    for bad_undo in ("0", "-1", "1 2", "abc", "\u0663"):
        with pytest.raises(HubError) as exc:
            parse_undo_args(bad_undo)
        assert exc.value.code == "INVALID_PARAMS"

    # /model & /mcp
    assert parse_model_args("") == (None, None)
    assert parse_model_args("gpt-5") == ("gpt-5", None)
    assert parse_model_args("gpt-5 ultra") == ("gpt-5", "ultra")
    with pytest.raises(HubError):
        parse_model_args("a b c")
    assert parse_mcp_args("") is None
    assert parse_mcp_args("myai_tools") == "myai_tools"
    with pytest.raises(HubError):
        parse_mcp_args("a b")

    # Skill input items preserve raw_args multiline & quotes verbatim.
    sk_with_default = SkillMetadata("s", "/p/SKILL.md", "d", "repo", True, default_prompt="默认")
    sk_no_default = SkillMetadata("s", "/p/SKILL.md", "d", "repo", True, default_prompt=None)
    assert build_skill_input_items(sk_with_default, 'line "1"\nline 2') == [
        {"type": "skill", "name": "s", "path": "/p/SKILL.md"},
        {"type": "text", "text": 'line "1"\nline 2'},
    ]
    assert build_skill_input_items(sk_with_default, "") == [
        {"type": "skill", "name": "s", "path": "/p/SKILL.md"},
        {"type": "text", "text": "默认"},
    ]
    assert build_skill_input_items(sk_no_default, "") == [
        {"type": "skill", "name": "s", "path": "/p/SKILL.md"},
    ]

    # Builtin & AGY command builders
    builtins_empty = {
        c["name"]: c for c in codex_builtin_commands(has_thread=False, undo_available=False)
    }
    assert list(builtins_empty) == list(BUILTIN_CODEX_ORDER)
    assert builtins_empty["compact"]["available"] is False
    assert builtins_empty["fork"]["available"] is False
    assert builtins_empty["undo"]["available"] is False
    assert builtins_empty["review"]["available"] is True

    agy_items = normalize_agy_commands(
        [
            {"name": "plan", "description": "Plan\nstep", "input": {"hint": "<task>"}},
            {"name": "learn", "description": "Save memory"},
            {"name": "", "description": "skip"},
        ]
    )
    assert agy_items == [
        {
            "name": "plan",
            "kind": "cli",
            "description": "Plan step",
            "argument_hint": "<task>",
            "available": True,
            "unavailable_reason": None,
            "scope": None,
            "source": "agy_acp",
        },
        {
            "name": "learn",
            "kind": "cli",
            "description": "Save memory",
            "argument_hint": None,
            "available": True,
            "unavailable_reason": None,
            "scope": None,
            "source": "agy_acp",
        },
    ]
