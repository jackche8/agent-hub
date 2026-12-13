"""The same policy resolution runs at creation, dispatch, resume and rollback."""

from ..logic.backends.agy import Agy
from ..logic.backends.codex import Codex
from ..logic.common import Engine, HubError, Object
from ..logic.mcp_catalog import discover, read_catalog, workspace_conflict
from ..logic.sessions import Sessions
from ..logic.tool_policy import FILE_TOOLS, Plan, Profile, compile_plan


def driver(store: Sessions, backend: Engine, agent_id: str = "catalog"):
    return {"agy": Agy, "codex": Codex}[backend](store.paths, agent_id)


def plan_for(store: Sessions, agent: Object, *, enforce: bool = True) -> Plan:
    catalog, workspace = read_catalog(store.paths.project)
    plan = compile_plan(
        agent["backend"],
        store.settings(),
        Profile.model_validate(agent["profile"]),
        catalog,
        deny_write=agent["deny_write"],
        strict=enforce,
    )
    if plan.backend == "agy":
        conflict = workspace_conflict(workspace, plan.servers, store.paths.project)
        if conflict and enforce:
            raise HubError(conflict["code"], conflict["message"])
        if conflict and not plan.conflict:
            plan.conflict = conflict
    return plan


async def require_files(plan: Plan):
    if plan.mcp_only:
        names = await discover("myai_tools", plan.servers["myai_tools"])
        if not FILE_TOOLS.intersection(names):
            raise HubError("MYAI_REQUIRED", "myai_tools 未提供文件工具，请确认项目登记和工具权限")
