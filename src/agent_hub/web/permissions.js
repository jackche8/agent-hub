import { button, engines, esc, guarded, post, title } from './shared.js'

export const empty = () => ({ builtins: {}, mcp_servers: null, mcp_tools: {} })
const writeTools = ['file_edit', 'fs_write', 'fs_delete', 'fs_mkdir']
const myai = 'myai_tools'
const myaiLabels = new Map([
  ['file_edit', '精确编辑'],
  ['fs_write', '写入文件'],
  ['fs_mkdir', '新建文件夹'],
  ['fs_delete', '移入回收站'],
  ['fs_read', '读取文件'],
  ['fs_info', '文件信息'],
  ['fs_list', '列出目录'],
  ['glob', '查找文件'],
  ['grep', '搜索内容'],
  ['terminal_exec', '执行命令'],
  ['terminal_session', '终端会话'],
])
const intersect = (list, ...filters) =>
  list.filter((x) => filters.every((f) => !f || f.includes(x)))
const unique = (xs) => Array.from(new Set(xs))
const prioritize = (list, first) => unique([...intersect(first, list), ...list])
const checked = (value) => (value ? 'checked' : '')
const disabled = (value) => (value ? 'disabled' : '')
function check(key, on, locked = false, caption = '') {
  const label = caption ? `<span>${esc(caption)}<small>${esc(key)}</small></span>` : esc(key)
  return `<label class="check"><input type="checkbox" data-key="${esc(key)}" ${checked(on)} ${disabled(locked)}>${label}</label>`
}
function selected(root) {
  return [...root.querySelectorAll('[data-key]:checked:not(:disabled)')].map((el) => el.dataset.key)
}

function myaiWarning(local, globalNames, available) {
  if (!local.includes(myai))
    return '当前项目未接入 myai_tools。请在 MYAI 登记此目录，并检查本项目的 .mcp.json 或 .agents/mcp_config.json。'
  if (globalNames && !globalNames.includes(myai)) return '全局设置未允许 myai_tools。'
  if (!available.includes(myai)) return '当前角色权限未允许 myai_tools。'
  return ''
}

function toolSummary(enabled, list, readOnly) {
  if (!enabled) return '未加载'
  if (list) return list.length ? `已选 ${list.length} 项` : '已关闭全部工具'
  if (readOnly) return '角色已禁止编辑、写入、建目录和删除'
  return '继承可用工具'
}

// Omitting a list inherits future changes. Touching a checkbox creates an explicit allow-list.
export function permissionEditor(
  root,
  operator,
  initial,
  { operatorMode = false, shared = false, preset, backend, only } = {},
) {
  const value = structuredClone(initial || empty())
  const global = operatorMode ? empty() : operator.settings.permissions
  const role = preset?.permissions || empty()
  const restricted = only ?? operator.settings.mcp_only
  const previous = operatorMode || shared ? value.mcp_servers || [] : []
  const globalNames =
    global.mcp_servers ?? (restricted && !operatorMode ? ['myai_tools', 'ppwiki'] : null)
  const known = prioritize([...operator.servers, ...previous], [myai])
  const available = intersect(known, globalNames, role.mcp_servers)
  const defaultNames =
    operatorMode && restricted ? intersect(available, ['myai_tools', 'ppwiki']) : available
  const names = value.mcp_servers ?? defaultNames
  const reason = myaiWarning(operator.servers, globalNames, available)
  root.innerHTML = `<div class="inline between"><h3>项目 MCP 工具</h3>
      <button class="small text" id="reset-servers">${operatorMode ? '恢复默认' : '继承上层'}</button></div>
      <p class="hint">${operatorMode ? '全局按服务名设置权限上限，连接只使用当前项目的配置。' : '只使用当前项目的连接，权限不能超出全局和预设。'}</p>
      <div id="warning" class="info" ${reason ? '' : 'hidden'}>
        <b>MYAI 编辑工具</b><br>${reason}${restricted ? ' 只用 MCP 时无法创建或运行子代理。' : ''}</div>
      <div id="servers"></div>
      <div class="section"><h3>内置工具</h3><div id="native"></div></div>`
  for (const b of backend ? [backend] : engines) {
    const all = operator.builtins[b]
    const options = intersect(
      all,
      global.builtins[b],
      role.builtins[b],
      restricted ? operator.safe[b] : null,
    )
    const node = document.createElement('details')
    node.className = 'section'
    node.open = !!backend
    const hint =
      b === 'agy'
        ? '缩小工具范围时，派遣子代理的内置工具会一起关闭。'
        : 'shell 控制原生命令，apply_patch 控制沙盒写入。只读时工具名称仍可能显示。'
    node.innerHTML = `<summary>${title(b)} <small></small></summary><p class="hint">${hint}</p>
      <div class="inline"><button class="small text" data-reset>继承</button><button class="small text" data-clear>全部关闭</button></div>
      <div class="checkgrid"></div>`
    root.querySelector('#native').append(node)
    const grid = node.querySelector('.checkgrid')
    const paint = () => {
      const active = intersect(options, value.builtins[b])
      node.querySelector('small').textContent =
        ` · ${active.length} / ${all.length} ${value.builtins[b] ? '' : '（继承）'}`
      grid.innerHTML = all.map((k) => check(k, active.includes(k), !options.includes(k))).join('')
    }
    grid.onchange = () => {
      value.builtins[b] = selected(grid)
      paint()
    }
    node.querySelector('[data-reset]').onclick = () => {
      delete value.builtins[b]
      paint()
    }
    node.querySelector('[data-clear]').onclick = () => {
      value.builtins[b] = []
      paint()
    }
    paint()
  }
  const servers = root.querySelector('#servers')
  root.querySelector('#reset-servers').onclick = () => {
    value.mcp_servers = null
    value.mcp_tools = {}
    renderServers(defaultNames)
  }
  function renderServers(active) {
    servers.replaceChildren()
    for (const name of available) {
      const line = document.createElement('div')
      line.className = 'server'
      line.dataset.server = name
      const local = operator.servers.includes(name)
      line.innerHTML = `<div class="inline between">${check(name, active.includes(name), false, name === myai ? 'MYAI 编辑工具' : '')}
        ${local ? button('', '选择工具', 'chevronDown', 'small text', 'aria-expanded="false"') : '<small>当前项目未接入</small>'}</div>
        <div class="hint"></div><div class="tools-area" hidden></div>`
      servers.append(line)
      const box = line.querySelector('input'),
        open = line.querySelector('button'),
        area = line.querySelector('.tools-area')
      const update = () => {
        if (!box.checked) area.hidden = true
        if (open) {
          open.disabled = !box.checked
          open.setAttribute('aria-expanded', String(!area.hidden))
        }
        line.querySelector('.hint').textContent = toolSummary(
          local && box.checked,
          value.mcp_tools[name],
          name === myai && preset?.deny_write,
        )
      }
      update()
      box.onchange = () => {
        value.mcp_servers = [...servers.querySelectorAll('.server > .inline input:checked')].map(
          (el) => el.dataset.key,
        )
        if (!box.checked) {
          delete value.mcp_tools[name]
          area.replaceChildren()
        }
        update()
      }
      if (!open) continue
      open.onclick = () =>
        guarded(async () => {
          if (!area.hidden) {
            area.hidden = true
            update()
            return
          }
          area.hidden = false
          update()
          area.textContent = '加载工具中…'
          let list
          try {
            list = (await post('operator/tools', { server: name })).tools
          } catch (e) {
            area.textContent = e.message
            area.classList.add('error')
            return
          }
          if (!line.isConnected || !box.checked) return
          area.classList.remove('error')
          if (name === myai) list = prioritize(list, [...myaiLabels.keys()])
          const allowed = intersect(list, global.mcp_tools[name], role.mcp_tools[name]).filter(
            (t) => !(preset?.deny_write && name === myai && writeTools.includes(t)),
          )
          area.innerHTML =
            '<div class="inline"><button class="small text" data-reset>继承</button><button class="small text" data-clear>全部关闭</button></div><div class="checkgrid"></div>'
          const tools = area.querySelector('.checkgrid')
          const paint = () => {
            const checkedTools = intersect(allowed, value.mcp_tools[name])
            tools.innerHTML =
              list
                .map((t) =>
                  check(
                    t,
                    checkedTools.includes(t),
                    !allowed.includes(t),
                    name === myai ? myaiLabels.get(t) : '',
                  ),
                )
                .join('') || '<small>服务没有工具</small>'
            update()
          }
          area.querySelector('[data-reset]').onclick = () => {
            delete value.mcp_tools[name]
            paint()
          }
          area.querySelector('[data-clear]').onclick = () => {
            value.mcp_tools[name] = []
            paint()
          }
          tools.onchange = () => {
            value.mcp_tools[name] = selected(tools)
            update()
          }
          paint()
        }, open)
    }
  }
  renderServers(names)
  return () => ({
    ...value,
    mcp_tools: Object.fromEntries(
      Object.entries(value.mcp_tools).filter(
        ([name]) => !value.mcp_servers || value.mcp_servers.includes(name),
      ),
    ),
  })
}
