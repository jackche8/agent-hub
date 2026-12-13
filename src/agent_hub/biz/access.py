"""One desktop approval boundary for local HTTP, MCP and project registration."""

from ..logic.common import HubError, Paths
from ..logic.preset_store import Store
from ..logic.tool_policy import Settings, widened


class Access:
    def __init__(self, store: Store, confirm):
        self.store = store
        self.confirm = confirm

    async def require(self, message):
        if len(message) > 3000:
            raise HubError("CONFIRM_LIMIT", "变更过多，无法完整展示，请分批提交")
        if await self.confirm(message) is not True:
            raise HubError("CONFIRM_CANCELLED", "用户取消桌面确认，已拒绝变更")

    async def register(self, paths: Paths):
        if self.store.registered().get(paths.key) == paths.project:
            return
        await self.require(f"允许 Agent Hub 添加项目？\n{str(paths.project)!r}")
        if not paths.project.is_dir() or paths.project.resolve() != paths.project:
            raise HubError("PROJECT_PATH", "确认期间目录已改变，请重新选择")
        self.store.register(paths)

    async def configure(self, settings: Settings):
        previous = self.store.settings()
        if changes := widened(previous, settings):
            await self.require("允许放宽所有项目的全局权限？\n" + "\n".join(changes))
        with self.store.write():
            if self.store.settings() != previous:
                raise HubError("POLICY_CHANGED", "全局设置已改变，请刷新后重试")
            self.store.configure(settings)

    async def presets(self, apply, pid=None):
        """Preview the actual create/import/update (including role caps), never await under a DB lock."""

        def snapshot():
            active = {row["preset_id"]: row for row in self.store.presets()}
            return active, self.store.baselines()

        def baselines_for(row, active, active_names, deleted):
            refs = []
            old = active.get(row["preset_id"])
            if old:
                refs.append(old)
            if not old or (old["scope"], old["name"]) != (row["scope"], row["name"]):
                if same := deleted.get((row["scope"], row["name"])):
                    refs.append(same)
                if row["scope"] != "global":
                    shared = active_names.get(("global", row["name"])) or deleted.get(
                        ("global", row["name"])
                    )
                    if shared:
                        refs.append(shared)
            return refs

        with self.store.write() as transaction:
            settings = self.store.settings()
            previous = snapshot()
            active, deleted = previous
            active_names = {(row["scope"], row["name"]): row for row in active.values()}
            result = apply()
            changes = []
            rows = result["presets"] if "presets" in result else [result]
            for row in rows:
                added = []
                for base in baselines_for(row, active, active_names, deleted):
                    for item in widened(settings, settings, base, row):
                        if item not in added:
                            added.append(item)
                if added:
                    changes.append(f"{row['scope']} {row['name']!r}: " + "；".join(added))
            if not changes:
                return result
            transaction.rollback()

        project = str(self.store.paths.project)
        await self.require(
            f"允许放宽预设权限？全局预设影响所有项目。\n项目：{project!r}\n" + "\n".join(changes)
        )
        with self.store.write():
            if self.store.settings() != settings or snapshot() != previous:
                raise HubError("POLICY_CHANGED", "预设或全局设置已改变，请刷新后重试")
            return apply()
