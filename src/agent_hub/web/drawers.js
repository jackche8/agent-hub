import {
  $,
  button,
  call,
  dropped,
  engines,
  esc,
  icon,
  logo,
  notice,
  option,
  post,
  title,
} from './shared.js'
import { empty, permissionEditor } from './permissions.js'

const field = (label, html) => `<label class="field">${label}${html}</label>`
const input = (id, value = '', placeholder = '') =>
  `<input id="${id}" value="${esc(value)}" placeholder="${esc(placeholder)}">`
const area = (id, value = '', rows = 4) =>
  `<textarea id="${id}" rows="${rows}">${esc(value)}</textarea>`
const submit = (text) => button('submit', text, '', 'primary')
const mode = (selected, inherit = true) =>
  field(
    '提示模式',
    `<select id="mode">
  ${inherit ? option('', '继承全局', selected) : ''}${option('append', '追加提示', selected)}${option('replace', '替换提示', selected)}</select>`,
  )
const effort = (selected) =>
  field(
    'Codex 推理强度',
    `<select id="effort">${['', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'].map((e) => option(e, e || '模型默认', selected)).join('')}</select>`,
  )
const detailsHint =
  '<p class="hint">追加会保留原生提示，替换会改用自定义角色提示。后端的安全规则仍然生效。</p>'
const modesLabel = { replace: '替换', append: '追加' }
const roleTitle = (p) => (p.scope === 'global' ? `${p.label} · ${p.name}` : p.name)
const importRoles = (key) => post('operator/preset_import', {}, key)
const modelCache = {}
async function loadModel(backend, selected, target) {
  const el = $(target)
  const request = Symbol()
  el.pending = request
  el.innerHTML = option(selected || '', '加载模型…')
  try {
    const data = modelCache[backend] ?? (await call('hub/models', backend))
    modelCache[backend] = data
    if (!el.isConnected || el.pending !== request) return
    const ids = data.models.map((m) => m.id)
    if (selected && !ids.includes(selected)) ids.unshift(selected)
    el.innerHTML =
      option('', '后端默认', selected) + ids.map((id) => option(id, id, selected)).join('')
  } catch (e) {
    if (el.pending !== request) return
    el.innerHTML = option('', '后端默认') + (selected ? option(selected, selected, selected) : '')
    if (el.isConnected) notice(e.message, true)
  }
}
// hooks come from the page: it owns routing, project switching and the selection.
export function drawers(
  state,
  { reload, go, addAndOpen, created, closed, rail, token, fresh, readSettings, saveSettings },
) {
  const dialog = $('#drawer'),
    panel = $('#panel')
  // A click on the backdrop closes the drawer. The drawer fills its box, so only the backdrop
  // targets the dialog itself; a drag that starts inside (selecting text) does not count.
  let downOnBackdrop = false
  dialog.addEventListener('pointerdown', (e) => (downOnBackdrop = e.target === dialog))
  dialog.addEventListener('click', (e) => {
    if (downOnBackdrop && e.target === dialog) dialog.close()
  })
  let save,
    presets = [],
    shown = null, // The newest view: the only one that may open, act or take a reply.
    view = null // The view whose content is on screen.
  const moved = '项目已切换，请重新打开这个窗口',
    switched = 'Agent 已切换，请重新打开详情'
  // Every view is a new instance: each list, edit form, create form, settings, details and
  // add-project page. It keeps the project, navigation and (for details) agent it started
  // with, and replaces the view before it, so requests from that view are stale.
  const enter = (agent = null) =>
    (shown = { key: state.key, at: token(), agent, opened: dialog.open })
  // A view stays current while it is the newest, the user has not closed the drawer, and its
  // project, navigation and agent still hold.
  const current = (t) =>
    !!t &&
    t === shown &&
    (!t.opened || dialog.open) &&
    fresh(t.key, t.at) &&
    (!t.agent || state.current?.agent_id === t.agent.agent_id)
  // Before a request: the view on screen that outlived its project closes with a message.
  // Any other stale view is dropped silently; a committed navigation already said so.
  function stale(t, message = moved) {
    if (t && t === shown && dialog.open) {
      shown = null
      dismiss()
      throw Error(message)
    }
    throw dropped
  }
  // After a request: a reply for a view that is no longer current is dropped, success or
  // failure. It changes no shared state, opens or closes no view and starts no navigation.
  async function ask(t, request) {
    let reply
    try {
      reply = await request
    } catch (e) {
      if (current(t)) throw e
      throw dropped
    }
    if (!current(t)) throw dropped
    return reply
  }
  function open(t, heading, html, actions = '', onSave = null) {
    t.opened = true
    view = t
    $('#heading').textContent = heading
    panel.innerHTML = html
    panel.scrollTop = 0
    $('#actions').innerHTML = actions
    $('#problem').hidden = true
    rail(false, false)
    if (!dialog.open) dialog.showModal()
    save = onSave
  }
  const dismiss = () => dialog.close()
  const presetsOf = async (key) => (await call('hub/preset_list', 'agy', {}, key)).presets
  const byId = (id) => presets.find((p) => p.preset_id === id)
  const presetOptions = (id) =>
    option('', '不使用预设', id) +
    presets
      .map((p) => option(p.preset_id, roleTitle(p) + (p.scope === 'global' ? '（全局）' : ''), id))
      .join('')
  // A save replaces every setting (the server keeps no field it is not sent). Settings changed
  // elsewhere since the drawer loaded them load again instead, and nothing is saved over them.
  async function settings() {
    const t = enter()
    const base = await ask(t, readSettings(t.key, true))
    const data = base.settings
    open(
      t,
      '全局设置',
      `<div class="fields">
      <label class="switch"><span><b>只用 MCP 工具</b><br><small>文件与命令交给项目的 myai_tools。保留网页搜索与必要交互。</small></span>
      <input type="checkbox" role="switch" aria-label="只用 MCP 工具" id="only" ${data.mcp_only ? 'checked' : ''}></label>
      <div id="permissions"></div>
      ${mode(data.mode, false)}${detailsHint}</div>`,
      button('dismiss', '取消') + submit('保存设置'),
      async () => {
        if (!current(t)) stale(t)
        const now = await ask(t, readSettings(t.key, true))
        if (JSON.stringify(now.settings) !== JSON.stringify(data)) {
          await settings()
          return notice('全局设置已在别处修改，已载入最新设置，请确认后再保存', true)
        }
        const value = { mcp_only: $('#only').checked, mode: $('#mode').value, permissions: read() }
        await ask(t, saveSettings(t.key, value))
        dismiss()
        await reload(undefined, true)
        notice('已更新全局设置，下一回合生效')
      },
    )
    let read = () => data.permissions
    const paint = () => {
      const only = $('#only').checked
      read = permissionEditor($('#permissions'), base, read(), {
        operatorMode: true,
        only,
      })
    }
    $('#only').onchange = paint
    paint()
  }
  async function list() {
    const t = enter()
    open(t, '角色预设', '正在获取预设…')
    presets = await ask(t, presetsOf(t.key))
    const rows = presets
      .map((p) => {
        const id = `data-id="${esc(p.preset_id)}"`
        const tag = p.scope === 'global' ? '全局' : '本项目'
        return `<div class="preset"><h3>${esc(roleTitle(p))}<span class="tag">${tag}</span></h3>
      <p>${esc(p.description || '没有描述')}</p>${p.note ? `<p class="info">${esc(p.note)}</p>` : ''}
      <div class="inline">${button('create', '使用预设', 'plus', 'line small', id)}
        ${button('edit', '编辑', 'edit', 'small', id)}${button('remove', '删除', 'trash', 'small danger', id)}</div></div>`
      })
      .join('')
    open(
      t,
      '角色预设',
      `<div class="inline between">${button('import', '导入 Claude Code', 'upload', 'line small')}${button('edit', '添加预设', 'plus', 'primary small')}</div>
      <p class="hint" style="margin:13px 0">编码员、前端和审查员由所有项目共用。导入会保留这三个角色的模型、推理强度、提示模式和工具权限。项目自建预设不变。</p>
      ${rows || '<p class="info">当前没有预设。你可以添加角色或导入 Claude Code 的全局子代理。</p>'}`,
    )
  }
  async function edit({ id }) {
    const t = enter()
    const p = byId(id) || {}
    const shared = p.scope === 'global'
    open(
      t,
      shared ? '编辑全局预设 · ' + p.label : id ? '编辑预设' : '添加预设',
      `<div class="fields">
      ${shared ? '<p class="info">保存后，所有项目新建的 Agent 使用新配置。已建 Agent 保持不变。修改只保存在 Hub，不会回写 Claude Code。</p>' : ''}
      ${field(shared ? '角色标识' : '预设名称', input('name', p.name, '例如：代码审查'))}
      ${field('描述', area('description', p.description, 2))}
      ${field('系统提示词', area('prompt', p.system_prompt, 6))}
      <small>${shared ? '全局预设最多 24,000 UTF-8 字节。' : '项目预设最多 64,000 字符。创建 AGY 时另限 24,000 UTF-8 字节。'}</small>
      <div class="pair">${mode(p.mode)}${effort(p.effort)}</div>
      <div class="pair">${engines.map((b) => field(title(b) + ' 模型', `<select id="model-${b}"></select>`)).join('')}</div>
      ${p.note ? `<div class="info">${esc(p.note)}</div>` : ''}
      <div id="permissions"></div></div>`,
      button('presets', '返回') + submit(shared ? '保存全局预设' : '保存预设'),
      async () => {
        const models = Object.fromEntries(
          engines.map((b) => [b, $('#model-' + b).value]).filter(([, v]) => v),
        )
        const profile = {
          name: $('#name').value,
          description: $('#description').value,
          system_prompt: $('#prompt').value,
          models,
          effort: $('#effort').value || null,
          mode: $('#mode').value || null,
          permissions: read(),
        }
        const data = id ? { profile, preset_id: id } : { profile }
        if (!current(t)) stale(t)
        if (shared) await ask(t, post('operator/preset_update', data, t.key))
        else await ask(t, call(id ? 'hub/preset_update' : 'hub/preset_create', 'codex', data, t.key))
        await list()
      },
    )
    $('#name').readOnly = shared
    const read = permissionEditor($('#permissions'), state.operator, p.permissions, {
      shared,
      preset: { deny_write: p.deny_write, permissions: p.permission_limit },
    })
    await Promise.all(engines.map((b) => loadModel(b, p.models?.[b], '#model-' + b)))
  }
  async function create({ id, project }) {
    if (project && project !== state.key && !(await go(project))) return
    // The drawer belongs to this project and navigation. It never creates elsewhere.
    const t = enter()
    const [operator, roles] = await ask(t, Promise.all([readSettings(t.key, true), presetsOf(t.key)]))
    presets = roles
    const p = byId(id)
    const backend = () => $('#backend input:checked').value
    open(
      t,
      '新建子代理 · ' + operator.project,
      `<div class="fields">
      <div id="backend" class="pair" role="radiogroup" aria-label="后端">
        ${engines.map((b, i) => `<label class="engine-choice">${logo(b)}${title(b)}<input type="radio" name="engine" aria-label="${title(b)}" value="${b}" ${i ? '' : 'checked'}></label>`).join('')}
      </div>
      <div><div class="inline between"><label class="field" for="preset">角色预设</label>
        ${presets.length ? '' : button('importForCreate', '导入 Claude Code', 'upload', 'small text')}</div>
        <select id="preset">${presetOptions(id)}</select></div>
      <div class="pair">${field('子代理名称', input('name', p?.label || '', '默认使用后端名称'))}
        ${field('模型', '<select id="model"></select>')}</div>
      <details class="instructions"><summary>系统提示词与推理设置</summary>
      <div class="fields">
      <div class="pair">${mode(p?.mode)}<div id="effortField">${effort(p?.effort)}</div></div>
      ${field('系统提示词', area('prompt', p?.system_prompt, 6))}
      </div></details>
      <div id="note" class="info" hidden></div>
      <div id="permissions"></div></div>`,
      button('dismiss', '取消') + submit('创建并打开'),
      async () => {
        const role = byId($('#preset').value)
        const override = (key, value) => ($(key).value === value ? null : $(key).value)
        const data = {
          name: $('#name').value || null,
          preset_id: $('#preset').value || null,
          model: override('#model', role?.models[backend()]) || null,
          system_prompt: override('#prompt', role?.system_prompt),
          mode: override('#mode', role?.mode) || null,
          effort: override('#effort', role?.effort) || null,
          permissions: read(),
        }
        if (!current(t)) stale(t)
        const a = await ask(t, call('agent/create', backend(), data, t.key))
        dismiss()
        await created(t.key, a.agent_id)
        $('#draft').focus()
      },
    )
    let read
    const sync = (reset) => {
      const role = byId($('#preset').value)
      const b = backend()
      if (reset) {
        $('#name').value = role?.label || ''
        $('#prompt').value = role?.system_prompt || ''
        $('#effort').value = role?.effort || ''
        $('#mode').value = role?.mode || ''
      }
      $('#effortField').hidden = b !== 'codex'
      $('#note').hidden = !role?.note
      $('#note').textContent = role?.note || ''
      read = permissionEditor($('#permissions'), state.operator, reset ? empty() : read?.(), {
        preset: role,
        backend: b,
      })
      return loadModel(b, role?.models[b], '#model')
    }
    $('#preset').onchange = () => sync(true)
    $('#backend').onchange = () => sync(false)
    await sync(false)
  }
  async function details() {
    const a = state.current
    if (!a) return
    // The selection may change while details load. A stale answer never opens the drawer.
    const t = enter(a)
    const info = await ask(t, call('agent/get', a.backend, { agent_id: a.agent_id }, t.key))
    const effective = info.effective
    // A conflict blocks the run, so the configured servers are not loaded.
    const conflict = info.conflict || effective.conflict
    const servers = effective.mcp_servers
      .map((n) => {
        const tools = effective.mcp_tools[n]
        const denied = effective.disabled_tools[n]
        return `<div class="server"><b>${esc(n)}</b><p class="hint">${esc(tools?.join('、') || '全部可用工具')}</p>${denied ? `<p class="hint">已禁止 ${esc(denied.join('、'))}</p>` : ''}</div>`
      })
      .join('')
    open(
      t,
      'Agent 详情',
      `<div class="fields"><div class="inline">${logo(a.backend)}<b>${esc(a.name)}</b></div>
      <p>${title(a.backend)} · ${esc(a.model || '后端默认模型')} · ${modesLabel[effective.mode]}提示</p>
      <div class="info">当前生效的内置工具<br>${esc(effective.builtins.join('、') || '全部关闭')}</div>
      ${conflict ? `<div class="conflict-box" role="alert">${icon('alert')}<div><b>配置冲突，Agent 暂时无法运行</b><p>${esc(conflict.message)}</p><small>${esc(conflict.code || '')}</small></div></div>` : ''}
      <div><h3>${conflict ? 'MCP 服务（冲突解决前不会启动）' : 'MCP 服务'}</h3>${servers || '<small>没有配置 MCP 服务</small>'}</div>
      <details><summary>系统提示词</summary><p style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(info.profile.system_prompt || '使用默认提示')}</p></details>
      <details><summary>进一步缩小工具权限</summary><div id="permissions" class="section"></div>
      <p class="hint">此 Agent 只能缩小权限。如需较宽权限，请重新创建。</p>
      ${button('restrict', '应用限制', 'lock', 'line small')}</details>
      </div>`,
      button('compact', '压缩会话', 'history', 'line') +
        button('closeAgent', '关闭 Agent', '', 'danger'),
    )
    const read = permissionEditor($('#permissions'), state.operator, empty(), {
      backend: a.backend,
      preset: { ...info.profile, deny_write: info.deny_write },
    })
    save = async () => {
      if (!current(t)) stale(t, switched)
      await ask(t, call('mcp/restrict', a.backend, { agent_id: a.agent_id, permissions: read() }, t.key))
      await details()
    }
  }
  return {
    dismiss,
    addProject: ({ name = '', paths = [] } = {}) => {
      const t = enter()
      const hint = name
        ? '浏览器只提供了文件夹名「' + name + '」，请确认本机路径。'
        : '使用已有的本机文件夹。项目数据保存在 Agent Hub，原目录保持不变。'
      open(
        t,
        '添加项目',
        `<div class="fields">
        <p class="info">${esc(hint)}</p>
        ${field('文件夹路径', `<input id="projectPath" list="paths" placeholder="/data/projects/example" value="${esc(paths.length === 1 ? paths[0] : '')}">`)}
        <datalist id="paths">${paths.map((p) => option(p, p)).join('')}</datalist>
        ${button('pickProject', '选择本机文件夹', 'folder', 'line')}
        <p class="hint">添加后，可以在这个项目中创建 AGY 或 Codex 子代理。MYAI 的项目登记和 MCP 配置需单独完成。</p>
      </div>`,
        button('dismiss', '取消') + submit('添加并打开'),
        async () => {
          if (!current(t)) stale(t)
          await addAndOpen($('#projectPath').value, (request) => ask(t, request))
        },
      )
      $('#projectPath').focus()
      $('#projectPath').onkeydown = (e) => {
        if (e.key === 'Enter') $('#actions .primary').click()
      }
    },
    pickProject: async () => {
      const t = view
      if (!current(t)) stale(t)
      const result = await ask(t, post('operator/project_pick', {}))
      if (result.path) $('#projectPath').value = result.path
    },
    settings,
    presets: () => list(),
    create,
    edit,
    details,
    submit: () => save(),
    restrict: () => save(),
    importForCreate: async () => {
      const t = view
      if (!current(t)) stale(t)
      const control = $('[data-action="importForCreate"]')
      await ask(t, importRoles(t.key))
      presets = await ask(t, presetsOf(t.key))
      if (!presets.length) throw Error('未找到 Claude Code 角色，请检查全局 agents 目录。')
      $('#preset').innerHTML = presetOptions()
      control.replaceWith(`已导入 ${presets.length} 个预设`)
      $('#preset').focus()
    },
    import: async () => {
      const t = view
      if (!current(t)) stale(t)
      if (
        presets.some((p) => p.scope === 'global') &&
        !confirm('用 Claude Code 的描述与系统提示词更新全局预设？所有项目都会同步，已建 Agent 不变。')
      ) return
      const result = await ask(t, importRoles(t.key))
      await list()
      panel.insertAdjacentHTML(
        'afterbegin',
        `<p class="info">已同步 ${result.presets.length} 个预设，保留 ${result.skipped.length} 个同名自定义预设。</p>`,
      )
    },
    remove: async ({ id }) => {
      const t = view
      if (!current(t)) stale(t)
      const p = byId(id)
      const shared = p.scope === 'global'
      const target = shared ? '从所有项目删除全局预设' : '删除本项目预设'
      if (!confirm(`${target}「${p.label}」？已创建的 Agent 会保留。`)) return
      if (shared) await ask(t, post('operator/preset_delete', { preset_id: id }, t.key))
      else await ask(t, call('hub/preset_delete', 'agy', { preset_id: id }, t.key))
      await list()
    },
    compact: async () => {
      const t = view
      if (!current(t)) stale(t, switched)
      const { key, agent } = t
      await ask(t, call('session/compact', agent.backend, { agent_id: agent.agent_id, wait: false }, key))
      dismiss()
      await reload()
    },
    closeAgent: async () => {
      const t = view
      if (!current(t)) stale(t, switched)
      const { key, agent } = t
      await ask(t, call('agent/close', agent.backend, { agent_id: agent.agent_id }, key))
      dismiss()
      notice(`已关闭「${agent.name}」`)
      await closed(key)
    },
  }
}
