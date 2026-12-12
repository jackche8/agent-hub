import { $, button, call, engines, esc, logo, notice, option, post, title } from './shared.js'
import { addProject } from './projects.js'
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
    el.innerHTML = option('', '后端默认', selected) + ids.map((id) => option(id, id, selected)).join('')
  } catch (e) {
    if (el.pending !== request) return
    el.innerHTML = option('', '后端默认') + (selected ? option(selected, selected, selected) : '')
    if (el.isConnected) notice(e.message, true)
  }
}
export function drawers(state, reload) {
  const dialog = $('#drawer'),
    panel = $('#panel')
  let save,
    presets = []
  function open(heading, html, actions = '', onSave = null) {
    $('#heading').textContent = heading
    panel.innerHTML = html
    panel.scrollTop = 0
    $('#actions').innerHTML = actions
    $('#problem').hidden = true
    document.body.classList.remove('open')
    if (!dialog.open) dialog.showModal()
    save = onSave
  }
  const dismiss = () => dialog.close()
  const getPresets = async () => {
    presets = (await call('hub/preset_list')).presets
  }
  const byId = (id) => presets.find((p) => p.preset_id === id)
  async function settings() {
    state.operator = await post('operator/settings', {})
    const data = state.operator.settings
    open(
      '全局设置',
      `<div class="fields">
      <label class="switch"><span><b>只用 MCP 工具</b><br><small>文件与命令交给项目的 myai_tools。保留网页搜索与必要交互。</small></span>
      <input type="checkbox" role="switch" aria-label="只用 MCP 工具" id="only" ${data.mcp_only ? 'checked' : ''}></label>
      <div class="info" id="warning" hidden>此项目缺少 myai_tools。开启后会阻止创建与运行 Agent，直到项目完成设置。</div>
      ${mode(data.mode, false)}${detailsHint}
      <div id="permissions"></div></div>`,
      button('dismiss', '取消') + submit('保存设置'),
      async () => {
        state.operator = await post('operator/settings', {
          settings: { mcp_only: $('#only').checked, mode: $('#mode').value, permissions: read() },
        })
        dismiss()
        await reload(undefined, true)
        notice('已更新全局设置，下一回合生效')
      },
    )
    let read = () => data.permissions
    const paint = () => {
      const only = $('#only').checked
      $('#warning').hidden = !only || state.operator.servers.includes('myai_tools')
      read = permissionEditor($('#permissions'), state.operator, read(), { operatorMode: true, only })
    }
    $('#only').onchange = paint
    paint()
  }
  async function list() {
    open('角色预设', '正在获取预设…')
    await getPresets()
    const rows = presets
      .map((p) => {
        const id = `data-id="${p.preset_id}"`
        return `<div class="preset"><h3>${esc(p.name)}<span class="tag">${p.source === 'claude' ? 'Claude Code' : '自定义'}</span></h3>
      <p>${esc(p.description || '没有描述')}</p>${p.note ? `<p class="info">${esc(p.note)}</p>` : ''}
      <div class="inline">${button('create', '使用预设', 'plus', 'line small', id)}
        ${button('edit', '编辑', 'edit', 'small', id)}${button('remove', '删除', 'trash', 'small danger', id)}</div></div>`
      })
      .join('')
    open(
      '角色预设',
      `<div class="inline between">${button('import', '导入 Claude Code', 'upload', 'line small')}${button('edit', '添加预设', 'plus', 'primary small')}</div>
      <p class="hint" style="margin:13px 0">再次导入会同步同名 Claude 预设，保留自定义预设与已选模型。</p>
      ${rows || '<p class="info">当前没有预设。你可以添加角色或导入 Claude Code 的全局子代理。</p>'}`,
    )
  }
  async function edit({ id }) {
    const p = byId(id) || {}
    open(
      id ? '编辑预设' : '添加预设',
      `<div class="fields">
      ${field('预设名称', input('name', p.name, '例如：代码审查'))}
      ${field('描述', area('description', p.description, 2))}
      ${field('系统提示词', area('prompt', p.system_prompt, 6))}
      <small>共用预设最多 64,000 字符。创建 AGY 时另限 24,000 UTF-8 字节。</small>
      <div class="pair">${mode(p.mode)}${effort(p.effort)}</div>
      <div class="pair">${engines.map((b) => field(title(b) + ' 模型', `<select id="model-${b}"></select>`)).join('')}</div>
      ${p.note ? `<div class="info">${esc(p.note)}</div>` : ''}
      <div id="permissions"></div></div>`,
      button('presets', '返回') + submit('保存预设'),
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
        await call(id ? 'hub/preset_update' : 'hub/preset_create', 'codex', {
          profile,
          ...(id ? { preset_id: id } : {}),
        })
        await list()
      },
    )
    const read = permissionEditor($('#permissions'), state.operator, p.permissions, {
      preset: { deny_write: p.deny_write },
    })
    await Promise.all(engines.map((b) => loadModel(b, p.models?.[b], '#model-' + b)))
  }
  async function create({ id, engine = 'agy' }) {
    await getPresets()
    state.operator = await post('operator/settings', {})
    const p = byId(id)
    open(
      '创建 Agent',
      `<div class="fields">
      ${field('角色预设', `<select id="preset">${option('', '不应用预设', id)}${presets.map((p) => option(p.preset_id, p.name, id)).join('')}</select>`)}
      <div class="pair">${field('后端', `<select id="backend">${engines.map((b) => option(b, title(b), engine)).join('')}</select>`)}
      ${field('模型', '<select id="model"></select>')}</div>
      ${field('Agent 名称', input('name', p?.name || '', '留空使用后端名称'))}
      <div class="pair">${mode(p?.mode)}<div id="effortField">${effort(p?.effort)}</div></div>
      ${field('系统提示词', area('prompt', p?.system_prompt))}
      <div id="note" class="info" hidden></div>
      <div id="permissions"></div></div>`,
      button('dismiss', '取消') + submit('创建并打开'),
      async () => {
        const backend = $('#backend').value
        const data = {
          name: $('#name').value || null,
          preset_id: $('#preset').value || null,
          model: $('#model').value || null,
          system_prompt: $('#prompt').value,
          mode: $('#mode').value || null,
          effort: $('#effort').value || null,
          permissions: read(),
        }
        const a = await call('agent/create', backend, data)
        dismiss()
        $('#filter').value = ''
        await reload(a.agent_id, true)
        $('#draft').focus()
      },
    )
    let read
    const sync = (reset) => {
      const role = byId($('#preset').value)
      const b = $('#backend').value
      if (reset) {
        $('#name').value = role?.name || ''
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
    const info = await call('agent/get', a.backend, { agent_id: a.agent_id })
    const effective = info.effective
    const servers = effective.mcp_servers
      .map((n) => {
        const tools = effective.mcp_tools[n]
        const denied = effective.disabled_tools[n]
        return `<div class="server"><b>${esc(n)}</b><p class="hint">${esc(tools?.join('、') || '全部可用工具')}</p>${denied ? `<p class="hint">已禁止 ${esc(denied.join('、'))}</p>` : ''}</div>`
      })
      .join('')
    open(
      'Agent 详情',
      `<div class="fields"><div class="inline">${logo(a.backend)}<b>${esc(a.name)}</b></div>
      <p>${title(a.backend)} · ${esc(a.model || '后端默认模型')} · ${modesLabel[effective.mode]}提示</p>
      <div class="info">当前生效的内置工具<br>${esc(effective.builtins.join('、') || '全部关闭')}</div>
      <div><h3>已加载 MCP</h3>${servers || '<small>没有已加载的服务</small>'}</div>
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
      preset: info.profile,
    })
    save = async () => {
      await call('mcp/restrict', a.backend, { agent_id: a.agent_id, permissions: read() })
      await details()
    }
  }
  return {
    dismiss,
    addProject: ({ name = '', paths = [] } = {}) => {
      const hint = name
        ? '浏览器只提供了文件夹名「' + name + '」，请确认本机路径。'
        : '使用已有的本机文件夹。项目数据保存在 Agent Hub，原目录保持不变。'
      open(
        '添加项目',
        `<div class="fields">
        <p class="info">${esc(hint)}</p>
        ${field('文件夹路径', `<input id="projectPath" list="paths" placeholder="/data/projects/example" value="${esc(paths.length === 1 ? paths[0] : '')}">`)}
        <datalist id="paths">${paths.map((p) => option(p, p)).join('')}</datalist>
        ${button('pickProject', '选择本机文件夹', 'folder', 'line')}
        <p class="hint">添加后，可以在这个项目中创建 AGY 或 Codex 子代理。MYAI 的项目登记和 MCP 配置需单独完成。</p>
      </div>`,
        button('dismiss', '取消') + submit('添加并打开'),
        () => addProject($('#projectPath').value),
      )
      $('#projectPath').focus()
      $('#projectPath').onkeydown = (e) => {
        if (e.key === 'Enter') $('#actions .primary').click()
      }
    },
    pickProject: async () => {
      const result = await post('operator/project_pick', {})
      if (result.path && $('#projectPath')) $('#projectPath').value = result.path
    },
    settings,
    presets: list,
    create,
    edit,
    details,
    submit: () => save(),
    restrict: () => save(),
    import: async () => {
      const result = await call('hub/preset_import')
      await list()
      panel.insertAdjacentHTML(
        'afterbegin',
        `<p class="info">已同步 ${result.presets.length} 个预设，保留 ${result.skipped.length} 个同名自定义预设。</p>`,
      )
    },
    remove: async ({ id }) => {
      if (!confirm('删除预设「' + byId(id).name + '」？已创建的 Agent 会保留。')) return
      await call('hub/preset_delete', 'agy', { preset_id: id })
      await list()
    },
    compact: async () => {
      await call('session/compact', state.current.backend, {
        agent_id: state.current.agent_id,
        wait: false,
      })
      dismiss()
      await reload()
    },
    closeAgent: async () => {
      await call('agent/close', state.current.backend, { agent_id: state.current.agent_id })
      dismiss()
      await reload()
    },
  }
}
