"""The same policy resolution runs at creation, dispatch, resume and rollback."""

from ..logic.backends.agy import Agy
from ..logic.backends.codex import Codex
from ..logic.common import Engine, HubError, Object
from ..logic.mcp_catalog import discover, read_catalog
from ..logic.sessions import Sessions
from ..logic.tool_policy import Plan, Profile, compile_plan


def driver(store: Sessions, backend: Engine, agent_id: str = "catalog"):
    return {"agy": Agy, "codex": Codex}[backend](store.paths, agent_id)


def plan_for(store: Sessions, agent: Object) -> Plan:
    catalog, _ = read_catalog(store.paths.project)
    return compile_plan(
        agent["backend"],
        store.settings(),
        Profile.model_validate(agent["profile"]),
        catalog,
        deny_write=agent["deny_write"],
    )


async def require_files(plan: Plan):
    if plan.mcp_only:
        names = await discover("myai_tools", plan.servers["myai_tools"])
        if not any(n.startswith("fs_") or n in ("glob", "grep", "file_edit") for n in names):
            raise HubError("MYAI_REQUIRED", "myai_tools 未提供文件工具，请确认项目登记和工具权限")
