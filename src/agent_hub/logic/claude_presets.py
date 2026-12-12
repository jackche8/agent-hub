"""Claude Code global subagent discovery, adapted from agy-hub's claude_agents."""

import os
from pathlib import Path

import yaml

from .common import HubError
from .tool_policy import Profile, validate_prompt


def parse(text: str, fallback_name: str) -> tuple[Profile, bool]:
    lines = text.lstrip("\ufeff").splitlines()
    metadata = {}
    if lines and lines[0].strip() == "---":
        try:
            end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
            metadata = yaml.safe_load("\n".join(lines[1:end])) or {}
        except (StopIteration, yaml.YAMLError) as exc:
            raise HubError(
                "CLAUDE_FORMAT", f"{fallback_name} 需要有效的 YAML 標頭和結尾 ---"
            ) from exc
        lines = lines[end + 1 :]
    body = "\n".join(lines).strip()
    if not body or not isinstance(metadata, dict):
        raise HubError("CLAUDE_FORMAT", f"{fallback_name} 需要有效的標頭和非空提示詞")
    validate_prompt("agy", body)
    blocked = metadata.get("disallowedTools") or []
    if isinstance(blocked, str):
        blocked = blocked.split(",")
    if not isinstance(blocked, list) or any(not isinstance(v, str) for v in blocked):
        raise HubError(
            "CLAUDE_FORMAT", f"{fallback_name} 的 disallowedTools 需要清單或逗號分隔的名稱"
        )
    deny = bool({"Edit", "Write", "NotebookEdit"} & {x.strip() for x in blocked})
    return Profile(
        name=metadata.get("name") or fallback_name,
        description=metadata.get("description") or "",
        system_prompt=body,
        effort=metadata.get("effort"),
    ), deny


def discover():
    root = Path(os.getenv("CLAUDE_CONFIG_DIR", Path.home() / ".claude")).expanduser() / "agents"
    if not root.is_dir():
        raise HubError(
            "CLAUDE_DIRECTORY", "找不到 Claude 全域 agents 目錄，請確認 CLAUDE_CONFIG_DIR"
        )
    entries = {}
    for path in sorted(root.glob("*.md")):
        profile, deny = parse(path.read_text(encoding="utf-8"), path.stem)
        if profile.name in entries:
            raise HubError("DUPLICATE", f"Claude 預設重名 {profile.name}")
        entries[profile.name] = (profile, deny)
    return list(entries.values())
