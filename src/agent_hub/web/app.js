import {
  $,
  button,
  call,
  engines,
  esc,
  guarded,
  icon,
  logo,
  notice,
  option,
  post,
  projectKey,
  time,
  title,
} from './shared.js'
import { installDrop } from './projects.js'
import { drawers } from './drawers.js'

document
  .querySelectorAll('[data-icon]')
  .forEach((el) => el.insertAdjacentHTML('afterbegin', icon(el.dataset.icon)))
const labels = {
  idle: '待命',
  running: '运行中',
  rewinding: '回退中',
  closed: '已关闭',
  cancelled: '已取消',
  error: '失败',
  completed: '完成',
  failed: '失败',
}
const state = {
  agents: [],
  projects: [],
  current: null,
  operator: null,
  session: null,
  turns: [],
  drafts: new Map(),
  usage: {},
  stamp: null,
}
let seq = 0,
  polling = false,
  refreshing = false,
  lastRefresh = 0
const current = () => state.current
const byId = (id) => state.agents.find((a) => a.agent_id === id)
const invoke = (path, params = {}) =>
  call(path, current().backend, { agent_id: current().agent_id, ...params })
const draft = $('#draft')
const thread = $('#thread')
function saveDraft() {
  if (state.session) state.drafts.set(state.session, draft.value)
}
function setDraft(text) {
  draft.value = text
  draft.style.height = 'auto'
  draft.style.height = Math.min(draft.scrollHeight + 4, window.innerHeight * 0.3) + 'px'
  saveDraft()
}
function status(a) {
  return `<span class="dot ${a.status}" title="${labels[a.status]}"></span>`
}
function createButton(p) {
  return button(
    'create',
    '',
    'plus',
    'icon text create-child',
    `data-project="${p.key}" aria-label="在 ${esc(p.name)} 新建子代理" title="新建子代理"`,
  )
}
function renderProjects() {
  const filter = $('#filter').value.trim().toLowerCase()
  const selected = state.projects.find((p) => p.key === state.key)
  $('#projectCount').textContent = state.projects.length
  $('#folderName').title = selected?.folder || ''
  $('#folderName').innerHTML =
    icon('folder') + '<span class="ellipsis">' + esc(selected?.name || '项目已移除') + '</span>'
  const others = state.projects.filter(
    (p) => p.key !== state.key && [p.folder, p.name].join(' ').toLowerCase().includes(filter),
  )
  $('#projects').innerHTML = others
    .map(
      (p) =>
        `<div class="project-node"><a class="project-row" data-project="${p.key}" href="?project=${p.key}" title="${esc(p.folder)}">${icon('chevronRight')}${icon('folder')}<span class="ellipsis">${esc(p.name)}</span></a>${createButton(p)}</div>`,
    )
    .join('')
  const matches = state.agents.some((a) =>
    [a.name, a.model, a.backend].join(' ').toLowerCase().includes(filter),
  )
  $('#activeProject').hidden = !!(
    filter &&
    !matches &&
    !selected?.name.toLowerCase().includes(filter)
  )
  if ($('#activeProject').hidden && !others.length)
    $('#projects').innerHTML = '<p class="info">没有符合的项目或 Agent</p>'
}
function renderList() {
  renderProjects()
  const search = $('#filter').value.toLowerCase().trim()
  const filter = state.projects
    .find((p) => p.key === state.key)
    ?.name.toLowerCase()
    .includes(search)
    ? ''
    : search
  $('#agents').innerHTML = engines
    .map((b) => {
      const list = state.agents.filter(
        (a) => a.backend === b && [a.name, a.model, b].join(' ').toLowerCase().includes(filter),
      )
      if (!list.length) return ''
      return (
        `<div class="group"><span>${title(b)}</span><span>${list.length}</span></div>` +
        list
          .map((a) =>
            button(
              'select',
              '',
              '',
              'agent ' + (a.agent_id === current()?.agent_id ? 'active' : ''),
              `data-id="${a.agent_id}"`,
            ).replace(
              '</button>',
              `${logo(b)}<span class="detail"><b>${esc(a.name)}</b><small>${esc(a.model || '默认模型')} · ${labels[a.status]}</small></span>${status(a)}</button>`,
            ),
          )
          .join('')
      )
    })
    .join('')
}
function header(sessions) {
  const a = current(),
    running = a.status === 'running'
  $('#chatbar').innerHTML = `<div class="identity">${logo(a.backend)}<div>
    <h2>${esc(a.name)}</h2><div class="subtitle">${status(a)}${labels[a.status]} · ${title(a.backend)}<span class="ellipsis">${esc(a.model || '默认模型')}</span></div>
    </div></div><div class="inline">
    <select id="session" aria-label="选择会话" ${running ? 'disabled' : ''}>${sessions.items.map((s) => option(s.session_id, s.title === 'New session' ? '新会话' : s.title, state.session)).join('')}</select>
    ${button('newSession', '', 'plus', 'line icon', 'aria-label="新建会话" title="新建会话"')}
    ${button('details', '', 'sliders', 'line icon', 'aria-label="Agent 详情" title="Agent 详情"')}</div>`
  $('#session').onchange = () => guarded(() => changeSession($('#session').value))
  const send = $('#send')
  send.setAttribute('aria-label', running ? '停止运行' : '发送消息')
  send.innerHTML = icon(running ? 'stop' : 'arrowUp')
  send.dataset.action = running ? 'stop' : 'send'
  $('#policy').innerHTML = button(
    'details',
    state.operator?.settings.mcp_only ? '只用 MCP 工具' : '工具权限',
    'wrench',
  )
}
function renderTurns(items) {
  if (!items.length) {
    thread.innerHTML = `<div class="blank-chat">${logo(current().backend)}<h2>${esc(current().name)}</h2>
    <p class="muted">输入第一条消息，开始这段会话。</p></div>`
    return
  }
  const opened = new Set([...thread.querySelectorAll('details[open]')].map((e) => e.dataset.key))
  thread.innerHTML = items
    .map((m) => {
      const tools = (m.trace || [])
        .map((t, i) => {
          const key = m.turn_id + '-' + i
          const bad = ['error', 'failed'].includes(t.status)
          return `<details data-key="${key}" ${opened.has(key) ? 'open' : ''}><summary class="tool-title">
        ${icon('wrench')}<span>${esc([t.server, t.tool].filter(Boolean).join(' · '))}</span>
        <small class="${bad ? 'error' : ''}">${esc(labels[t.status] || t.status)}</small>${icon('chevronDown')}
        </summary><pre>${esc([t.arguments, t.output].filter(Boolean).join('\n\n') || '没有额外输出')}</pre></details>`
        })
        .join('')
      const user =
        m.action === 'send'
          ? `<article class="message user"><div class="titleline">你<small>${time(m.created_at)}</small>
      ${button('rollback', '回退', 'history', '', `data-id="${m.turn_id}"`)}</div><p>${esc(m.prompt)}</p></article>`
          : ''
      return (
        user +
        `<article class="message"><div class="titleline">${logo(current().backend)}${esc(current().name)}
      <small>${m.action === 'compact' ? '压缩会话 · ' : ''}${esc(labels[m.status])}</small>
      ${m.answer ? button('copy', '复制', 'copy', '', `data-id="${m.turn_id}"`) : ''}</div>
      ${tools ? `<div class="tools">${tools}</div>` : ''}
      <p class="${m.error ? 'error' : ''}">${esc(m.error?.message || m.answer || (m.status === 'running' ? '正在处理…' : ''))}</p></article>`
      )
    })
    .join('')
}
async function reload(id = current()?.agent_id, force = false) {
  const request = ++seq
  const results = await Promise.all(engines.map((b) => call('agent/list', b)))
  if (request !== seq) return
  state.agents = results.flatMap((r) => r.agents)
  const a = byId(id) || state.agents[0]
  const changed = current()?.agent_id !== a?.agent_id
  if (changed) saveDraft()
  state.current = a
  renderList()
  $('#loading').hidden = true
  $('#empty').hidden = !!a
  $('#chat').hidden = !a
  if (!a) {
    state.session = null
    return
  }
  if (changed) {
    thread.innerHTML = '<p class="muted">加载对话…</p>'
    $('#chatbar').innerHTML = ''
  }
  const [sessions, history] = await Promise.all([
    invoke('session/list'),
    invoke('agent/messages', { session_id: a.active_session_id, limit: 10000 }),
  ])
  if (request !== seq) return
  if (sessions.active_session_id !== history.session_id) return reload(a.agent_id, true)
  const switching = state.session !== history.session_id
  if (switching) {
    saveDraft()
    state.session = history.session_id
    setDraft(state.drafts.get(state.session) || '')
  }
  const stamp = JSON.stringify([
    a.status,
    sessions,
    history.items.at(-1)?.turn_id,
    history.items.at(-1)?.status,
  ])
  if (force || switching || stamp !== state.stamp) {
    const bottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 120
    state.stamp = stamp
    state.turns = history.items
    header(sessions)
    renderTurns(history.items)
    if (bottom || force || switching) thread.scrollTop = thread.scrollHeight
  }
}
async function changeSession(session_id) {
  if (session_id) await invoke('session/switch', { session_id })
  else await invoke('session/create')
  await reload(undefined, true)
}
async function rollback({ id }) {
  const session = state.session
  const result = await invoke('session/rollback', { turn_id: id })
  state.drafts.set(session, result.draft)
  if (session === state.session) {
    setDraft(result.draft)
    await reload(undefined, true)
    draft.focus()
    notice('已回到这条消息之前。已运行的文件操作会保留。')
  }
}
async function send() {
  const prompt = draft.value
  if (!prompt.trim() || !current() || current().status === 'running') return
  const session = state.session
  await invoke('agent/send', { prompt, wait: false })
  if (session === state.session && draft.value === prompt) setDraft('')
  await reload(undefined, true)
}
function renderUsage() {
  $('#usage').innerHTML = engines
    .map((b) => {
      const u = state.usage[b],
        name = title(b)
      if (!u) return `<p class="muted">${name} · 更新中…</p>`
      if (u.error)
        return `<div class="window"><b>${name}</b> · ${time(u.at)} 更新失败<div class="error">${esc(u.error)}</div></div>`
      const windows = u.buckets.flatMap((group) =>
        group.windows.map((w) => ({ ...w, name: group.name })),
      )
      const remaining = Math.min(...windows.map((w) => w.remaining_pct))
      const rows = windows
        .map((w) => {
          const reset =
            typeof w.resets_at === 'number'
              ? new Date(w.resets_at * 1000).toLocaleString()
              : w.resets_at
          const duration =
            w.duration_minutes === 10080
              ? '每周'
              : w.duration_minutes
                ? w.duration_minutes / 60 + ' 小时'
                : '当前周期'
          return `<div class="window">${esc(w.name)} · ${duration}<br>已用 ${100 - w.remaining_pct}% · 剩余 ${w.remaining_pct}%<br><small>${esc(reset)}</small></div>`
        })
        .join('')
      return `<details><summary><div class="quota-label">${name}<span>最低剩余 ${remaining}% ${icon('chevronDown')}</span></div>
      <span class="bar"><i style="width:${remaining}%"></i></span><small>上次更新 ${time(u.updated_at * 1000)}</small></summary>${rows}</details>`
    })
    .join('')
}
async function refresh() {
  if (refreshing) return
  refreshing = true
  lastRefresh = Date.now()
  state.usage = {}
  renderUsage()
  await Promise.all(
    engines.map(async (b) => {
      try {
        state.usage[b] = await call('hub/usage', b)
      } catch (e) {
        state.usage[b] = { error: e.message, at: Date.now() }
      }
      renderUsage()
    }),
  )
  refreshing = false
}
async function init() {
  const registry = await post('operator/projects', {})
  state.key = projectKey || registry.default
  state.projects = registry.projects
  renderProjects()
  const saved = sessionStorage.getItem('agent-hub:' + state.key)
  if (saved) state.drafts = new Map(JSON.parse(saved))
  state.operator = await post('operator/settings', {})
  $('#project').innerHTML = icon('folder') + esc(state.operator.project)
  document.title = state.operator.project + ' · Agent Hub'
  refresh()
  await reload(sessionStorage.getItem('last-agent:' + state.key), true)
  const project = state.projects.find((p) => p.key === state.key)
  if (project && !$('#activeProject .create-child'))
    $('#activeProject').insertAdjacentHTML('beforeend', createButton(project))
  if (location.hash === '#new-agent') {
    history.replaceState(null, '', location.pathname + location.search)
    await guarded(() => actions.create({}))
  }
}
const actions = {
  ...drawers(state, reload),
  refresh,
  rollback,
  send,
  menu: () => document.body.classList.toggle('open'),
  select: ({ id }) => {
    document.body.classList.remove('open')
    return reload(id, true)
  },
  stop: () => invoke('agent/cancel'),
  newSession: () => changeSession(),
  retry: init,
  copy: async ({ id }) => {
    await navigator.clipboard.writeText(state.turns.find((t) => t.turn_id === id).answer)
    notice('已复制')
  },
}
installDrop(actions.addProject)
document.addEventListener('click', (e) => {
  const control = e.target.closest('[data-action]')
  if (!control) return
  const fn = actions[control.dataset.action]
  if (fn) guarded(() => fn(control.dataset), control.tagName === 'BUTTON' ? control : null)
})
$('#filter').oninput = () => {
  $('#activeProject details').open = true
  renderList()
}
draft.oninput = () => setDraft(draft.value)
draft.onkeydown = (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    if (!$('#send').disabled) guarded(send, $('#send'))
  }
}
init().catch((e) => {
  $('#loading').innerHTML =
    `<div class="error">${esc(e.message)} ${button('retry', '重试', 'refresh')}</div>`
})
window.addEventListener('pagehide', () => {
  if (!state.key) return
  saveDraft()
  sessionStorage.setItem(
    'agent-hub:' + state.key,
    JSON.stringify([...state.drafts].filter(([, v]) => v)),
  )
  if (current()) sessionStorage.setItem('last-agent:' + state.key, current().agent_id)
})
const period = 30 * 60 * 1000
setInterval(refresh, period)
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && Date.now() - lastRefresh >= period) refresh()
})
setInterval(async () => {
  if (!state.operator || polling || document.hidden || $('#drawer').open) return
  polling = true
  try {
    await reload()
  } catch (e) {
    notice(e.message, true)
  } finally {
    polling = false
  }
}, 2500)
