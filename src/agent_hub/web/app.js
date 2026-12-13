import {
  $,
  button,
  call,
  dot,
  engines,
  esc,
  guarded,
  icon,
  logo,
  notice,
  option,
  post,
  projectKey,
  setProjectKey,
  sourceOf,
  time,
  title,
} from './shared.js'
import { addProject, installDrop, projectTree } from './projects.js'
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
  key: null,
  projects: [],
  agents: [],
  current: null,
  missing: null, // { agent, turns }: the selection was closed or deleted elsewhere.
  operator: null,
  session: null,
  turns: [],
  drafts: new Map(JSON.parse(sessionStorage.getItem('agent-hub:drafts') || '[]')),
  last: new Map(),
  usage: {},
  stamp: null,
}
let tree
let seq = 0,
  polling = false,
  refreshing = false,
  lastRefresh = 0
const current = () => state.current
const invoke = (path, params = {}) =>
  call(path, current().backend, { agent_id: current().agent_id, ...params })
const draft = $('#draft')
const thread = $('#thread')
const phone = () => matchMedia('(max-width: 640px)').matches
const here = () => state.projects.find((p) => p.key === state.key) || { name: state.key, folder: '' }
const listAgents = async (key) =>
  (await Promise.all(engines.map((b) => call('agent/list', b, {}, key)))).flatMap((r) => r.agents)

function saveDraft() {
  if (state.session) state.drafts.set(state.session, draft.value)
}
function setDraft(text) {
  draft.value = text
  draft.style.height = 'auto'
  draft.style.height = Math.min(draft.scrollHeight + 2, window.innerHeight * 0.3) + 'px'
  saveDraft()
}
const menu = () =>
  `<button id="menu" class="icon mobile" data-action="menu" aria-label="项目与 Agent" title="项目与 Agent">${icon('menu')}</button>`
const place = () =>
  `<span class="proj-name" id="folderName" title="${esc(here().folder)}">${esc(here().name)}</span>`

// Right side without a live agent: empty project, nothing chosen, or a lost selection (R5).
function paint() {
  const m = state.missing
  $('#bottom').hidden = !m
  if (m) {
    const a = m.agent
    $('#chatbar').innerHTML = `${menu()}<div class="where">${place()}<span class="slash">/</span>
      <span class="who">${logo(a.backend)}<b title="${esc(a.name)}">${esc(a.name)}</b><span class="st">${dot('')}已不可用</span></span></div>`
    $('#banner').innerHTML = `<div class="banner" role="alert">${icon('alert')}<div class="grow"><b>「${esc(a.name)}」已关闭或删除</b>
      <small>已刷新 ${esc(here().name)} 的 Agent 列表。以下为最后一次加载的记录。</small></div>
      ${button('pickOther', '选择其他 Agent', '', 'line small')}${button('create', '新建', 'plus', 'primary small')}</div>`
    thread.classList.add('stale')
    renderTurns(m.turns, a)
    draft.disabled = true
    draft.placeholder = '此 Agent 已不可用'
    $('#send').disabled = true
    $('#policy').disabled = true
    return
  }
  thread.classList.remove('stale')
  $('#banner').innerHTML = ''
  $('#chatbar').innerHTML =
    `${menu()}<div class="where">${place()}<span class="md">${esc(here().folder)}</span></div>`
  const some = state.agents.length > 0
  thread.innerHTML = `<div class="center" id="empty"><div class="box">${icon('folder')}
    <h2>${some ? '选择一个 Agent' : '开始第一段对话'}</h2>
    <p class="muted">${some ? '从项目列表选择 Agent 继续对话，或新建子代理。' : '选择 AGY 或 Codex，也可以使用角色预设。'}</p>
    ${button('create', '新建子代理', 'plus', 'primary')}</div></div>`
}
function header(sessions) {
  const a = current(),
    running = a.status === 'running'
  $('#chatbar').innerHTML = `${menu()}<div class="where">${place()}<span class="slash">/</span>
    <span class="who">${logo(a.backend)}<b title="${esc(a.name)}">${esc(a.name)}</b><span class="st">${dot(a.status)}${esc(labels[a.status] || a.status)}</span></span>
    <span class="md">${title(a.backend)} · ${esc(a.model || '默认模型')}</span></div>
    <div class="tools-r"><select id="session" aria-label="选择会话" ${running ? 'disabled' : ''}>${sessions.items.map((s) => option(s.session_id, s.title === 'New session' ? '新会话' : s.title, state.session)).join('')}</select>
    ${button('newSession', '', 'plus', 'icon new', 'aria-label="新建会话" title="新建会话"')}
    ${button('details', '', 'sliders', 'icon details', 'aria-label="Agent 详情" title="Agent 详情"')}</div><span class="br"></span>`
  $('#session').onchange = () => guarded(() => changeSession($('#session').value))
  $('#banner').innerHTML = a.conflict
    ? `<div class="banner" role="alert">${icon('alert')}<div class="grow"><b>配置冲突，暂时无法运行</b><small>${esc(a.conflict.message)}</small></div>${button('details', '查看详情', '', 'line small')}</div>`
    : ''
  const send = $('#send')
  send.disabled = false
  send.setAttribute('aria-label', running ? '停止运行' : '发送消息')
  send.title = running ? '停止运行' : '发送消息'
  send.innerHTML = icon(running ? 'stop' : 'arrowUp')
  send.dataset.action = running ? 'stop' : 'send'
  const only = !!state.operator?.settings.mcp_only
  const policy = $('#policy')
  policy.disabled = false
  policy.classList.toggle('on', only)
  policy.title = only ? '工具权限：只用 MCP 工具' : '工具权限'
  policy.setAttribute('aria-label', policy.title)
  draft.disabled = false
  draft.placeholder = phone() ? '输入消息…' : '输入消息，Enter 发送，Shift + Enter 换行'
  $('#bottom').hidden = false
}
// Who sent the prompt. Older turns have no source and keep a neutral label.
function sender(m) {
  const from = sourceOf(m)
  if (from === 'mcp') return `<span class="sender mcp">${icon('plug')}MCP 调用</span>`
  if (from === 'console') return `<span class="sender console">${icon('user')}你（控制台）</span>`
  return '<span class="sender">消息</span>'
}
function renderTurns(items, a = current()) {
  if (!items.length) {
    const hint = state.missing ? '没有可显示的对话记录。' : '输入第一条消息，开始这段会话。'
    thread.innerHTML = `<div class="center"><div class="box">${logo(a.backend)}<h2>${esc(a.name)}</h2>
    <p class="muted">${hint}</p></div></div>`
    return
  }
  const opened = new Set([...thread.querySelectorAll('details[open]')].map((e) => e.dataset.key))
  const live = !state.missing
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
      const from = sourceOf(m)
      const rewind = live
        ? button('rollback', '回退', 'history', '', `data-id="${m.turn_id}" title="回到这条消息之前"`)
        : ''
      const user =
        m.action === 'send'
          ? `<div class="meta">${sender(m)}<small>${time(m.created_at)}</small>${rewind}</div>
      <p class="q user${from ? ' ' + from : ''}">${esc(m.prompt)}</p>`
          : ''
      return `<article class="turn">${user}<div class="meta">${logo(a.backend)}<b>${esc(a.name)}</b>
      <small>${m.action === 'compact' ? '压缩会话 · ' : ''}${esc(labels[m.status] || m.status)}</small>
      ${m.answer ? button('copy', '复制', 'copy', '', `data-id="${m.turn_id}"`) : ''}</div>
      ${tools ? `<div class="tools">${tools}</div>` : ''}
      <p class="a${m.error ? ' error' : ''}">${esc(m.error?.message || m.answer || (m.status === 'running' ? '正在处理…' : ''))}</p></article>`
    })
    .join('')
}
// R5: the selected agent left the list. Keep its last view and never pick another agent.
function lose(agent) {
  state.missing = { agent, turns: state.turns }
  state.current = null
  state.session = null
  state.stamp = null
  state.last.delete(state.key)
  sessionStorage.removeItem('last-agent:' + state.key)
  tree.setCurrent(state.key, null)
  paint()
}
async function reload(id = current()?.agent_id, force = false) {
  const request = ++seq
  const key = state.key
  const agents = await listAgents(key)
  if (request !== seq) return
  state.agents = agents
  tree.update(key, agents)
  if (!id) return state.missing || paint()
  const a = agents.find((agent) => agent.agent_id === id)
  if (!a) {
    const known = current()?.agent_id === id ? current() : tree.find(key, id)
    return lose(known || { agent_id: id, name: id, backend: 'agy' })
  }
  const changed = current()?.agent_id !== a.agent_id
  if (changed) {
    saveDraft()
    state.session = null
    thread.classList.remove('stale')
    thread.innerHTML = '<p class="loading-line"><span class="spin"></span>加载对话…</p>'
  }
  state.current = a
  state.missing = null
  state.last.set(key, a.agent_id)
  tree.setCurrent(key, a.agent_id)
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
    a.conflict,
    sessions,
    history.items.at(-1)?.turn_id,
    history.items.at(-1)?.status,
  ])
  if (force || switching || changed || stamp !== state.stamp) {
    const bottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 120
    state.stamp = stamp
    state.turns = history.items
    header(sessions)
    renderTurns(history.items)
    if (bottom || force || switching) thread.scrollTop = thread.scrollHeight
  }
}
// Switch projects in place. Only the address bar and the right side change.
async function go(key, push = true) {
  if (key !== state.key) {
    saveDraft()
    if (current()) sessionStorage.setItem('last-agent:' + state.key, current().agent_id)
    state.key = key
    setProjectKey(key)
    if (push) history.pushState({ project: key }, '', '?project=' + encodeURIComponent(key))
    Object.assign(state, { agents: [], current: null, missing: null, session: null, turns: [], stamp: null })
    tree.setCurrent(key, null)
    $('#bottom').hidden = true
    $('#banner').innerHTML = ''
    $('#chatbar').innerHTML = `${menu()}<div class="where">${place()}</div>`
    thread.classList.remove('stale')
    thread.innerHTML = '<p class="loading-line"><span class="spin"></span>加载项目…</p>'
    document.title = here().name + ' · Agent Hub'
  }
  const request = ++seq
  const [operator, agents] = await Promise.all([post('operator/settings', {}), listAgents(key)])
  if (request !== seq) return
  state.operator = operator
  state.agents = agents
  tree.update(key, agents)
  const want = state.last.get(key) || sessionStorage.getItem('last-agent:' + key)
  const pick = agents.find((a) => a.agent_id === want) || tree.first(key)
  if (pick) return reload(pick.agent_id, true)
  paint()
}
async function select({ id, project }) {
  document.body.classList.remove('open')
  if (project !== state.key) {
    state.last.set(project, id)
    return go(project)
  }
  return reload(id, true)
}
async function addAndOpen(path) {
  const added = await addProject(path)
  const registry = await post('operator/projects', {})
  state.projects = registry.projects
  tree.setProjects(registry.projects)
  if ($('#drawer').open) $('#drawer').close()
  await go(added.key)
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

// Quota strip: lowest 5-hour remaining per backend. A lower weekly remaining gets a flag.
const windows = (u, minutes) =>
  u.buckets.flatMap((g) => g.windows.filter((w) => w.duration_minutes === minutes))
const lowest = (list) => (list.length ? Math.min(...list.map((w) => w.remaining_pct)) : null)
const tone = (pct) => (pct == null ? '' : pct <= 0 ? 'danger' : pct < 25 ? 'warn' : '')
const pad = (n) => String(n).padStart(2, '0')
// AGY reports ISO text, Codex reports epoch seconds. Both render in local time.
const toDate = (v) => (v == null || v === '' ? null : new Date(typeof v === 'number' ? v * 1000 : v))
const day = (d) => `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
function stamp(value) {
  const d = toDate(value)
  if (!d || isNaN(d)) return value ? String(value) : ''
  return (d.toDateString() === new Date().toDateString() ? '' : day(d) + ' ') + time(d)
}
function resets(value) {
  const d = toDate(value)
  if (!d || isNaN(d)) return value ? String(value) : ''
  return `${day(d)} ${time(d)} 重置`
}
const period = (m) => (m === 10080 ? '每周' : m === 300 ? '5 小时' : m ? m / 60 + ' 小时' : '当前周期')
function usageItem(b) {
  const u = state.usage[b]
  const name = title(b)
  if (!u)
    return `<span class="qs-item"><span class="qs-label">${name}<b>…</b></span><span class="bar skel"></span></span>`
  if (u.error)
    return `<span class="qs-item is-error"><span class="qs-label">${name}<b>失败</b></span><span class="bar"><i style="width:0"></i></span></span>`
  const five = lowest(windows(u, 300))
  const week = lowest(windows(u, 10080))
  const shown = five ?? week
  const flag =
    week != null && five != null && week < five
      ? `<span class="wk" title="每周剩余 ${week}%，低于 5 小时剩余">周 ${week}%</span>`
      : ''
  return `<span class="qs-item"><span class="qs-label">${name}<b>${shown == null ? '—' : shown + '%'}</b></span>
    <span class="qs-bar"><span class="bar ${tone(shown)}"><i style="width:${shown ?? 0}%"></i></span>${flag}</span></span>`
}
function usageRows(u) {
  return u.buckets
    .map(
      (g) =>
        `<div class="qp-group">${esc(g.name)}</div>` +
        [...g.windows]
          .sort((x, y) => (x.duration_minutes || 0) - (y.duration_minutes || 0))
          .map(
            (w) =>
              `<div class="qp-row"><span>${period(w.duration_minutes)}</span><span class="bar ${tone(w.remaining_pct)}"><i style="width:${w.remaining_pct}%"></i></span><b class="${tone(w.remaining_pct)}">${w.remaining_pct}%</b><small>${esc(resets(w.resets_at))}</small></div>`,
          )
          .join(''),
    )
    .join('')
}
function usageDetail(b) {
  const u = state.usage[b]
  let meta = '更新中…',
    body = '<div class="qp-skel"></div><div class="qp-skel"></div>'
  if (u?.error) {
    meta = time(u.at) + ' 更新失败'
    body = `<div class="qp-error" role="alert">${icon('alert')}<div class="grow">更新失败<small>${esc(u.error)}</small></div>${button('refresh', '重试', 'refresh', 'small')}</div>`
  } else if (u) {
    meta = stamp(u.updated_at) + ' 更新'
    body = usageRows(u)
  }
  return `<section class="qp-sec" data-backend="${b}"><div class="qp-sec-head">${logo(b)}${title(b)}<small>${meta}</small></div>${body}</section>`
}
function renderUsage() {
  const bad = engines.some((b) => state.usage[b]?.error)
  const card = $('#usage')
  card.innerHTML = `${icon('barChart')}${engines.map(usageItem).join('')}<span class="${bad ? 'alert' : 'chev'}">${icon(bad ? 'alert' : 'chevronDown')}</span>`
  const said = engines.map((b) => {
    const u = state.usage[b]
    if (!u) return title(b) + ' 更新中'
    if (u.error) return title(b) + ' 更新失败'
    const five = lowest(windows(u, 300))
    return title(b) + (five == null ? ' 暂无 5 小时数据' : ` 5 小时剩余 ${five}%`)
  })
  card.setAttribute('aria-label', `额度：${said.join('，')}。查看明细`)
  $('#quotaBody').innerHTML = engines.map(usageDetail).join('')
}
function placeUsage() {
  const pop = $('#quotaPop'),
    r = $('#usage').getBoundingClientRect()
  const width = Math.min(360, innerWidth - 16)
  pop.style.width = width + 'px'
  pop.style.left = Math.max(8, Math.min(r.left, innerWidth - width - 8)) + 'px'
  pop.style.bottom = innerHeight - r.top + 6 + 'px'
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
        // A failed backend shows no stale numbers.
        state.usage[b] = { error: e.message, at: Date.now() }
      }
      renderUsage()
    }),
  )
  refreshing = false
}

async function init() {
  const registry = await post('operator/projects', {})
  state.projects = registry.projects
  tree ??= projectTree({ load: listAgents, labels })
  tree.setProjects(registry.projects)
  const start = registry.projects.some((p) => p.key === projectKey) ? projectKey : registry.default
  history.replaceState({ project: start }, '')
  refresh()
  await go(start, false)
}
const actions = {
  ...drawers(state, {
    reload,
    go,
    addAndOpen,
    created: async (id) => {
      tree.clearSearch()
      await reload(id, true)
    },
    closed: () => {
      state.current = null
      state.session = null
      state.stamp = null
      tree.setCurrent(state.key, null)
      return reload()
    },
  }),
  refresh,
  rollback,
  send,
  select,
  menu: () => document.body.classList.toggle('open'),
  pickOther: () => {
    if (phone()) document.body.classList.add('open')
    else $('#agents .agent')?.focus()
  },
  stop: () => invoke('agent/cancel'),
  newSession: () => changeSession(),
  retry: () => init(),
  copy: async ({ id }) => {
    const turns = state.missing ? state.missing.turns : state.turns
    await navigator.clipboard.writeText(turns.find((t) => t.turn_id === id).answer)
    notice('已复制')
  },
}
installDrop(actions.addProject, addAndOpen)
document.addEventListener('click', (e) => {
  const control = e.target.closest('[data-action]')
  if (!control) return
  const fn = actions[control.dataset.action]
  if (fn) guarded(() => fn(control.dataset), control.tagName === 'BUTTON' ? control : null)
})
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && document.body.classList.contains('open'))
    document.body.classList.remove('open')
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName)
  if (e.key === '/' && !typing && !$('#drawer').open) {
    e.preventDefault()
    if (phone()) document.body.classList.add('open')
    $('#filter').focus()
  }
})
$('#quotaPop').addEventListener('beforetoggle', (e) => {
  const open = e.newState === 'open'
  $('#usage').setAttribute('aria-expanded', open)
  if (open) placeUsage()
})
window.addEventListener('resize', () => {
  if ($('#quotaPop').matches(':popover-open')) placeUsage()
})
window.addEventListener('popstate', () => {
  const key = new URLSearchParams(location.search).get('project') || history.state?.project
  if (key && key !== state.key) guarded(() => go(key, false))
})
draft.oninput = () => setDraft(draft.value)
draft.onkeydown = (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    if (!$('#send').disabled) guarded(send, $('#send'))
  }
}
init().catch((e) => {
  thread.innerHTML = `<div class="center"><div class="box error">${esc(e.message)} ${button('retry', '重试', 'refresh', 'line small')}</div></div>`
})
window.addEventListener('pagehide', () => {
  if (!state.key) return
  saveDraft()
  sessionStorage.setItem(
    'agent-hub:drafts',
    JSON.stringify([...state.drafts].filter(([, v]) => v)),
  )
  if (current()) sessionStorage.setItem('last-agent:' + state.key, current().agent_id)
})
const usageEvery = 30 * 60 * 1000
setInterval(refresh, usageEvery)
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && Date.now() - lastRefresh >= usageEvery) refresh()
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
