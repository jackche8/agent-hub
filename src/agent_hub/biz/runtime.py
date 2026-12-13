"""The same policy resolution runs at creation, dispatch, resume and rollback."""

from ..logic.backends.agy import Agy
from ..logic.backends.codex import Codex
from ..logic.common import Engine, HubError, Object
from ..logic.mcp_catalog import allowed, discover, read_catalog, workspace_conflict
from ..logic.sessions import Sessions
from ..logic.tool_policy import (
    FILE_TOOLS,
    NATIVE_FILE_TOOLS,
    Plan,
    Profile,
    Settings,
    compile_plan,
    configured_mcp_files,
    mounted_servers,
    myai_conflict,
    narrow,
    plan_warnings,
    spec_digest,
)


def driver(store: Sessions, backend: Engine, agent_id: str = "catalog"):
    return {"agy": Agy, "codex": Codex}[backend](store.paths, agent_id)


def needs_summary_catalog(store: Sessions, backend: Engine, settings: Settings) -> bool:
    """Whether agent summary/list conflict checks require reading project MCP catalog files."""
    return settings.mcp_only or (
        backend == "agy" and (store.paths.project / ".agents/mcp_config.json").exists()
    )


def resolve_summary_conflict(
    store: Sessions,
    agent: Object,
    *,
    settings: Settings,
    needs_catalog: bool,
    catalog: Object,
    workspace: set[str],
    catalog_error: Object | None,
    servers: Object | None = None,
) -> Object | None:
    """Single source of truth for agent summary `conflict`, shared by agent/list and agent.updated."""
    if not needs_catalog:
        return None
    if catalog_error is not None:
        return catalog_error
    if servers is None:
        if "profile" not in agent:
            return None
        acl = narrow(settings.permissions, Profile.model_validate(agent["profile"]).permissions)
        servers = mounted_servers(settings, acl, catalog, bool(agent.get("deny_write")))
    conflict = myai_conflict(settings, servers)
    if not conflict and agent["backend"] == "agy" and workspace:
        conflict = workspace_conflict(workspace, servers, store.paths.project)
    return conflict


def summary_conflict(store: Sessions, agent: Object) -> Object | None:
    """Compute live single-agent summary conflict (identical to agent/list) from store + catalog."""
    backend = agent.get("backend")
    if backend not in ("agy", "codex") or "profile" not in agent:
        return None
    settings = store.settings()
    if not needs_summary_catalog(store, backend, settings):
        return None
    catalog, workspace, catalog_error = {}, set(), None
    try:
        catalog, workspace = read_catalog(store.paths.project)
    except HubError as exc:
        catalog_error = exc.payload()
    return resolve_summary_conflict(
        store,
        agent,
        settings=settings,
        needs_catalog=True,
        catalog=catalog,
        workspace=workspace,
        catalog_error=catalog_error,
    )


def plan_for(store: Sessions, agent: Object, *, enforce: bool = True) -> Plan:
    catalog, workspace, catalog_error = {}, set(), None
    try:
        catalog, workspace = read_catalog(store.paths.project)
    except HubError as exc:
        if enforce:
            raise
        catalog_error = exc.payload()
    plan = compile_plan(
        agent["backend"],
        store.settings(),
        Profile.model_validate(agent["profile"]),
        catalog,
        deny_write=agent["deny_write"],
        strict=enforce,
        probe=store.probe_result,
    )
    if catalog_error:
        plan.conflict = catalog_error
    elif plan.backend == "agy":
        conflict = workspace_conflict(workspace, plan.servers, store.paths.project)
        if conflict and enforce:
            raise HubError(conflict["code"], conflict["message"])
        if conflict and not plan.conflict:
            plan.conflict = conflict
    return plan


async def require_files(plan: Plan, store: Sessions | None = None):
    if plan.mcp_only:
        spec = plan.servers["myai_tools"]
        digest = spec_digest(spec)
        try:
            names = await discover("myai_tools", spec)
        except HubError:
            if store is not None:
                store.clear_probe("myai_tools", digest)
            raise
        has_files = any(t in FILE_TOOLS and allowed(spec, t) for t in names)
        if store is not None:
            store.record_probe("myai_tools", digest, has_files)
        if not has_files:
            raise HubError("MYAI_REQUIRED", "myai_tools 未提供文件工具，请确认项目登记和工具权限")
        plan.file_tools = "mcp_verified"


async def verify_file_tools(store: Sessions, plan: Plan) -> list[str]:
    if plan.mcp_only:
        await require_files(plan, store)
        return []
    if NATIVE_FILE_TOOLS[plan.backend].intersection(plan.native):
        plan.file_tools = "native"
        return []
    spec = configured_mcp_files(plan.servers)
    if not spec:
        plan.file_tools = "none"
        return plan_warnings(plan)
    digest = spec_digest(spec)
    try:
        names = await discover("myai_tools", spec)
    except HubError as exc:
        if exc.code == "SERVICE_DRAINING":
            raise
        store.clear_probe("myai_tools", digest)
        plan.file_tools = "mcp_unverified"
        return plan_warnings(plan, probe_error=str(exc))
    has_files = any(t in FILE_TOOLS and allowed(spec, t) for t in names)
    store.record_probe("myai_tools", digest, has_files)
    plan.file_tools = "mcp_verified" if has_files else "none"
    return [] if has_files else plan_warnings(plan, verified_empty=True)
