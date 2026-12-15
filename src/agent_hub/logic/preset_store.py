"""Project presets and operator-managed roles shared by one Hub data directory."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from uuid import uuid4

from .claude_presets import GLOBAL_ROLES, installed_roles, role_defaults
from .common import HubError, Paths
from .tool_policy import REVIEW_LIMIT, Permissions, Profile, Settings, narrow


def ident(prefix):
    return f"{prefix}-{uuid4().hex}"


def prompt_digest(profile: Profile) -> str:
    pair = (profile.description, profile.system_prompt)
    return hashlib.sha256(json.dumps(pair).encode()).hexdigest()


_LEGACY_AGY_TOOL = "read_url_content"


def has_legacy_agy_tool(col: str, path: str) -> str:
    return (
        f"json_type({col}, '{path}') = 'array' AND EXISTS("
        f"SELECT 1 FROM json_each({col}, '{path}') WHERE value = '{_LEGACY_AGY_TOOL}')"
    )


def strip_legacy_agy_tool_sql(table: str, col: str, path: str) -> str:
    return (
        f"UPDATE {table} SET {col}=json_set({col}, '{path}', json(("
        f"SELECT json_group_array(value) FROM json_each({col}, '{path}') "
        f"WHERE value IS NOT '{_LEGACY_AGY_TOOL}'))) "
        f"WHERE {has_legacy_agy_tool(col, path)}"
    )


def _baseline_json(raw) -> str:
    data = json.loads(raw) if isinstance(raw, str) else raw
    perms = Permissions.model_validate(data.get("permissions", {}))
    return json.dumps({"permissions": perms.model_dump()})


INIT_BUSY_TIMEOUT_SEC = 5.0
RUNTIME_BUSY_TIMEOUT_MS = 15


class Store:
    def __init__(self, paths: Paths, *, busy_timeout_sec: float = INIT_BUSY_TIMEOUT_SEC):
        self.paths = paths
        self.db = sqlite3.connect(
            paths.directory / "hub.db", isolation_level=None, timeout=busy_timeout_sec
        )
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            if self.db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute(
                "ATTACH DATABASE ? AS global_settings", (str(paths.data / "operator.db"),)
            )
            if (
                self.db.execute("PRAGMA global_settings.journal_mode").fetchone()[0].lower()
                != "wal"
            ):
                self.db.execute("PRAGMA global_settings.journal_mode=WAL")
            for db in ("main", "global_settings"):
                self.db.execute(f"""CREATE TABLE IF NOT EXISTS {db}.presets(
                        id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, profile TEXT NOT NULL,
                        source TEXT NOT NULL, deny_write INTEGER NOT NULL
                    )""")
                if self.db.execute(
                    f"SELECT EXISTS(SELECT 1 FROM {db}.presets WHERE json_type(profile, '$.mode') IS NOT NULL)"
                ).fetchone()[0]:
                    with self.write():
                        self.db.execute(
                            f"UPDATE {db}.presets SET profile=json_remove(profile, '$.mode') "
                            "WHERE json_type(profile, '$.mode') IS NOT NULL"
                        )
                self._strip_legacy_agy_tool(
                    f"{db}.presets", "profile", "$.permissions.builtins.agy"
                )
                self.db.execute(f"""CREATE TABLE IF NOT EXISTS {db}.preset_baselines(
                        name TEXT PRIMARY KEY, profile TEXT NOT NULL, deny_write INTEGER NOT NULL
                    )""")
                self._strip_legacy_agy_tool(
                    f"{db}.preset_baselines", "profile", "$.permissions.builtins.agy"
                )
                if any(
                    _baseline_json(row["profile"]) != row["profile"]
                    for row in self.db.execute(f"SELECT profile FROM {db}.preset_baselines")
                ):
                    with self.write():
                        stale = [
                            (trimmed, row["name"], row["profile"])
                            for row in self.db.execute(
                                f"SELECT name, profile FROM {db}.preset_baselines"
                            ).fetchall()
                            if (trimmed := _baseline_json(row["profile"])) != row["profile"]
                        ]
                        if stale:
                            self.db.executemany(
                                f"UPDATE {db}.preset_baselines SET profile=? WHERE name=? AND profile=?",
                                stale,
                            )
            self.db.execute("""CREATE TEMP VIEW visible_presets AS
                SELECT *, 'global' AS scope FROM global_settings.presets
                UNION ALL SELECT *, 'project' AS scope FROM main.presets""")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS global_settings.settings(id INTEGER PRIMARY KEY, body TEXT NOT NULL)"
            )
            self._strip_legacy_agy_tool(
                "global_settings.settings", "body", "$.permissions.builtins.agy"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS global_settings.projects(key TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL)"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS global_settings.prompt_sync("
                "name TEXT PRIMARY KEY, digest TEXT NOT NULL)"
            )
            if type(self) is Store:
                self.set_busy_timeout(RUNTIME_BUSY_TIMEOUT_MS)
        except BaseException:
            self.db.close()
            raise

    def _strip_legacy_agy_tool(self, table: str, col: str, path: str) -> None:
        if self.db.execute(
            f"SELECT EXISTS(SELECT 1 FROM {table} WHERE {has_legacy_agy_tool(col, path)})"
        ).fetchone()[0]:
            with self.write():
                self.db.execute(strip_legacy_agy_tool_sql(table, col, path))

    def set_busy_timeout(self, ms: int) -> None:
        self.db.execute(f"PRAGMA busy_timeout={int(ms)}")

    @contextmanager
    def lock_timeout(self, ms: int):
        """Temporarily bound SQLite busy_timeout for non-blocking event-loop writes."""
        prev = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.execute(f"PRAGMA busy_timeout={int(ms)}")
        try:
            yield
        finally:
            with suppress(sqlite3.Error):
                self.db.execute(f"PRAGMA busy_timeout={int(prev)}")

    def register(self, paths: Paths):
        self.db.execute(
            "INSERT OR IGNORE INTO global_settings.projects VALUES (?,?)",
            (paths.key, str(paths.project)),
        )

    def registered(self) -> dict[str, Path]:
        return {
            r["key"]: Path(r["path"])
            for r in self.db.execute("SELECT * FROM global_settings.projects ORDER BY rowid DESC")
        }

    def close(self):
        self.db.close()

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def settings(self) -> Settings:
        row = self.db.execute("SELECT body FROM global_settings.settings WHERE id=1").fetchone()
        return Settings.model_validate_json(row[0]) if row else Settings()

    def configure(self, settings: Settings):
        self.db.execute(
            "INSERT OR REPLACE INTO global_settings.settings VALUES(1,?)",
            (settings.model_dump_json(),),
        )

    @staticmethod
    def _preset(row):
        profile = json.loads(row["profile"])
        role = row["name"] if row["scope"] == "global" else None
        limit = REVIEW_LIMIT if row["name"] == "reviewer" else None
        if limit:
            profile["permissions"] = narrow(
                Permissions.model_validate(profile["permissions"]), limit
            ).model_dump()
        deny = bool(row["deny_write"] or limit)
        return {
            **profile,
            "preset_id": row["id"],
            "scope": row["scope"],
            "label": GLOBAL_ROLES.get(role, row["name"]),
            "permission_limit": limit.model_dump() if limit else None,
            "source": row["source"],
            "deny_write": deny,
            "note": "已禁用文件编辑工具。终端可用于测试，仍有写入能力。"
            if limit
            else "已禁止 MYAI 写入工具。AGY 原生无法逐项限制，由 Hub 的 MCP 转接层运行。"
            if deny
            else "",
        }

    def preset(self, pid):
        row = self.db.execute("SELECT * FROM visible_presets WHERE id=?", (pid,)).fetchone()
        if not row:
            raise HubError("PRESET_NOT_FOUND", "找不到本项目预设")
        return self._preset(row)

    def presets(self):
        rows = self.db.execute("SELECT * FROM visible_presets ORDER BY scope, name")
        return [self._preset(row) for row in rows]

    def baselines(self):
        rows = self.db.execute(
            "SELECT name, profile, deny_write, 'global' AS scope FROM global_settings.preset_baselines "
            "UNION ALL SELECT name, profile, deny_write, 'project' AS scope FROM main.preset_baselines"
        )
        result = {}
        for row in rows:
            perms = Permissions.model_validate(json.loads(row["profile"]).get("permissions", {}))
            limit = REVIEW_LIMIT if row["name"] == "reviewer" else None
            if limit:
                perms = narrow(perms, limit)
            result[(row["scope"], row["name"])] = {
                "name": row["name"],
                "scope": row["scope"],
                "permissions": perms.model_dump(),
                "deny_write": bool(row["deny_write"] or limit),
            }
        return result

    def save(self, profile: Profile, pid=None, *, imported=False, deny=False, shared=False):
        old = self.preset(pid) if pid else None
        if old and (old["scope"] == "global") != shared:
            raise HubError("PRESET_SCOPE", "全局预设只能在控制台的全局预设操作中管理")
        if shared and (profile.name not in GLOBAL_ROLES or (old and old["name"] != profile.name)):
            raise HubError("ROLE_NAME", "全局角色标识固定为 coder、frontend 或 reviewer")
        if not imported and old:
            deny = old["deny_write"]
        source = "claude" if imported else old["source"] if old else "user"
        pid = pid or ident("p")
        db = "global_settings" if shared else "main"
        with nullcontext() if self.db.in_transaction else self.write():
            if old and old["name"] != profile.name:
                self.db.execute(
                    f"INSERT OR REPLACE INTO {db}.preset_baselines VALUES(?,?,?)",
                    (old["name"], _baseline_json(old), int(old["deny_write"])),
                )
            try:
                self.db.execute(
                    f"""INSERT INTO {db}.presets VALUES(?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name,profile=excluded.profile,
                    deny_write=excluded.deny_write""",
                    (pid, profile.name, profile.model_dump_json(), source, int(deny)),
                )
            except sqlite3.IntegrityError as exc:
                raise HubError("DUPLICATE", f"名称 {profile.name} 已被使用") from exc
            self.db.execute(f"DELETE FROM {db}.preset_baselines WHERE name=?", (profile.name,))
        return self.preset(pid)

    def import_all(self, entries, *, operator=False):
        synced, skipped = [], []
        with nullcontext() if self.db.in_transaction else self.write():
            existing = {(p["scope"], p["name"]): p for p in self.presets()}
            for profile, deny in entries:
                shared = operator and profile.name in GLOBAL_ROLES
                common = existing.get(("global", profile.name))
                local = existing.get(("project", profile.name))
                if not shared and (common or (local and local["source"] != "claude")):
                    skipped.append(profile.name)
                    continue
                old = common if shared else local
                if shared and not common and local and local["source"] == "claude":
                    # Promote this project's original import once, retaining its ID and choices.
                    old = local
                    self.db.execute(
                        "INSERT INTO global_settings.presets SELECT * FROM main.presets WHERE id=?",
                        (old["preset_id"],),
                    )
                    self.db.execute("DELETE FROM main.presets WHERE id=?", (old["preset_id"],))
                if shared and not old:
                    profile = role_defaults(profile)
                if old:
                    keep = ("models", "permissions")
                    if shared:
                        keep += ("effort",)
                    profile = Profile.model_validate(
                        {**profile.model_dump(), **{k: old[k] for k in keep}}
                    )
                synced.append(
                    self.save(
                        profile,
                        old["preset_id"] if old else None,
                        imported=True,
                        deny=deny,
                        shared=shared,
                    )
                )
        return {"presets": synced, "skipped": skipped}

    def sync_roles(self, *, check=False, accept_existing=False, keep_custom=False, roles=None):
        """Local operator only. Synchronize text atomically, preserving raw policy and IDs."""
        roles = installed_roles() if roles is None else roles
        changes, conflicts = [], []
        with nullcontext() if self.db.in_transaction else self.write():
            previous = dict(self.db.execute("SELECT name, digest FROM global_settings.prompt_sync"))
            for name, (source, deny) in roles.items():
                row = self.db.execute(
                    "SELECT * FROM global_settings.presets WHERE name=?", (name,)
                ).fetchone()
                old = Profile.model_validate_json(row["profile"]) if row else None
                digest = prompt_digest(source)
                if old and prompt_digest(old) == digest and previous.get(name) == digest:
                    continue
                if (old and prompt_digest(old) not in {digest, previous.get(name)}) or (
                    not old and name in previous
                ):
                    conflicts.append(name)
                    if keep_custom:
                        continue
                profile = role_defaults(source)
                if old:
                    profile = old.model_copy(
                        update={
                            "description": source.description,
                            "system_prompt": source.system_prompt,
                        }
                    )
                    # Only migrate the unconfigured legacy reviewer on explicit adoption.
                    if (
                        name == "reviewer"
                        and accept_existing
                        and not old.models
                        and name not in previous
                    ):
                        profile = role_defaults(profile)
                changes.append((profile, row, deny, digest))
            if not check and (not conflicts or accept_existing or keep_custom):
                for profile, row, deny, digest in changes:
                    self.save(
                        profile,
                        row["id"] if row else None,
                        shared=True,
                        imported=True,
                        deny=deny or bool(row and row["deny_write"]),
                    )
                    self.db.execute(
                        "INSERT OR REPLACE INTO global_settings.prompt_sync VALUES(?,?)",
                        (profile.name, digest),
                    )
        return [profile.name for profile, *_ in changes], conflicts

    def delete(self, pid, *, shared=False):
        db = "global_settings" if shared else "main"
        with nullcontext() if self.db.in_transaction else self.write():
            row = self.db.execute(f"SELECT * FROM {db}.presets WHERE id=?", (pid,)).fetchone()
            if not row:
                raise HubError("PRESET_NOT_FOUND", "找不到本项目预设")
            self.db.execute(
                f"INSERT OR REPLACE INTO {db}.preset_baselines VALUES(?,?,?)",
                (row["name"], _baseline_json(row["profile"]), row["deny_write"]),
            )
            self.db.execute(f"DELETE FROM {db}.presets WHERE id=?", (pid,))
        return {"deleted": pid}
