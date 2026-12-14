"""Unit tests for L3 pure slash-command parser, frozen whitelist, escaping, and skill resolver (#32)."""

from __future__ import annotations

import pytest

from agent_hub.biz.slash import (
    BUILTIN_CODEX_ORDER,
    CODEX_UNSUPPORTED_ALIASES,
    CODEX_UNSUPPORTED_COMMANDS_VERSION,
    CODEX_UNSUPPORTED_PRIMARY_COMMANDS,
    SUPPORTED_CODEX_COMMANDS,
    UNSUPPORTED_CODEX_COMMANDS,
    UNSUPPORTED_CODEX_COMMANDS_LIST,
    BuiltinCommand,
    EscapedPrompt,
    PlainPrompt,
    SkillCandidate,
    UnsupportedCommand,
    ascii_lower,
    build_skill_input_items,
    codex_builtin_commands,
    extract_candidate_token,
    lookup_dispatchable_skill,
    normalize_agy_commands,
    parse_codex_prompt,
    parse_compact_args,
    parse_mcp_args,
    parse_model_args,
    parse_review_args,
    parse_title_args,
    parse_undo_args,
    resolve_codex_skills,
    resolve_skill_candidate,
)
from agent_hub.logic.common import HubError


def _raw_skill(
    name: str,
    *,
    path: str = "/skills/SKILL.md",
    scope: str = "repo",
    enabled: bool = True,
    description: str = "desc",
    interface: dict | None = None,
) -> dict:
    item: dict = {
        "name": name,
        "path": path,
        "scope": scope,
        "enabled": enabled,
        "description": description,
    }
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


def test_misclassification_corpus_verbatim_and_ascii_rules():
    # Multi-segment paths, URLs, Chinese text, code, indented lines, and trailing newlines stay verbatim.
    direct_plain = [
        "/usr/bin/x",
        "/usr/bin/env python3",
        "/var/log/syslog 请看",
        "./scripts/gate.py",
        "../README.md",
        r"\/usr/bin/x",
        "https://example.com/compact",
        "http://127.0.0.1:4320/api/health",
        "请看 /tmp 和 /compact",
        "你好世界\n\n",
        "// TODO: fix this\n",
        "/a/b/c",
        "    /compact\n",
        "\t  indented code()\n\n",
        "/",
        "\\/",
    ]
    for sample in direct_plain:
        res = parse_codex_prompt(sample)
        assert res == PlainPrompt(sample), f"Expected PlainPrompt for {sample!r}, got {res!r}"

    # Single-segment non-whitelist tokens become SkillCandidate, and resolve to None when not a skill.
    for sample in (
        "/* block comment */",
        "/tmp 请看",
        "/.env",
        r"\/tmp 请看",
        "/中文不存在 说明",
        "/for\u212a",
        "/STATU\u017f",
        "/forK",
    ):
        res = parse_codex_prompt(sample)
        if sample == "/forK":
            assert res == BuiltinCommand("fork", "", "/forK")
        else:
            assert isinstance(res, SkillCandidate)
            assert resolve_skill_candidate(res, []) is None
            assert res.raw_prompt == sample

    assert ascii_lower("forK") == "fork"
    assert ascii_lower("for\u212a") is None
    assert extract_candidate_token("/review --base main") == ("slash", "review", 8)
    assert extract_candidate_token(r"\/status ok") == ("escaped", "status", 9)

    # Builtins & unsupported 64 match ASCII case-insensitively and honor \/ escaping.
    assert parse_codex_prompt("/REVIEW --base main") == BuiltinCommand(
        "review", "--base main", "/REVIEW --base main"
    )
    assert parse_codex_prompt(r"\/COMPACT") == EscapedPrompt("/COMPACT", r"\/COMPACT")
    for cmd in UNSUPPORTED_CODEX_COMMANDS:
        assert parse_codex_prompt(f"/{cmd}") == UnsupportedCommand(cmd, f"/{cmd}")
        assert parse_codex_prompt(f"\\/{cmd} arg") == EscapedPrompt(f"/{cmd} arg", f"\\/{cmd} arg")

    # Skill argument raw text preserves leading indentation and trailing newlines (no .strip()).
    cand = parse_codex_prompt("/deploy\n    indented()\n\n")
    assert isinstance(cand, SkillCandidate) and cand.raw_args == "    indented()\n\n"
    items = resolve_skill_candidate(cand, [_raw_skill("deploy", path="/p/deploy/SKILL.md")])
    assert items == [
        {"type": "skill", "name": "deploy", "path": "/p/deploy/SKILL.md"},
        {"type": "text", "text": "    indented()\n\n"},
    ]


def test_resolve_codex_skills_and_escaping():
    raw = [
        _raw_skill("dup", path="/sys/dup/SKILL.md", scope="system", enabled=True),
        _raw_skill("dup", path="/repo/dup/SKILL.md", scope="repo", enabled=True),
        _raw_skill("disabled_only", path="/repo/dis/SKILL.md", enabled=False),
        _raw_skill("compact", path="/repo/compact/SKILL.md", enabled=True),
        _raw_skill("status", path="/repo/status/SKILL.md", enabled=True),
        _raw_skill("bad/name", path="/repo/bad/SKILL.md", enabled=True),
        _raw_skill("with space", path="/repo/sp/SKILL.md", enabled=True),
        _raw_skill(
            "deploy",
            path="/user/deploy/SKILL.md",
            scope="user",
            enabled=True,
            interface={"shortDescription": "Deploy app", "defaultPrompt": "Run default deploy"},
        ),
        _raw_skill("中文技能", path="/repo/cn/SKILL.md", scope="repo", enabled=True),
    ]
    resolved = resolve_codex_skills(raw)
    assert set(resolved.dispatchable) == {"dup", "deploy", "中文技能"}
    assert resolved.dispatchable["dup"].path == "/repo/dup/SKILL.md"
    assert lookup_dispatchable_skill(resolved, "DEPLOY") == resolved.dispatchable["deploy"]
    assert lookup_dispatchable_skill(resolved, "disabled_only") is None

    by_name = {item["name"]: item for item in resolved.display_items}
    assert by_name["disabled_only"]["available"] is False
    assert by_name["compact"]["available"] is False
    assert by_name["status"]["available"] is False
    assert by_name["bad/name"]["available"] is False
    assert by_name["with space"]["available"] is False
    assert by_name["deploy"]["available"] is True and by_name["deploy"]["scope"] == "user"

    # Escaped \/deploy unescapes when deploy is available; \/disabled_only stays verbatim (None).
    esc_ok = parse_codex_prompt(r"\/deploy now")
    assert isinstance(esc_ok, SkillCandidate)
    assert resolve_skill_candidate(esc_ok, raw) == [{"type": "text", "text": "/deploy now"}]

    esc_dis = parse_codex_prompt(r"\/disabled_only now")
    assert isinstance(esc_dis, SkillCandidate)
    assert resolve_skill_candidate(esc_dis, raw) is None

    # Empty args send ONLY the skill item (never inject defaultPrompt; CLI decides).
    assert build_skill_input_items(resolved.dispatchable["deploy"], "") == [
        {"type": "skill", "name": "deploy", "path": "/user/deploy/SKILL.md"},
    ]


def test_builtin_items_agy_normalization_and_arg_parsers():
    builtins = codex_builtin_commands(has_thread=False, undo_available=False, undo_reason="无回合")
    by_name = {c["name"]: c for c in builtins}
    assert [c["name"] for c in builtins] == list(BUILTIN_CODEX_ORDER)
    assert by_name["compact"]["available"] is False and by_name["fork"]["available"] is False
    assert (
        by_name["undo"]["available"] is False and by_name["undo"]["unavailable_reason"] == "无回合"
    )

    agy = normalize_agy_commands(
        [{"name": "plan", "description": "Make a plan", "input": {"hint": "<goal>"}}]
    )
    assert agy == [
        {
            "name": "plan",
            "kind": "cli",
            "description": "Make a plan",
            "argument_hint": "<goal>",
            "available": True,
            "unavailable_reason": None,
            "scope": None,
            "source": "agy_acp",
        }
    ]

    parse_compact_args("  ")
    with pytest.raises(HubError):
        parse_compact_args("extra")

    assert parse_review_args("") == {"type": "uncommittedChanges"}
    assert parse_review_args("--base main") == {"type": "baseBranch", "branch": "main"}
    assert parse_review_args("--commit abc123 fix title") == {
        "type": "commit",
        "sha": "abc123",
        "title": "fix title",
    }
    assert parse_review_args("focus on auth") == {"type": "custom", "instructions": "focus on auth"}
    with pytest.raises(HubError):
        parse_review_args("--base")

    assert parse_title_args("  a\n  b  ") == "  a\n  b  "
    with pytest.raises(HubError):
        parse_title_args("   ", required=True)

    assert parse_undo_args("") == 1
    assert parse_undo_args("3") == 3
    for bad in ("0", "-1", "abc", "1 2"):
        with pytest.raises(HubError):
            parse_undo_args(bad)

    assert parse_model_args("") == (None, None)
    assert parse_model_args("gpt-5.5 ultra") == ("gpt-5.5", "ultra")
    with pytest.raises(HubError):
        parse_model_args("a b c")

    assert parse_mcp_args("") is None
    assert parse_mcp_args("myai_tools") == "myai_tools"
    with pytest.raises(HubError):
        parse_mcp_args("a b")


def test_f1_verbatim_passthrough_review_metadata_and_titles():
    # 1. /review custom instructions and --commit title preserve leading/trailing whitespace & newlines byte-for-byte.
    raw_instructions = "  check  auth\n  and edge  cases  \n"
    parsed_rev = parse_codex_prompt(f"/review {raw_instructions}")
    assert isinstance(parsed_rev, BuiltinCommand) and parsed_rev.name == "review"
    assert parse_review_args(parsed_rev.raw_args) == {
        "type": "custom",
        "instructions": raw_instructions,
    }
    assert parse_review_args("  \n\t ") == {"type": "uncommittedChanges"}

    raw_commit_title = "  keep  commit  title \n"
    parsed_commit = parse_codex_prompt(f"/review --commit deadbeef {raw_commit_title}")
    assert isinstance(parsed_commit, BuiltinCommand)
    assert parse_review_args(parsed_commit.raw_args) == {
        "type": "commit",
        "sha": "deadbeef",
        "title": raw_commit_title,
    }
    assert parse_review_args("--commit deadbeef   \n") == {"type": "commit", "sha": "deadbeef"}

    # 2. AGY command description/hint and Codex skill description preserve whitespace verbatim.
    raw_agy_desc = '  Plan  step 1\n  --label "a  b"  '
    raw_agy_hint = '--label "a  b"  <goal>'
    agy = normalize_agy_commands(
        [{"name": "plan", "description": raw_agy_desc, "input": {"hint": raw_agy_hint}}]
    )
    assert agy[0]["description"] == raw_agy_desc
    assert agy[0]["argument_hint"] == raw_agy_hint

    raw_iface_desc = '  Deploy  --label "a  b"\n  line2  '
    raw_plain_desc = '  Run  --flag "x  y"  '
    resolved = resolve_codex_skills(
        [
            _raw_skill("deploy", interface={"shortDescription": raw_iface_desc}),
            _raw_skill("audit", description=raw_plain_desc),
        ]
    )
    by_name = {c["name"]: c for c in resolved.display_items}
    assert by_name["deploy"]["description"] == raw_iface_desc
    assert by_name["audit"]["description"] == raw_plain_desc

    # 3. Manual titles (/new, /rename, /fork) preserve full length (>72) and raw whitespace verbatim.
    long_title = "env-prefix-" + ("x" * 70) + "  tail-prod-01\n"
    assert len(long_title) > 90
    assert parse_title_args(long_title, required=True) == long_title
    assert parse_title_args("   \t\n ", required=False) is None
