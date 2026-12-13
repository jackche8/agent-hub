"""SQLite session ownership, checkpoints and durable jobs, adapted from codex-mcp."""

import json
import os
import sqlite3
from datetime import UTC, datetime
from typing import Literal

from .common import HubError, Paths
from .common import Object as Record
from .preset_store import INIT_BUSY_TIMEOUT_SEC, RUNTIME_BUSY_TIMEOUT_MS, Store, ident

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


_TURN_COLS_NO_TRACE = (
    "turn_id, agent_id, session_id, action, prompt, status, answer, usage, "
    "error, workspace_changed, workspace_note, source, created_at, finished_at"
)
_TURN_COLS_WITH_TRACE = f"{_TURN_COLS_NO_TRACE}, trace"
TraceMode = Literal["outline"] | bool
_OUTLINE_TOOL_KEYS = ("kind", "id", "tool", "server", "status", "at")
_OUTLINE_MESSAGE_KEYS = ("kind", "id", "tool", "server", "status", "at", "output")


def outline_trace(trace: list[Record]) -> list[Record]:
    """Project trace entries to lightweight outline form (omitting tool arguments/output)."""
    out: list[Record] = []
    for entry in trace:
        if not isinstance(entry, dict):
            continue
        keys = _OUTLINE_MESSAGE_KEYS if entry.get("kind") == "message" else _OUTLINE_TOOL_KEYS
        out.append({k: entry[k] for k in keys if k in entry})
    return out


def _turn(row: sqlite3.Row, include_trace: TraceMode = True) -> Record:
    result = dict(row)
    for col in ("pid", "previous", "native_turn", "cancel_requested"):
        result.pop(col, None)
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
        turn_needed = ("workspace_changed", "workspace_note", "source")

        def pending():
            existing = {
                row["name"]
                for row in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
                )
            }
            if not _SCHEMA_OBJECTS <= existing:
                return True, False, []
            agent_cols = {row["name"] for row in self.db.execute("PRAGMA table_info(agents)")}
            turn_cols = {row["name"] for row in self.db.execute("PRAGMA table_info(turns)")}
            return (
                False,
                "source" in agent_cols,
                [col for col in turn_needed if col not in turn_cols],
            )

        need_objects, has_agent_source, missing_turns = pending()
        if not need_objects and not has_agent_source and not missing_turns:
            return
        with self.write():
            need_objects, has_agent_source, missing_turns = pending()
            if need_objects:
                for stmt in _SCHEMA_STMTS:
                    self.db.execute(stmt)
                _, has_agent_source, missing_turns = pending()
            if has_agent_source:
                self.db.execute(
                    "INSERT OR IGNORE INTO agent_sources(agent_id, source) "
                    "SELECT agent_id, source FROM agents WHERE source IS NOT NULL"
                )
                self.db.execute("ALTER TABLE agents DROP COLUMN source")
            for col in missing_turns:
                self.db.execute(f"ALTER TABLE turns ADD COLUMN {col} TEXT")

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

    def rollback_target(self, aid, key):
        """Read-only lookup of rollback checkpoint; concurrency is owned by Runner EXCLUSIVE."""
        agent = self.agent(aid, idle=True)
        sid = agent["active_session_id"]
        row = self.db.execute(
            "SELECT rowid,* FROM turns WHERE turn_id=? AND agent_id=? AND session_id=? AND action='send'",
            (key, aid, sid),
        ).fetchone()
        if not row:
            raise HubError("TURN_NOT_FOUND", "找不到当前会话的用户消息")
        return row

    def checkpoint(self, aid, key):
        with self.write():
            agent = self.agent(aid, idle=True)
            sid = agent["active_session_id"]
            row = self.db.execute(
                "SELECT rowid,* FROM turns WHERE turn_id=? AND agent_id=? AND session_id=? AND action='send'",
                (key, aid, sid),
            ).fetchone()
            if not row:
                raise HubError("TURN_NOT_FOUND", "找不到当前会话的用户消息")
            self.db.execute("UPDATE agents SET rewind_pid=? WHERE agent_id=?", (os.getpid(), aid))
            return row

    def restore(self, row, branch):
        with self.write():
            self.db.execute(
                "DELETE FROM turns WHERE session_id=? AND rowid>=?",
                (row["session_id"], row["rowid"]),
            )
            self.db.execute(
                "UPDATE sessions SET thread_id=?, title=CASE WHEN ? IS NULL THEN 'New session' ELSE title END WHERE session_id=?",
                (branch, branch, row["session_id"]),
            )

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

    def turn(self, agent_id: str, turn_id: str) -> Record:
        row = self.db.execute(
            f"SELECT {_TURN_COLS_WITH_TRACE} FROM turns WHERE agent_id=? AND turn_id=?",
            (agent_id, turn_id),
        ).fetchone()
        if row is None:
            raise HubError("TURN_NOT_FOUND", "No such turn for this agent.")
        return _turn(row)

    def last_turn(self, agent_id: str, session_id: str | None = None) -> Record | None:
        """Return the latest turn in the agent's active (or given) session, without prompt/trace."""
        sid = session_id if session_id is not None else self.agent(agent_id)["active_session_id"]
        row = self.db.execute(
            f"SELECT {_TURN_COLS_NO_TRACE} FROM turns WHERE agent_id=? AND session_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (agent_id, sid),
        ).fetchone()
        if row is None:
            return None
        turn = _turn(row, include_trace=False)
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
            return {"items": [_turn(row, include_trace)]}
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
            "items": [_turn(row, include_trace) for row in reversed(page)],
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
