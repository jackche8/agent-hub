import { button, engines, esc, guarded, post, title } from './shared.js'

export const empty = () => ({ builtins: {}, mcp_servers: null, mcp_tools: {} })
const readOnly = ['file_edit', 'fs_write', 'fs_delete', 'fs_mkdir']
const intersect = (list, ...filters) => list.filter((x) => filters.every((f) => !f || f.includes(x)))
const unique = (xs) => Array.from(new Set(xs))
const checked = (value) => (value ? 'checked' : '')
const disabled = (value) => (value ? 'disabled' : '')
function check(key, text, on, locked = false) {
  return `<label class="check"><input type="checkbox" data-key="${esc(key)}" ${checked(on)} ${disabled(locked)}>${esc(text)}</label>`
}
function selected(root) {
  return [...root.querySelectorAll('[data-key]:checked:not(:disabled)')].map((el) => el.dataset.key)
}

// Omitting a list inherits future changes. Touching a checkbox creates an explicit allow-list.
export function permissionEditor(
  root,
  operator,
  initial,
  { operatorMode = false, preset, backend, only } = {},
) {
  const value = structuredClone(initial || empty())
  const global = operatorMode ? empty() : operator.settings.permissions
  const role = preset?.permissions || empty()
  const restricted = only ?? operator.settings.mcp_only
  const previous = operatorMode ? value.mcp_servers || [] : []
  const globalNames =
    global.mcp_servers ?? (restricted && !operatorMode ? ['myai_tools', 'ppwiki'] : null)
  const available = intersect(unique([...operator.servers, ...previous]), globalNames, role.mcp_servers)
  const defaultNames =
    operatorMode && restricted ? intersect(available, ['myai_tools', 'ppwiki']) : available
  const names = value.mcp_servers ?? defaultNames
  root.innerHTML = `<h3>内置工具</h3><p class="hint">${operatorMode ? '这里决定所有项目的权限上限。' : '只能从上层允许的工具中选择，未指定时会继承。'}</p>
    <div id="native"></div>
    <div class="section"><div class="inline between"><h3>加载 MCP</h3>
      <button class="small text" id="reset-servers">${operatorMode ? '使用预设' : '继承上层'}</button></div>
      <p class="hint">连接来自当前项目。展开服务可逐一选取工具。</p>
      <div id="servers"></div></div>`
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
      grid.innerHTML = all.map((k) => check(k, k, active.includes(k), !options.includes(k))).join('')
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
    if (!available.length)
      servers.innerHTML =
        '<p class="info">没有可选服务。请检查全局权限和项目的 .mcp.json 或 .agents/mcp_config.json。</p>'
    for (const name of available) {
      const line = document.createElement('div')
      line.className = 'server'
      const local = operator.servers.includes(name)
      line.innerHTML = `<div class="inline between">${check(name, name, active.includes(name))}
        ${local ? button('', '选择工具', 'chevronDown', 'small') : '<small>其他项目</small>'}</div>
        <div class="hint"></div><div class="tools-area" hidden></div>`
      servers.append(line)
      const box = line.querySelector('input'),
        open = line.querySelector('button'),
        area = line.querySelector('.tools-area')
      const update = () => {
        if (open) open.disabled = !box.checked
        if (!box.checked) area.hidden = true
        const list = value.mcp_tools[name]
        line.querySelector('.hint').textContent = !box.checked
          ? '未加载'
          : list
            ? list.length
              ? '允许 ' + list.join('、')
              : '已关闭全部工具'
            : '继承可用工具'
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
            return
          }
          area.hidden = false
          area.textContent = '加载工具中…'
          let list
          try {
            list = (await post('operator/tools', { server: name })).tools
          } catch (e) {
            area.hidden = true
            throw e
          }
          const allowed = intersect(list, global.mcp_tools[name], role.mcp_tools[name]).filter(
            (t) => !(preset?.deny_write && name === 'myai_tools' && readOnly.includes(t)),
          )
          area.innerHTML =
            '<div class="inline"><button class="small text" data-reset>继承</button><button class="small text" data-clear>全部关闭</button></div><div class="checkgrid"></div>'
          const tools = area.querySelector('.checkgrid')
          const paint = () => {
            const checkedTools = intersect(allowed, value.mcp_tools[name])
            tools.innerHTML =
              list.map((t) => check(t, t, checkedTools.includes(t), !allowed.includes(t))).join('') ||
              '<small>服务没有工具</small>'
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
