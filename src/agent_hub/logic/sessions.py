"""SQLite session ownership, checkpoints and durable jobs, adapted from codex-mcp."""

import json
import os
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

from .common import HubError, Paths
from .common import Object as Record
from .preset_store import (
    INIT_BUSY_TIMEOUT_SEC,
    RUNTIME_BUSY_TIMEOUT_MS,
    Store,
    has_legacy_agy_tool,
    ident,
    strip_legacy_agy_tool_sql,
)

_SCHEMA_STMTS = (
    """CREATE TABLE IF NOT EXISTS agents(
        agent_id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL,
        active_session_id TEXT NOT NULL, rewind_pid INTEGER, closed INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS agent_sources(
        agent_id TEXT PRIMARY KEY REFERENCES agents ON DELETE CASCADE,
        source TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS sessions(
        session_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
        title TEXT NOT NULL, thread_id TEXT UNIQUE, created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS session_owner ON sessions(agent_id,created_at)",
    """CREATE TABLE IF NOT EXISTS turns(
        turn_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
        session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE, action TEXT NOT NULL,
        prompt TEXT NOT NULL, status TEXT NOT NULL, pid INTEGER, cancel_requested INTEGER DEFAULT 0,
        previous TEXT, native_turn TEXT, answer TEXT NOT NULL DEFAULT '', usage TEXT, trace TEXT, error TEXT,
        workspace_changed TEXT, workspace_note TEXT, source TEXT,
        inherited INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, finished_at TEXT
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS one_turn ON turns(agent_id) WHERE status='running'",
    "CREATE INDEX IF NOT EXISTS history ON turns(session_id,created_at)",
    """CREATE TABLE IF NOT EXISTS tool_probes(
        server TEXT NOT NULL,
        spec_digest TEXT NOT NULL,
        has_file_tools INTEGER NOT NULL,
        checked_at TEXT NOT NULL,
        PRIMARY KEY (server, spec_digest)
    )""",
)
_SCHEMA_OBJECTS = {
    "agents",
    "agent_sources",
    "sessions",
    "turns",
    "session_owner",
    "one_turn",
    "history",
    "tool_probes",
}


def now() -> str:
    return datetime.now(UTC).isoformat()


def _exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _agent(row: sqlite3.Row, *, idle: bool = False) -> Record:
    result = dict(row)
    result.update(json.loads(result.pop("config")))
    busy = result.pop("rewind_pid")
    if idle and (row["active_turn_id"] or busy):
        raise HubError("AGENT_BUSY", "Wait for the active turn or cancel it first.")
    result["status"] = (
        "closed"
        if result.pop("closed")
        else "rewinding"
        if busy
        else "running"
        if row["active_turn_id"]
        else "idle"
    )
    return result


_TURN_MIGRATION_COLS: tuple[tuple[str, str], ...] = (
    ("workspace_changed", "TEXT"),
    ("workspace_note", "TEXT"),
    ("source", "TEXT"),
    ("inherited", "INTEGER NOT NULL DEFAULT 0"),
)
# Codex turns once stored the raw token breakdown. Every turn usage is now {"used", "size"}.
_LEGACY_USAGE = "json_extract(usage, '$.totalTokens') IS NOT NULL"
# Prompt mode is global-only; strip legacy per-agent profile.mode once on open.
_LEGACY_AGENT_MODE = "json_type(config, '$.profile.mode') IS NOT NULL"
# AGY 1.5.31 removed read_url_content; strip legacy entries from saved agent configs once on open.
_LEGACY_AGENT_AGY_TOOL = has_legacy_agy_tool("config", "$.profile.permissions.builtins.agy")
_TURN_COLS_NO_TRACE = (
    "turn_id, agent_id, session_id, action, prompt, status, answer, usage, "
    "error, workspace_changed, workspace_note, source, previous, native_turn, inherited, "
    "created_at, finished_at"
)
_TURN_COLS_WITH_TRACE = f"{_TURN_COLS_NO_TRACE}, trace"
TraceMode = Literal["outline"] | bool
_OUTLINE_TOOL_KEYS = ("kind", "id", "tool", "server", "status", "at")
_OUTLINE_MESSAGE_KEYS = ("kind", "id", "tool", "server", "status", "at", "output")


def is_turn_rollbackable(
    backend: str | None,
    *,
    action: str,
    inherited: object,
    previous: object,
    native_turn: object,
) -> bool:
    """Single authoritative static rollbackability formula (L3 §1.3)."""
    return (
        backend == "codex"
        and action in ("send", "review")
        and not bool(inherited)
        and (previous is None or native_turn is not None)
    )


def outline_trace(trace: list[Record]) -> list[Record]:
    """Project trace entries to lightweight outline form (omitting tool arguments/output)."""
    out: list[Record] = []
    for entry in trace:
        if not isinstance(entry, dict):
            continue
        keys = _OUTLINE_MESSAGE_KEYS if entry.get("kind") == "message" else _OUTLINE_TOOL_KEYS
        out.append({k: entry[k] for k in keys if k in entry})
    return out


def _turn(
    row: sqlite3.Row, include_trace: TraceMode = True, *, backend: str | None = None
) -> Record:
    result = dict(row)
    inherited = bool(result.get("inherited", 0))
    rollbackable = is_turn_rollbackable(
        backend,
        action=result["action"],
        inherited=inherited,
        previous=result.get("previous"),
        native_turn=result.get("native_turn"),
    )
    for col in ("pid", "previous", "native_turn", "cancel_requested"):
        result.pop(col, None)
    result["inherited"] = inherited
    result["rollbackable"] = rollbackable
    if include_trace is False:
        result.pop("trace", None)
    for name in ("trace", "error", "usage", "workspace_changed"):
        if result.get(name) is not None:
            result[name] = json.loads(result[name])
    if include_trace == "outline" and isinstance(result.get("trace"), list):
        result["trace"] = outline_trace(result["trace"])
    return result


class Sessions(Store):
    def __init__(self, paths: Paths, *, busy_timeout_sec: float = INIT_BUSY_TIMEOUT_SEC):
        super().__init__(paths, busy_timeout_sec=busy_timeout_sec)
        try:
            self._init_schema()
            self.set_busy_timeout(RUNTIME_BUSY_TIMEOUT_MS)
        except BaseException:
            self.db.close()
            raise

    def _init_schema(self):
        def pending():
            existing = {
                row["name"]
                for row in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
                )
            }
            if not _SCHEMA_OBJECTS <= existing:
                return True, False, [], False, False, False
            agent_cols = {row["name"] for row in self.db.execute("PRAGMA table_info(agents)")}
            turn_cols = {row["name"] for row in self.db.execute("PRAGMA table_info(turns)")}
            legacy_usage = self.db.execute(
                f"SELECT EXISTS(SELECT 1 FROM turns WHERE {_LEGACY_USAGE})"
            ).fetchone()[0]
            legacy_agent_mode = self.db.execute(
                f"SELECT EXISTS(SELECT 1 FROM agents WHERE {_LEGACY_AGENT_MODE})"
            ).fetchone()[0]
            legacy_agent_agy_tool = self.db.execute(
                f"SELECT EXISTS(SELECT 1 FROM agents WHERE {_LEGACY_AGENT_AGY_TOOL})"
            ).fetchone()[0]
            return (
                False,
                "source" in agent_cols,
                [(col, col_def) for col, col_def in _TURN_MIGRATION_COLS if col not in turn_cols],
                bool(legacy_usage),
                bool(legacy_agent_mode),
                bool(legacy_agent_agy_tool),
            )

        (
            need_objects,
            has_agent_source,
            missing_turns,
            legacy_usage,
            legacy_agent_mode,
            legacy_agent_agy_tool,
        ) = pending()
        if not (
            need_objects
            or has_agent_source
            or missing_turns
            or legacy_usage
            or legacy_agent_mode
            or legacy_agent_agy_tool
        ):
            return
        with self.write():
            (
                need_objects,
                has_agent_source,
                missing_turns,
                legacy_usage,
                legacy_agent_mode,
                legacy_agent_agy_tool,
            ) = pending()
            if need_objects:
                for stmt in _SCHEMA_STMTS:
                    self.db.execute(stmt)
                (
                    _,
                    has_agent_source,
                    missing_turns,
                    legacy_usage,
                    legacy_agent_mode,
                    legacy_agent_agy_tool,
                ) = pending()
            if has_agent_source:
                self.db.execute(
                    "INSERT OR IGNORE INTO agent_sources(agent_id, source) "
                    "SELECT agent_id, source FROM agents WHERE source IS NOT NULL"
                )
                self.db.execute("ALTER TABLE agents DROP COLUMN source")
            for col, col_def in missing_turns:
                self.db.execute(f"ALTER TABLE turns ADD COLUMN {col} {col_def}")
            if legacy_usage:
                self.db.execute(
                    "UPDATE turns SET usage=json_object('used', json_extract(usage, '$.totalTokens'))"
                    f" WHERE {_LEGACY_USAGE}"
                )
            if legacy_agent_mode:
                self.db.execute(
                    "UPDATE agents SET config=json_remove(config, '$.profile.mode') "
                    f"WHERE {_LEGACY_AGENT_MODE}"
                )
            if legacy_agent_agy_tool:
                self.db.execute(
                    strip_legacy_agy_tool_sql(
                        "agents", "config", "$.profile.permissions.builtins.agy"
                    )
                )

    def recover(self):
        for row in self.db.execute(
            "SELECT agent_id,rewind_pid FROM agents WHERE rewind_pid IS NOT NULL"
        ).fetchall():
            if not _exists(row["rewind_pid"]):
                self.release(row["agent_id"])
        # A killed worker must never strand an agent. Leave other clients' live jobs alone.
        for row in self.db.execute(
            "SELECT turn_id,pid FROM turns WHERE status='running'"
        ).fetchall():
            if row["pid"] and not _exists(row["pid"]):
                self.finish(
                    row["turn_id"],
                    "error",
                    error={
                        "code": "WORKER_EXITED",
                        "message": "The agent worker exited unexpectedly.",
                    },
                )

    def recover_daemon_restart(self) -> int:
        """Finalize all stranded running turns and stale rewind locks on daemon startup."""
        ts = now()
        with self.write():
            self.db.execute("UPDATE agents SET rewind_pid=NULL WHERE rewind_pid IS NOT NULL")
            rows = self.db.execute("SELECT turn_id FROM turns WHERE status='running'").fetchall()
            recovered = 0
            for row in rows:
                recovered += self.finish(
                    row["turn_id"],
                    "error",
                    error={
                        "code": "DAEMON_RESTARTED",
                        "message": "Agent Hub 服务已重启，该回合已中断，可继续发送消息。",
                    },
                    finished_at=ts,
                )
            return recovered

    def agent(self, agent_id: str, *, idle: bool = False) -> Record:
        row = self.db.execute(
            """SELECT a.*, s.source AS source, t.turn_id AS active_turn_id,
                      t.created_at AS active_started_at,
                      (SELECT MAX(finished_at) FROM turns
                       WHERE agent_id=a.agent_id AND status!='running') AS last_finished_at
               FROM agents a
               LEFT JOIN agent_sources s ON a.agent_id=s.agent_id
               LEFT JOIN turns t ON a.agent_id=t.agent_id AND t.status='running'
               WHERE a.agent_id=?""",
            (agent_id,),
        ).fetchone()
        if row is None:
            raise HubError("AGENT_NOT_FOUND", "No such agent in this project.")
        return _agent(row, idle=idle)

    def agents(self, include_closed: bool) -> list[Record]:
        rows = self.db.execute(
            """SELECT a.*, s.source AS source, t.turn_id AS active_turn_id,
                      t.created_at AS active_started_at, f.last_finished_at AS last_finished_at
               FROM agents a
               LEFT JOIN agent_sources s ON a.agent_id=s.agent_id
               LEFT JOIN turns t ON a.agent_id=t.agent_id AND t.status='running'
               LEFT JOIN (
                   SELECT agent_id, MAX(finished_at) AS last_finished_at
                   FROM turns WHERE status!='running' GROUP BY agent_id
               ) f ON a.agent_id=f.agent_id
               WHERE a.closed=0 OR ?
               ORDER BY a.created_at DESC""",
            (include_closed,),
        ).fetchall()
        result = []
        for row in rows:
            agent = _agent(row)
            agent.pop("system_prompt", None)
            result.append(agent)
        return result

    def create(self, name: str, config: Record, *, source: str | None = None) -> Record:
        agent_id, sid = ident("agt"), ident("ses")
        with self.write():
            self.db.execute(
                "INSERT INTO agents(agent_id,name,config,active_session_id,rewind_pid,closed,created_at) "
                "VALUES(?,?,?,?,NULL,0,?)",
                (agent_id, name, json.dumps(config), sid, now()),
            )
            if source is not None:
                self.db.execute(
                    "INSERT INTO agent_sources(agent_id,source) VALUES(?,?)",
                    (agent_id, source),
                )
            self.db.execute(
                "INSERT INTO sessions VALUES(?,?,?,NULL,?)", (sid, agent_id, "New session", now())
            )
        return self.agent(agent_id)

    def lifecycle(self, agent_id: str, op: str) -> Record:
        with self.write():
            self.agent(agent_id, idle=True)
            if op == "delete":
                self.db.execute("DELETE FROM agents WHERE agent_id=?", (agent_id,))
                return {"agent_id": agent_id, "deleted": True}
            self.db.execute(
                "UPDATE agents SET closed=? WHERE agent_id=?", (op == "close", agent_id)
            )
        return self.agent(agent_id)

    def session(self, agent_id: str, sid: str) -> Record:
        row = self.db.execute(
            "SELECT * FROM sessions WHERE agent_id=? AND session_id=?", (agent_id, sid)
        ).fetchone()
        if row is None:
            raise HubError("SESSION_NOT_FOUND", "No such session for this agent.")
        return dict(row)

    def sessions(self, agent_id: str, q: str = "") -> Record:
        agent = self.agent(agent_id)
        rows = self.db.execute(
            """SELECT * FROM sessions WHERE agent_id=? AND instr(lower(title), lower(?))>0
               ORDER BY created_at DESC""",
            (agent_id, q),
        )
        return {"active_session_id": agent["active_session_id"], "items": [dict(r) for r in rows]}

    def activate(self, agent_id: str, sid: str | None = None, title: str = "") -> Record:
        with self.write():
            self.agent(agent_id, idle=True)
            if sid is None:
                sid = ident("ses")
                self.db.execute(
                    "INSERT INTO sessions VALUES(?,?,?,NULL,?)",
                    (sid, agent_id, title or "New session", now()),
                )
            result = self.session(agent_id, sid)
            self.db.execute(
                "UPDATE agents SET active_session_id=? WHERE agent_id=?", (sid, agent_id)
            )
        return result

    def bind_session(self, key: str, tid: str) -> tuple[bool, bool]:
        """Bind native session ID only while the turn is still running; returns (bound, titled)."""
        with self.write():
            row = self.db.execute(
                "SELECT session_id, prompt FROM turns WHERE turn_id=? AND status='running'",
                (key,),
            ).fetchone()
            if row is None:
                return False, False
            sess = self.db.execute(
                "SELECT title FROM sessions WHERE session_id=?", (row["session_id"],)
            ).fetchone()
            if sess is None:
                return False, False
            new_title = " ".join(row["prompt"].split())[:72] or "New session"
            titled = sess["title"] == "New session" and new_title != "New session"
            self.db.execute(
                """UPDATE sessions SET thread_id=?, title=CASE WHEN title='New session' THEN ?
                             ELSE title END WHERE session_id=?""",
                (tid, new_title, row["session_id"]),
            )
            return True, titled

    def bind_turn(self, key: str, native: str | None) -> bool:
        """Bind per-turn Codex native turn ID only while the turn is still running."""
        with self.write():
            cur = self.db.execute(
                "UPDATE turns SET native_turn=? WHERE turn_id=? AND status='running'",
                (native, key),
            )
            return cur.rowcount > 0

    def _agent_backend(self, agent_id: str) -> str | None:
        row = self.db.execute(
            "SELECT json_extract(config, '$.backend') FROM agents WHERE agent_id=?",
            (agent_id,),
        ).fetchone()
        return row[0] if row is not None else None

    def fork_session(
        self,
        agent_id: str,
        source_sid: str,
        new_thread_id: str,
        *,
        title: str | None = None,
    ) -> Record:
        """Create a forked session in one transaction, copying completed turns as read-only inherited=1."""
        with self.write():
            agent = self.agent(agent_id, idle=True)
            if agent["status"] == "closed":
                raise HubError("AGENT_CLOSED", "Reopen this agent before forking a session.")
            src = self.session(agent_id, source_sid)
            new_sid = ident("ses")
            final_title = title if title else f"Fork: {src['title']}"
            self.db.execute(
                "INSERT INTO sessions(session_id, agent_id, title, thread_id, created_at) "
                "VALUES(?,?,?,?,?)",
                (new_sid, agent_id, final_title, new_thread_id, now()),
            )
            src_turns = self.db.execute(
                """SELECT action, prompt, status, answer, usage, trace, error,
                          workspace_changed, workspace_note, source, created_at, finished_at
                   FROM turns
                   WHERE agent_id=? AND session_id=? AND status!='running'
                   ORDER BY created_at ASC, rowid ASC""",
                (agent_id, source_sid),
            ).fetchall()
            copied = 0
            for row in src_turns:
                self.db.execute(
                    """INSERT INTO turns(
                           turn_id, agent_id, session_id, action, prompt, status,
                           pid, cancel_requested, previous, native_turn,
                           answer, usage, trace, error, workspace_changed, workspace_note,
                           source, inherited, created_at, finished_at
                       ) VALUES(?,?,?,?,?,?,NULL,0,NULL,NULL,?,?,?,?,?,?,?,1,?,?)""",
                    (
                        ident("turn"),
                        agent_id,
                        new_sid,
                        row["action"],
                        row["prompt"],
                        row["status"],
                        row["answer"],
                        row["usage"],
                        row["trace"],
                        row["error"],
                        row["workspace_changed"],
                        row["workspace_note"],
                        row["source"],
                        row["created_at"],
                        row["finished_at"],
                    ),
                )
                copied += 1
            self.db.execute(
                "UPDATE agents SET active_session_id=? WHERE agent_id=?", (new_sid, agent_id)
            )
        return {
            "session_id": new_sid,
            "title": final_title,
            "thread_id": new_thread_id,
            "parent_session_id": source_sid,
            "copied_turns": copied,
        }

    def rename_session(self, agent_id: str, sid: str, title: str) -> Record:
        """Update session title in SQLite; verifies agent is idle/open and session exists."""
        if not title.strip():
            raise HubError("INVALID_PARAMS", "请提供非空标题")
        with self.write():
            agent = self.agent(agent_id, idle=True)
            if agent["status"] == "closed":
                raise HubError("AGENT_CLOSED", "Reopen this agent before renaming a session.")
            self.session(agent_id, sid)
            self.db.execute(
                "UPDATE sessions SET title=? WHERE agent_id=? AND session_id=?",
                (title, agent_id, sid),
            )
            return self.session(agent_id, sid)

    def default_undo_state(self, agent_id: str, sid: str) -> tuple[bool, str | None]:
        """Determine /undo (default N=1) availability and reason for a Codex session (D2-3)."""
        latest = self.db.execute(
            "SELECT previous, native_turn FROM turns "
            "WHERE agent_id=? AND session_id=? AND inherited=0 AND action IN ('send','review') "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (agent_id, sid),
        ).fetchone()
        if latest is None:
            has_inherited = (
                self.db.execute(
                    "SELECT 1 FROM turns WHERE agent_id=? AND session_id=? AND inherited=1 LIMIT 1",
                    (agent_id, sid),
                ).fetchone()
                is not None
            )
            if has_inherited:
                return False, "当前分支尚无可撤销的新增回合（分叉继承的历史为只读）"
            return False, "当前会话尚无可撤销的回合"
        if latest["previous"] is not None and latest["native_turn"] is None:
            return (
                False,
                "最新回合缺少 Codex 原生回合 ID，默认 /undo 不可用（可指定 /undo N 回退到更早的可回退回合）",
            )
        return True, None

    def nth_last_rollback_turn(self, agent_id: str, sid: str, n: int) -> str:
        """Select the N-th most recent non-inherited send/review turn_id (1-based) for /undo [N]."""
        if n < 1:
            raise HubError("INVALID_PARAMS", "用法：/undo [正整数 N]")
        total = int(
            self.db.execute(
                "SELECT COUNT(*) FROM turns WHERE agent_id=? AND session_id=?",
                (agent_id, sid),
            ).fetchone()[0]
        )
        if total == 0:
            raise HubError("EMPTY_SESSION", "当前会话为空，没有可撤销的回合")
        rows = self.db.execute(
            "SELECT turn_id FROM turns "
            "WHERE agent_id=? AND session_id=? AND inherited=0 AND action IN ('send','review') "
            "ORDER BY created_at DESC, rowid DESC",
            (agent_id, sid),
        ).fetchall()
        has_inherited = (
            self.db.execute(
                "SELECT 1 FROM turns WHERE agent_id=? AND session_id=? AND inherited=1 LIMIT 1",
                (agent_id, sid),
            ).fetchone()
            is not None
        )
        if not rows:
            if has_inherited:
                raise HubError(
                    "ROLLBACK_UNAVAILABLE", "当前分支尚无可撤销的新增回合（分叉继承的历史为只读）"
                )
            raise HubError("ROLLBACK_UNAVAILABLE", "当前会话没有可撤销的回合")
        if n > len(rows):
            if has_inherited:
                raise HubError(
                    "ROLLBACK_UNAVAILABLE",
                    f"当前分支仅新增 {len(rows)} 轮可回退对话，无法跨入分叉继承的只读历史",
                )
            raise HubError(
                "INVALID_PARAMS", f"当前会话仅 {len(rows)} 轮可撤销对话，无法撤销 {n} 轮"
            )
        return str(rows[n - 1]["turn_id"])

    def rollback_target(self, aid, key):
        """Read-only lookup and validation of a rollback checkpoint; concurrency owned by Runner EXCLUSIVE."""
        agent = self.agent(aid, idle=True)
        sid = agent["active_session_id"]
        row = self.db.execute(
            "SELECT rowid,* FROM turns "
            "WHERE turn_id=? AND agent_id=? AND session_id=? AND action IN ('send','review')",
            (key, aid, sid),
        ).fetchone()
        if not row:
            raise HubError("TURN_NOT_FOUND", "找不到当前会话的用户消息")
        if bool(row["inherited"]):
            raise HubError("ROLLBACK_UNAVAILABLE", "分叉继承的历史记录为只读，不可回退")
        if (
            agent.get("backend") == "codex"
            and row["previous"] is not None
            and row["native_turn"] is None
        ):
            raise HubError("ROLLBACK_UNAVAILABLE", "找不到这一轮的 Codex 原生回合 ID，无法安全回退")
        return row

    def checkpoint(self, aid, key):
        with self.write():
            row = self.rollback_target(aid, key)
            self.db.execute("UPDATE agents SET rewind_pid=? WHERE agent_id=?", (os.getpid(), aid))
            return row

    def restore(self, row, branch) -> int:
        with self.write():
            cur = self.db.execute(
                "DELETE FROM turns WHERE session_id=? AND rowid>=?",
                (row["session_id"], row["rowid"]),
            )
            self.db.execute(
                "UPDATE sessions SET thread_id=? WHERE session_id=?",
                (branch, row["session_id"]),
            )
            return int(cur.rowcount)

    def release(self, aid):
        self.db.execute("UPDATE agents SET rewind_pid=NULL WHERE agent_id=?", (aid,))

    def reserve(self, agent_id: str, prompt: str, action: str, *, source: str | None = None) -> str:
        """Called in the same transaction as worker launch and pid assignment."""
        agent = self.agent(agent_id, idle=True)
        if agent["status"] == "closed":
            raise HubError("AGENT_CLOSED", "Reopen this agent before sending a prompt.")
        sid = agent["active_session_id"]
        if action == "compact" and not self.session(agent_id, sid)["thread_id"]:
            raise HubError("EMPTY_SESSION", "Send a prompt before compacting this session.")
        turn_id = ident("turn")
        self.db.execute(
            """INSERT INTO turns(turn_id,agent_id,session_id,action,prompt,status,source,created_at,previous)
               VALUES (?,?,?,?,?,'running',?,?,?)""",
            (
                turn_id,
                agent_id,
                sid,
                action,
                prompt,
                source,
                now(),
                self.session(agent_id, sid)["thread_id"],
            ),
        )
        return turn_id

    def turn(self, agent_id: str, turn_id: str, *, include_trace: TraceMode = True) -> Record:
        cols = _TURN_COLS_NO_TRACE if include_trace is False else _TURN_COLS_WITH_TRACE
        row = self.db.execute(
            f"SELECT {cols} FROM turns WHERE agent_id=? AND turn_id=?",
            (agent_id, turn_id),
        ).fetchone()
        if row is None:
            raise HubError("TURN_NOT_FOUND", "No such turn for this agent.")
        return _turn(row, include_trace, backend=self._agent_backend(agent_id))

    def last_turn(self, agent_id: str, session_id: str | None = None) -> Record | None:
        """Return the latest turn in the agent's active (or given) session, without prompt/trace."""
        if session_id is None:
            agent = self.agent(agent_id)
            sid = agent["active_session_id"]
            backend = agent.get("backend")
        else:
            sid = session_id
            backend = self._agent_backend(agent_id)
        row = self.db.execute(
            f"SELECT {_TURN_COLS_NO_TRACE} FROM turns WHERE agent_id=? AND session_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (agent_id, sid),
        ).fetchone()
        if row is None:
            return None
        turn = _turn(row, include_trace=False, backend=backend)
        turn.pop("prompt", None)
        return turn

    def messages(
        self,
        agent_id: str,
        session_id: str | None,
        turn_id: str | None,
        limit: int,
        include_trace: TraceMode,
        before: str | None = None,
    ) -> Record:
        if turn_id and before:
            raise HubError("INVALID_PARAMS", "turn_id 与 before 不能同时指定")
        agent = self.agent(agent_id)
        backend = agent.get("backend")
        cols = _TURN_COLS_NO_TRACE if include_trace is False else _TURN_COLS_WITH_TRACE
        if turn_id:
            row = self.db.execute(
                f"SELECT {cols} FROM turns WHERE agent_id=? AND turn_id=?",
                (agent_id, turn_id),
            ).fetchone()
            if row is None:
                raise HubError("TURN_NOT_FOUND", "No such turn for this agent.")
            if session_id and row["session_id"] != session_id:
                raise HubError("TURN_NOT_FOUND", "No such turn in this session.")
            return {"items": [_turn(row, include_trace, backend=backend)]}
        sid = session_id or agent["active_session_id"]
        self.session(agent_id, sid)
        total = int(
            self.db.execute(
                "SELECT COUNT(*) FROM turns WHERE agent_id=? AND session_id=?",
                (agent_id, sid),
            ).fetchone()[0]
        )
        if before:
            cursor = self.db.execute(
                "SELECT rowid, created_at, session_id FROM turns WHERE agent_id=? AND turn_id=?",
                (agent_id, before),
            ).fetchone()
            if cursor is None or cursor["session_id"] != sid:
                raise HubError("TURN_NOT_FOUND", "No such turn in this session.")
            rows = self.db.execute(
                f"""SELECT {cols} FROM turns
                    WHERE agent_id=? AND session_id=? AND (created_at, rowid) < (?, ?)
                    ORDER BY created_at DESC, rowid DESC LIMIT ?""",
                (agent_id, sid, cursor["created_at"], cursor["rowid"], limit + 1),
            ).fetchall()
        else:
            rows = self.db.execute(
                f"""SELECT {cols} FROM turns
                    WHERE agent_id=? AND session_id=?
                    ORDER BY created_at DESC, rowid DESC LIMIT ?""",
                (agent_id, sid, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        return {
            "session_id": sid,
            "items": [_turn(row, include_trace, backend=backend) for row in reversed(page)],
            "has_more": has_more,
            "total": total,
        }

    def cancel(self, agent_id: str, turn_id: str | None) -> str | None:
        with self.write():
            active: str | None = self.agent(agent_id)["active_turn_id"]
            if turn_id and active != turn_id:
                raise HubError("TURN_NOT_RUNNING", "That turn is no longer active.")
            if active:
                self.db.execute("UPDATE turns SET cancel_requested=1 WHERE turn_id=?", (active,))
        return active

    def cancelled(self, turn_id: str) -> bool:
        row = self.db.execute(
            "SELECT cancel_requested FROM turns WHERE turn_id=? AND status='running'", (turn_id,)
        ).fetchone()
        # A completed turn may still be shutting down the CLI. Do not cancel cleanup.
        return row is not None and bool(row[0])

    def progress(
        self,
        turn_id: str,
        *,
        answer: str,
        trace: list[Record] | str | None = None,
    ) -> None:
        if trace is None:
            self.db.execute(
                """UPDATE turns SET answer=?
                   WHERE turn_id=? AND status='running'""",
                (answer, turn_id),
            )
            return
        payload = trace if isinstance(trace, str) else json.dumps(trace)
        self.db.execute(
            """UPDATE turns SET answer=?, trace=?
               WHERE turn_id=? AND status='running'""",
            (answer, payload, turn_id),
        )

    def finish(
        self,
        turn_id: str,
        status: str,
        *,
        answer: str | None = None,
        usage: Record | None = None,
        trace: list[Record] | None = None,
        error: Record | None = None,
        workspace_changed: list[str] | None = None,
        workspace_note: str | None = None,
        native_turn: str | None = None,
        finished_at: str | None = None,
    ) -> int:
        cur = self.db.execute(
            """UPDATE turns SET status=?, answer=COALESCE(?, answer), usage=?,
               trace=COALESCE(?, trace, '[]'), error=?,
               workspace_changed=?, workspace_note=?,
               native_turn=COALESCE(?, native_turn), finished_at=?
               WHERE turn_id=? AND status='running'""",
            (
                status,
                answer,
                json.dumps(usage),
                json.dumps(trace) if trace is not None else None,
                json.dumps(error),
                json.dumps(workspace_changed) if workspace_changed is not None else None,
                workspace_note,
                native_turn,
                finished_at if finished_at is not None else now(),
                turn_id,
            ),
        )
        return cur.rowcount

    def set_profile(self, agent_id, profile):
        self.db.execute(
            "UPDATE agents SET config=json_set(config,'$.profile',json(?)) WHERE agent_id=?",
            (json.dumps(profile), agent_id),
        )

    def set_model(
        self,
        agent_id: str,
        backend: str,
        model: str,
        effort: str | None,
        *,
        supported_efforts: Sequence[str] | None = None,
    ) -> tuple[str | None, str | None, str | None, bool]:
        """Update only profile.models.<backend> and profile.effort without touching permissions."""
        with self.write():
            row = self.db.execute(
                "SELECT closed, "
                "json_extract(config, '$.profile.models.' || ?) AS prev_model, "
                "json_extract(config, '$.profile.effort') AS prev_effort "
                "FROM agents WHERE agent_id=?",
                (backend, agent_id),
            ).fetchone()
            if row is None:
                raise HubError("AGENT_NOT_FOUND", "No such agent in this project.")
            if row["closed"]:
                raise HubError("AGENT_CLOSED", "Reopen this agent before changing model.")
            prev_model: str | None = row["prev_model"]
            prev_effort: str | None = row["prev_effort"]
            effort_reset = False
            if effort is not None:
                new_effort: str | None = effort
            elif (
                prev_effort is not None
                and supported_efforts is not None
                and prev_effort not in supported_efforts
            ):
                new_effort = None
                effort_reset = True
            else:
                new_effort = prev_effort
            self.db.execute(
                """UPDATE agents
                   SET config=json_set(
                       CASE WHEN json_type(config, '$.profile.models') = 'object'
                            THEN config
                            ELSE json_set(config, '$.profile.models', json('{}'))
                       END,
                       '$.profile.models.' || ?, ?,
                       '$.profile.effort', ?
                   )
                   WHERE agent_id=?""",
                (backend, model, new_effort, agent_id),
            )
        return prev_model, prev_effort, new_effort, effort_reset

    def probe_result(self, server: str, digest: str) -> bool | None:
        row = self.db.execute(
            "SELECT has_file_tools FROM tool_probes WHERE server=? AND spec_digest=?",
            (server, digest),
        ).fetchone()
        return None if row is None else bool(row["has_file_tools"])

    def record_probe(self, server: str, digest: str, has_files: bool) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO tool_probes(server, spec_digest, has_file_tools, checked_at) "
            "VALUES(?,?,?,?)",
            (server, digest, int(has_files), now()),
        )

    def clear_probe(self, server: str, digest: str) -> None:
        self.db.execute(
            "DELETE FROM tool_probes WHERE server=? AND spec_digest=?",
            (server, digest),
        )
