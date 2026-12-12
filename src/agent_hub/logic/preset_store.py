"""Project-scoped SQLite presets and shared operator settings."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .common import HubError, Paths
from .tool_policy import Profile, Settings


def ident(prefix):
    return f"{prefix}-{uuid4().hex}"


class Store:
    def __init__(self, paths: Paths):
        self.paths = paths
        self.db = sqlite3.connect(paths.directory / "hub.db", isolation_level=None, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS presets(
                id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, profile TEXT NOT NULL,
                source TEXT NOT NULL, deny_write INTEGER NOT NULL
            );
        """)
        self.db.execute("ATTACH DATABASE ? AS global_settings", (str(paths.data / "operator.db"),))
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS global_settings.settings(id INTEGER PRIMARY KEY, body TEXT NOT NULL)"
        )

        self.db.execute(
            "CREATE TABLE IF NOT EXISTS global_settings.projects(key TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL)"
        )
        self.register(paths)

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
            yield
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
        return {
            **json.loads(row["profile"]),
            "preset_id": row["id"],
            "source": row["source"],
            "deny_write": bool(row["deny_write"]),
            "note": "已禁止 MYAI 写入工具。AGY 原生无法逐项限制，由 Hub 的 MCP 转接层运行。"
            if row["deny_write"]
            else "",
        }

    def preset(self, pid):
        row = self.db.execute("SELECT * FROM presets WHERE id=?", (pid,)).fetchone()
        if not row:
            raise HubError("PRESET_NOT_FOUND", "找不到本项目预设")
        return self._preset(row)

    def presets(self):
        return [self._preset(row) for row in self.db.execute("SELECT * FROM presets ORDER BY name")]

    def save(self, profile: Profile, pid=None, *, imported=False, deny=False):
        old = self.preset(pid) if pid else None
        if not imported and old:
            deny = old["deny_write"]
        source = "claude" if imported else old["source"] if old else "user"
        pid = pid or ident("p")
        try:
            self.db.execute(
                """INSERT INTO presets VALUES(?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,profile=excluded.profile,
                deny_write=excluded.deny_write""",
                (pid, profile.name, profile.model_dump_json(), source, int(deny)),
            )
        except sqlite3.IntegrityError as exc:
            raise HubError("DUPLICATE", f"名称 {profile.name} 已被使用") from exc
        return self.preset(pid)

    def import_all(self, entries):
        synced, skipped = [], []
        with self.write():
            existing = {p["name"]: p for p in self.presets()}
            for profile, deny in entries:
                old = existing.get(profile.name)
                if old and old["source"] != "claude":
                    skipped.append(profile.name)
                    continue
                if old:
                    profile = Profile.model_validate(
                        {
                            **profile.model_dump(),
                            **{k: old[k] for k in ("models", "mode", "permissions")},
                        }
                    )
                synced.append(
                    self.save(profile, old["preset_id"] if old else None, imported=True, deny=deny)
                )
        return {"presets": synced, "skipped": skipped}

    def delete(self, pid):
        if not self.db.execute("DELETE FROM presets WHERE id=?", (pid,)).rowcount:
            raise HubError("PRESET_NOT_FOUND", "找不到本项目预设")
        return {"deleted": pid}
