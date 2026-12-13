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
        """Preview the actual import/update (including role caps), never await under a DB lock."""

        def snapshot():
            rows = [self.store.preset(pid)] if pid else self.store.presets()
            return {row["preset_id"]: row for row in rows}

        with self.store.write() as transaction:
            settings = self.store.settings()
            previous = snapshot()
            result = apply()
            changes = []
            for row in [result] if pid else result["presets"]:
                if old := previous.get(row["preset_id"]):
                    if added := widened(settings, settings, old, row):
                        changes.append(f"{row['scope']} {old['name']!r}: " + "；".join(added))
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
