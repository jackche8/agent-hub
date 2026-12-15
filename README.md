# Agent Hub

在同一个项目中直接和 AGY、Codex 对话，或通过四个 stdio MCP 工具把工作交给它们。网页与 MCP 使用同一组服务、权限计算和会话数据。每个 MCP 进程和每个后端服务实例只绑定一个项目。

Agent Hub is a local web console and MCP server for AGY and Codex. Manage projects, share role presets, restrict tools and rewind conversations. Released under the [MIT License](LICENSE).

## 本机启动

需要 Python 3.12 以上、uv 和已安装、已登录的 `agy` 与 `codex` 命令行工具。克隆仓库后，在仓库根目录运行以下命令。示例用当前目录演示，也可以把 `PROJECT` 换成其他可信项目的绝对路径。

```bash
uv sync --frozen
PROJECT="$PWD"
.venv/bin/agent-hub serve --project "$PROJECT" --port 4320 --idle-minutes 5
```

打开 [本机控制台](http://localhost:4320/)。只监听本机，请勿转发到公共网络。旧 AGY Hub 的 4319 端口已保留。`serve` 统一管理所有常驻 CLI 进程：`--idle-minutes` 控制空闲回收分钟数（默认 `5`，设为 `0` 表示从不回收；回收后下次发消息自动接回原原生会话，决策 #28）。各会话中的 `agent-hub mcp` 为 stdio 转发薄壳，服务未运行时默认自动执行 `systemctl --user start agent-hub.service` 并重试（可加 `--no-autostart` 关闭）。

首次登记项目需要 `DISPLAY` 或 `WAYLAND_DISPLAY`，确认框最多等 60 秒，启动器等待时间要超过 60 秒。

MYAI、ppwiki 和 Claude Code 角色文件需要自行配置。首次体验可直接创建 Agent。项目的 `.mcp.json`、`.agents/mcp_config.json` 和 `.pp/` 含本机配置或工作记录，默认由 Git 忽略。

### 添加项目和子代理

首次用 `serve` 或 `mcp` 登记目录、在控制台添加新项目、关闭「只用 MCP 工具」或扩大全局、项目预设、全局预设的有效权限（包括重新导入时解除禁写），须在运行 Hub 的桌面通过 zenity 确认。取消、60 秒超时、缺少 zenity 或无图形桌面时拒绝。确认期间权限已改变时请刷新后重试。已登记目录无需再次确认；只收窄权限或只开启「只用 MCP 工具」无需确认。

把本机文件夹拖到左侧「项目」栏即可添加并打开。浏览器提供绝对路径或本机 file URI 时直接添加。浏览器隐藏路径时，Hub 会在已知项目的同级目录中比对目录名、大小和修改时间。只有唯一匹配才自动打开。无法确定时请核对候选路径，或点击「选择本机文件夹」使用 Linux 桌面目录选择器（zenity）。也可点击「添加项目」直接填写绝对路径。Hub 不上传文件夹内容，不修改原目录。同一目录只登记一次。

左侧只列出通过 Hub 启动或主动添加的项目。点任一项目名右侧的「＋」，选择 AGY 或 Codex，再选择角色预设、模型和工具权限。没有预设时，可以在创建页直接导入 Claude Code 角色。创建后的子代理按后端分组。每个项目独立加载自己的服务和对话。添加到 Hub 不会自动在 MYAI 登记。

默认数据目录是 `~/.local/state/agent-hub`。相同 `--data-dir` 共用全局权限、提示模式和三个全局角色。Agent、项目自建预设、会话、工作记录及 CLI 数据按项目实际路径的哈希值分开。请保护这个目录，内有提示、对话、本机登录副本和运行工具所需的私人设置。

### 全局角色

在控制台打开「预设 → 导入 Claude Code」，将本机同名角色同步到 Hub。首次同步会沿用当前项目此前导入的角色 ID、后端模型、推理强度和工具选择。项目自建预设即使同名也会保留。控制台用「全局」和「本项目」区分两者。

| 全局角色 | 本机角色约定 |
| --- | --- |
| 编码员 `coder` | 简洁实现、按职责封装、优先复用。删除只用项目的 MYAI 回收站，禁止清空桌面或永久删除。 |
| 前端 `frontend` | 先提供 2–3 套可预览模板，用户选定后才实施。优先使用现有图标，保持对齐，减少装饰。 |
| 审查员 `reviewer` | 检查需求、模板选择记录、实现和测试。禁用文件编辑工具，保留上层允许的测试终端。终端仍可能写入，角色提示词明确禁止修改。 |

点击角色的「编辑 → 保存全局预设」后，各项目新建的 Agent 使用更新后的配置，已建 Agent 保留自己的副本。修改只保存在 Hub。重新导入会用 Claude Code 的描述和提示词覆盖 Hub 内对应内容。角色规则来自本机 Claude 文件，审查员工具限制另由 Hub 执行。角色只共用服务和工具名称，连接参数始终取自当前项目。

也可由本机用户运行 `agent-hub sync-roles --project "$PWD" --check` 预览三个全局角色的差异。去掉 `--check` 后同步本机安装的三个同名 Markdown 文件。新导入的全局编码员和前端默认使用 AGY 的 `gemini-4-neon-xhigh`，全局审查员默认使用 Codex 的 `gpt-6.3-astra` 和 `max`。派发前通过 `hub models` 确认当前登录环境可用。

同步会保留已有的角色 ID、模型选择、权限与所有项目自建预设。默认遇到手动更改的正文或已移除的托管角色时整批停止。启动器可用 `--keep-custom` 报告并跳过这些角色，继续更新其他受管角色。核对后可显式加 `--accept-existing` 采用本机正文，首次接管未选模型的审查员时会应用上述审查默认值。该命令仅供本机操作，项目 MCP 无权更新全局角色。

### 通过 MCP 调用

在调用端的 MCP 设置加入以下服务。把 `/path/to/agent-hub` 换成仓库绝对路径，`/path/to/project` 换成要管理的项目绝对路径。MCP 可以单独使用。若有改数据目录，两个命令须带同一个 `--data-dir`。

```json
{
  "mcpServers": {
    "agent-hub": {
      "command": "/path/to/agent-hub/.venv/bin/agent-hub",
      "args": ["mcp", "--project", "/path/to/project"]
    }
  }
}
```

## 权限与提示

1. 在 MYAI 登记项目，让启动器在该项目写入 `myai_tools` 与 `ppwiki`。Hub 只读取项目的 `.mcp.json` 和 `.agents/mcp_config.json` 的 `mcpServers`。后者的同名声明优先，会排除已禁用的服务和管理器自身。请只使用你信任的项目与服务，加载工具列表会运行其中的命令。
2. 在「全局设置」、预设编辑页或新建子代理时，点「项目 MCP 工具 → MYAI 编辑工具 → 选择工具」。列表来自当前项目的实际服务。可以单独勾选精确编辑（`file_edit`）、写入文件（`fs_write`）、移入回收站（`fs_delete`）等工具。全局只记录服务名和工具名。更改从下一回合生效，可以手动停止当前回合。
3. 若文件和命令都要走 MYAI，开启「只用 MCP 工具」。默认只选项目的 myai_tools 与 ppwiki，也可明确选择其他服务。没有可用的 myai_tools 文件工具时会拒绝创建和运行。仅开启你需要的服务，第三方工具遵循各自的权限规则。
4. 「预设」可添加、编辑、删除和导入 Claude Code 角色。「使用预设」可选后端、模型、提示及工具。权限取全局、预设和创建时选项的交集。省略列表表示继承，空数组表示全关。已创建的 Agent 保留当时的角色副本，仍受当前全局上限约束。「Agent 详情」可继续缩小权限。
5. 提示模式仅由全局设置控制（默认 `append`）。AGY 追加模式始终使用官方默认代理（不传 `--agent`），角色提示词写入隔离目录的 `GEMINI.md`，被禁内置工具通过隔离目录 `config/hooks.json` 的 `PreToolUse` 钩子拦截。AGY 没有追加系统提示的命令行参数，这与官方 CLI 写全局规则文件等效；官方默认代理会照常读取项目的 `AGENTS.md`，替换模式不读。AGY 替换模式在有提示词或收窄内置工具时使用 `--agent` 自定义角色（设置 `excludeDefaultComponents: true` 与 `tools` 白名单，并附带 `hub-guard.json` 纵深拦截，提示词留空时回落基础提示 `Assist the user in this project.`）。Codex 追加使用 developerInstructions，替换使用 baseInstructions。上限为 AGY 24,000 UTF-8 字节、Codex 64,000 字符。创建时依所选后端检查。
6. 导入读取 `$CLAUDE_CONFIG_DIR/agents/*.md`，默认为 `~/.claude/agents`。未指定模型的后端沿用其默认值。effort 仅交给 Codex。Edit、Write 或 NotebookEdit 禁令会排除 MYAI 的 fs_write、file_edit、fs_mkdir 和 fs_delete。AGY 原生只有通用 MCP 调用，Hub 使用私有 stdio 转接器同时过滤枚举与调用。名为 `reviewer` 的预设无论全局还是项目级都受 `REVIEW_LIMIT` 约束，限制为项目的 myai_tools 读取、搜索与终端工具及 ppwiki，并禁止直接编辑文件。要达到只读仍须限制终端和其他有写入能力的服务。

限制模式下，AGY 内置白名单最多包含 ask_question、search_web 和 update_steps。缩小 AGY 工具范围时会一并移除原生派遣与 swarm 工具。Codex 允许 shell 或 apply_patch 时使用 workspace-write 沙盒（便于运行命令和测试），两者均关闭时才使用 read-only 沙盒；Codex 不支持单独关闭 apply_patch，有 shell 即可写工作区，审查员的只读由回合后的 `workspace_changed` 检测和主管核对保证。限制模式下关闭 shell 和 view_image、使用只读沙盒及 never 审批，保留 live 网页搜索，apply_patch 名称仍可能存在但写入由沙盒拒绝。原生 spawn_agent 可能存在，子代理继承限制。这些内置选项无法把整个操作系统变成只读。MCP 端点本身仍须落实授权。

AGY 1.5.30 可能绕过私有配置中的 disabled 同名占位，直接启动项目 `.agents/mcp_config.json` 中的服务。因此该文件中存在未纳入本次计划的服务（包括管理器自身）时，AGY 拒绝创建和启动，返回 `AGY_MCP_CONFLICT` 并指出名称。可将相关声明移到 `.mcp.json`，不必放宽权限。允许的同名服务仍由 Hub 按需转接，过滤工具枚举和调用。

### 已知残留

- 本机 HTTP 只检查主机和 Origin，不验证调用者身份。能访问本机接口的进程（含 Agent 的终端）仍可在其他**已登记**项目建 Agent、发送消息，无需桌面确认，类似 Claude 的 SendMessage。仅登记可信项目，不要将此服务当作多用户隔离边界。
- AGY 被禁的内置工具（追加模式下全部被禁工具，替换模式下 AGY 仍会自行声明的 `manage_task`）由隔离目录的私有 `PreToolUse` 钩子拒绝调用，不能移除其声明；AGY 钩子在执行异常时可能放行。另有 `list_resources` 和 `read_resource`，用于枚举、读取服务提供的资源，不提供通用写入或命令执行。资源访问仍依赖服务自身的权限。模型未声明某工具不等同于已取得该工具的拒绝回执。
- 工具预览的 `operator_mode` 由控制台传入，会启动项目 catalog 中已登记的 MCP 服务以列出工具名，不弹桌面确认。原因是能访问本机 4320 端口的 Agent 已有终端，本来就能直接启动同一进程，加确认没有额外权限收益。
- 禁写 Agent 的工作区变化检测按 Git 仓库比对；超过 1 MB 的文件只比较大小和 mtime，不做全文哈希；若项目是更大 Git 仓库的子目录，仓库其他目录的提交（`HEAD` 变化）也可能被报告为变化。

## MCP 操作与统一默认值

四个工具都接受 `op`、`backend` 和可选的 `params`。用 `op: "help"` 查看精确结构，或传 `params: {"op":"send"}` 查看单一动作。HTTP 对应 `POST /api/{工具}/{动作}`，JSON 主体为 `{"backend":"agy","params":{}}`。MCP 的 `hub.preset_list` 返回两种范围的预设，按 `scope` 和 `name` 选取 `preset_id` 传给 `agent.create` 或 `agent.run`。MCP 只能管理项目预设，导入时跳过已存在的全局角色。全局权限和全局预设只能由本机控制台修改。

| 工具 | 动作 |
| --- | --- |
| agent | list、get、commands、create、run、send、wait、messages、cancel、close、reopen、delete |
| session | list、create、switch、compact、rollback |
| mcp | catalog、tools、status、restrict |
| hub | status、models、usage、settings、preset_list、preset_create、preset_update、preset_delete、preset_import |

| 选项 | AGY 和 Codex 的统一默认值 |
| --- | --- |
| backend | 必填，agy 或 codex |
| model、effort | 后端默认（AGY 跟随本机 `~/.gemini/antigravity-cli/settings.json` 的默认模型）。AGY 忽略 effort |
| mode、mcp_only | 仅全局设置控制，默认 append、false（预设与 Agent 创建参数不接受 mode） |
| permissions | 继承。未设置上限时允许内置工具与项目激活的 MCP |
| wait、timeout_sec | true、120。等待超时会返回 running。回合本身不限时长，结束或取消为止 |
| send.interrupt | false，有工作时拒绝插队 |
| messages.include_trace、limit、before | true（支持 false/"outline"）、200、null，按对话顺序返回回合及 has_more/total |
| cancel.turn_id | 省略时取消该 Agent 当前的回合 |
| list.include_closed | false |

用 `agent` 的 `run` 直接创建子代理并发送任务。下例只在上层允许的范围内使用指定服务和工具。

```json
{
  "op": "run",
  "backend": "codex",
  "params": {
    "name": "查阅",
    "prompt": "读取本项目的 README，整理启动步骤。",
    "permissions": {
      "builtins": {"agy": ["search_web"], "codex": ["web_search"]},
      "mcp_servers": ["myai_tools", "ppwiki"],
      "mcp_tools": {"myai_tools": ["fs_read", "fs_list", "grep"]}
    },
    "wait": false
  }
}
```

可先用 `hub.preset_list` 找到 `preset_id` 放入 params。`agent.list` 与 `agent.get` 会带出该 Agent 全部会话最新结束时间 `last_finished_at` 与当前运行回合开始时间 `active_started_at`（UTC ISO 或 null）；`agent.get` 另返回当前生效权限、`conflict` 及当前活跃会话的最后一个回合 `last_turn`（不含 `prompt` 与 `trace`）。运行中回合的回答文字与工具调用会持续写入，可通过 `agent.messages` 传 `turn_id` 读取当前进展（Codex 出现新候选消息取代前文时，前文会按发生顺序以 `kind="message"` 记入 `trace`；有原生标识的 `trace` 条目带稳定字符串字段 `id`，无原生标识时省略该键）；`agent.wait` 仍在回合结束后返回最终结果，之后用 `agent.send` 传 agent_id 和 prompt 续聊。使用 `session.rollback` 传 agent_id 与指定用户消息的 turn_id，返回原文 draft。运行中请先停止。回退只改会话上下文，已完成的文件改动不会复原。

每个 AGY Agent 对应一个原生会话，不再逐轮分叉，也不支持 `session.rollback`（返回 `ROLLBACK_UNAVAILABLE`；仍可新建或切换会话）。Codex 使用 `thread/fork` 的 `beforeTurnId` 回退，首轮回退重设为空白会话，后端不支持时显示错误并保留原历史。

AGY 有两种不同的压缩机制，请勿混淆：
- **磁盘缩容 `agy conversations compact`**：仅对离线历史存储做磁盘级压缩，不改变运行中的模型上下文窗口；
- **原生上下文压缩 ACP `/compact`（`session.compact`）**：在运行中的 ACP 会话内压缩上下文。在当前实测版本（AGY 1.5.30）下，通过 `--agent` 启动的自定义角色命令列表不含 `compact`，结构化 `session.compact` 会显式返回 `COMPACT_UNAVAILABLE`；但当上下文达到上限时，AGY 底层仍会自动触发 `CHECKPOINT` 压缩（AGY 1.5.30 实测观测约 500K token）。

网页打开时查询额度，每 30 分钟和按下刷新时重新查询。失败时该后端只显示错误。展开额度可查看各周期用量。

## 斜杠命令

网页输入框与 MCP `agent.send` 共用单段 `/cmd` 解析器（多级路径如 `/usr/bin/x` 不会误触发）。

- **Codex 支持的 8 个命令**（`agent.run` 仅允许 `/review` 与 skills）：
  - `/compact`：压缩当前会话的上下文。
  - `/review [--base <分支> | --commit <sha> [标题] | <说明>]`：发起代码审查回合（默认审查未提交改动）。
  - `/new [标题]`：新建空白会话并切换过去。
  - `/fork [标题]`：从当前会话分叉出新会话，已有历史以只读形式保留。
  - `/undo [N]`：撤销最近第 `N` 轮（默认 `1`），将原文放回输入框。
  - `/model [<模型> [强度]]`：查看当前配置与可用列表，或切换下一回合生效的模型与推理强度。
  - `/mcp [服务]`：查询当前 Agent 挂载的 MCP 服务与实时可用工具。
  - `/rename <标题>`：重命名当前会话并同步至 Codex 线程。
- **Skills**：输入 `/<skill> [参数]`，派发时在当前 Codex 进程上实时查询 `skills/list`，命中已启用的 skill 即结构化调用并原样透传参数；未命中、已禁用或查询失败则按原文发送。
- **不支持的原生命令**：Codex CLI 另有 64 项无对应 RPC 的原生命令，输入时直接返回 `400 UNSUPPORTED_COMMAND`（不发给模型、不扣额度），并列出支持的命令及转义写法。
- **AGY**：不解析、不拦截，所有 `/cmd` 与 `\/...` 均原样交给 AGY CLI 处理；弹窗命令列表来自其 `available_commands_update`。
- **转义写法**：需强制按普通文本发送时，在控制台加反斜杠写成 `\/status`，在 MCP JSON 中写成 `"\\/status"`。
- **升级 Codex 后更新 64 项名单**：从新版 `codex` 二进制的命令表（`.data.rel.ro` 与 `SlashCommand::from_str` 别名表）或源码重新提取全部主命令与别名，排除 Hub 支持的 8 项后同步更新 `src/agent_hub/biz/slash.py` 中的 `CODEX_UNSUPPORTED_COMMANDS_VERSION`、`CODEX_UNSUPPORTED_PRIMARY_COMMANDS`、`CODEX_UNSUPPORTED_ALIASES` 及对应单测。

## 开发与发布

本机的 `.venv` 是生产环境：常驻控制台服务（`agent-hub.service`）与各会话的 `agent-hub mcp` 薄壳都从这里加载代码，装的是某个提交的固定副本，不随源码改动。所有 CLI 子进程均由常驻服务统一管理。开发和测试用可编辑安装的 `.venv-dev`，改源码不会影响正在跑的 Agent。

```bash
uv venv --python 3.12 .venv-dev && uv pip install --python .venv-dev/bin/python -e . --group dev   # 首次
.venv-dev/bin/python scripts/release.py --dry-run            # 预览发布计划、健康状态与识别到的进程，不发信号、不安装
.venv-dev/bin/python scripts/release.py --restart            # 常规 L2 发布：排空 -> 等空闲 -> 安装 -> 重启并验 /api/health
.venv-dev/bin/python scripts/release.py                      # 仅排空并安装，完成后自动 resume（不重启）
.venv-dev/bin/python scripts/release.py <提交> --restart     # 发布或回滚到指定提交
.venv-dev/bin/python scripts/release.py --migrate-l1 --dry-run  # 首次从旧 worker 架构（如 bb094ae）升级前预览
.venv-dev/bin/python scripts/release.py --migrate-l1 --restart  # 首次升级维护窗口（等待旧 worker 退出，或加 --force 强制收敛）
```

**常规 L2 发布**：`release.py` 自动调用 `POST /internal/admin/drain`，默认轮询 `/api/health` 直至 `active_ops == 0 && pending_finishes == 0` 后再安装并重启（失败、超时、Ctrl-C 或未带 `--restart` 时自动 `POST /internal/admin/resume`）。若存在未落盘终态（`pending_finishes > 0`），默认拒绝重启；仅显式传 `--force` 才会在打印醒目告警后继续。

**首次从旧 worker 架构升级（`--migrate-l1`）**：
1. 校验 4320 端口监听进程与 `systemctl --user show -p MainPID` 及生产 `.venv` 命令行归属一致，否则拒绝执行；
2. 先安装新提交到 `.venv`，让 `biz/worker.py` 迁移桩立即生效（新派发的旧回合直接报 `UPGRADE_REQUIRED`）；
3. 递归遍历 `/proc/*/stat` 识别归属当前数据目录的存量旧 worker、全部后代及其各自独立进程组（含两层 `start_new_session` 的 CLI）并记录 `(pid, starttime, cmdline)` 指纹：默认等待归零（步骤 3A），`--force` 核验指纹后逐一 `SIGTERM`（5s）→ `SIGKILL`（步骤 3B）并全量复查，残留任一则拒绝重启；
4. 重启 `agent-hub.service` 并校验 `/api/health`；升级后须刷新浏览器控制台并重连所有已打开的旧 MCP 会话。

发布记录写在 `.venv/agent-hub-release`。已启动的旧 MCP 进程在重连后切换至新版本薄壳。

## 验证与分层

```bash
.venv-dev/bin/python scripts/gate.py
.venv-dev/bin/python scripts/gate.py --mutations --live
```

单一入口限制 300 秒。需要本机两个 CLI、Chrome 或 Playwright Chromium，以及可读取的 MYAI 源代码与其虚拟环境。测试默认使用 `/data/projects/MYAI`，可用 MYAI_APP_ROOT 指定。测试在系统临时目录创建独立登记库、项目、回收站和 CLI 设置。--live 会使用已登录的模型与 Claude 的 coder 预设，每个后端一个主场景。--mutations 不运行 live 测试，在临时副本故意改坏规则，检查相对应的测试确实失败。

```text
web/  控制台  ── HTTP/SSE ──┐
MCP 客户端 ── stdio 薄壳 ───┴─→ biz/transport → biz/service → biz/runner、events
                                           ↓
                                logic/ 权限、目录、预设、SQLite、subproc
                                           ↓
                                logic/backends/ AGY ACP、Codex App Server
```
