import {
  $,
  button,
  call,
  dot,
  engines,
  esc,
  guarded,
  icon,
  limiter,
  logo,
  newestFirst,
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
import { imageFailed, imageGap, keepOnly, markdown, overdue } from './markdown.js'
import { drawers } from './drawers.js'
import { entryOf, size, traceHTML } from './trace.js'
import { choose, forget, keepOnly as keepFolds, measure, partHTML, resize, setNewest } from './fold.js'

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
// A session opens with its newest 20 turns; 显示更早 adds 20 at a time.
const WINDOW = 20
const state = {
  key: null,
  projects: [],
  agents: [],
  current: null,
  missing: null, // { agent, turns }: the selection was closed or deleted elsewhere.
  trouble: null, // { title, message, retry }: the last navigation failed.
  operator: null,
  session: null,
  sessions: null,
  turns: [], // the window: the newest turns of the session, WINDOW when it opens
  more: false, // earlier turns may exist
  earlier: null, // loading earlier turns: { loading } while it runs, { error } when it failed
  drafts: new Map(JSON.parse(sessionStorage.getItem('agent-hub:drafts') || '[]')),
  last: new Map(),
  usage: {},
  stamp: null,
}
let tree
// `nav` counts foreground navigations. Polls read it but never change it, so a poll
// can never void a navigation, and a navigation discards any poll still in flight.
let nav = 0,
  navigating = false,
  polling = false,
  refreshing = false,
  lastRefresh = 0
const current = () => state.current
const invoke = (path, params = {}) =>
  call(path, current().backend, { agent_id: current().agent_id, ...params })
const main = $('main')
const draft = $('#draft')
const thread = $('#thread')
const phone = () => matchMedia('(max-width: 640px)').matches
const project = (key) => state.projects.find((p) => p.key === key) || { name: key, folder: '' }
const here = () => project(state.key)
// Search and lazy branches share at most four agent list requests at a time.
const background = limiter(4)
const listAgents = async (key, run = (job) => job()) =>
  (await Promise.all(engines.map((b) => run(() => call('agent/list', b, {}, key))))).flatMap(
    (r) => r.agents,
  )
const painted = new WeakMap()
function put(el, html) {
  if (painted.get(el) === html) return
  painted.set(el, html)
  el.innerHTML = html
}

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
  `<button id="menu" class="icon mobile" data-action="menu" aria-controls="rail" aria-expanded="${document.body.classList.contains('open')}" aria-label="项目与 Agent" title="项目与 Agent">${icon('menu')}</button>`
const place = () =>
  `<span class="proj-name" id="folderName" title="${esc(here().folder)}">${esc(here().name)}</span>`

function renderBanner() {
  const { trouble: t, missing: m } = state
  const a = current()
  let html = ''
  if (t)
    html = `<div class="banner error" role="alert">${icon('alert')}<div class="grow"><b>${esc(t.title)}</b><small>${esc(t.message)}</small></div>${button('retryNav', '重试', 'refresh', 'line small')}</div>`
  else if (m)
    html = `<div class="banner" role="alert">${icon('alert')}<div class="grow"><b>「${esc(m.agent.name)}」已关闭或删除</b>
      <small>已刷新 ${esc(here().name)} 的 Agent 列表。以下为最后一次加载的记录。</small></div>
      ${button('pickOther', '选择其他 Agent', '', 'line small')}${button('create', '新建', 'plus', 'primary small')}</div>`
  else if (a?.conflict)
    html = `<div class="banner" role="alert">${icon('alert')}<div class="grow"><b>配置冲突，暂时无法运行</b><small>${esc(a.conflict.message)}</small></div>${button('details', '查看详情', '', 'line small')}</div>`
  put($('#banner'), html)
}
// Right side without a live agent: empty project, nothing chosen, or a lost selection (R5).
function paint() {
  const m = state.missing
  $('#bottom').hidden = !m
  renderBanner()
  if (m) {
    const a = m.agent
    put(
      $('#chatbar'),
      `${menu()}<div class="where">${place()}<span class="slash">/</span>
      <span class="who">${logo(a.backend)}<b title="${esc(a.name)}">${esc(a.name)}</b><span class="st">${dot('')}已不可用</span></span></div>`,
    )
    thread.classList.add('stale')
    renderTurns(m.turns, a)
    // Show an empty box; the previous session keeps its cached draft.
    draft.value = ''
    draft.style.height = 'auto'
    draft.disabled = true
    draft.placeholder = '此 Agent 已不可用'
    $('#send').disabled = true
    $('#policy').disabled = true
    return
  }
  thread.classList.remove('stale')
  put(
    $('#chatbar'),
    `${menu()}<div class="where">${place()}<span class="md">${esc(here().folder)}</span></div>`,
  )
  const some = state.agents.length > 0
  put(
    thread,
    `<div class="center" id="empty"><div class="box">${icon('folder')}
    <h2>${some ? '选择一个 Agent' : '开始第一段对话'}</h2>
    <p class="muted">${some ? '从项目列表选择 Agent 继续对话，或新建子代理。' : '选择 AGY 或 Codex，也可以使用角色预设。'}</p>
    ${button('create', '新建子代理', 'plus', 'primary')}</div></div>`,
  )
}
function header(sessions) {
  const a = current(),
    running = a.status === 'running'
  put(
    $('#chatbar'),
    `${menu()}<div class="where">${place()}<span class="slash">/</span>
    <span class="who">${logo(a.backend)}<b title="${esc(a.name)}">${esc(a.name)}</b><span class="st">${dot(a.status)}${esc(labels[a.status] || a.status)}</span></span>
    <span class="md">${title(a.backend)} · ${esc(a.model || '默认模型')}</span></div>
    <div class="tools-r"><select id="session" aria-label="选择会话" ${running ? 'disabled' : ''}>${sessions.items.map((s) => option(s.session_id, s.title === 'New session' ? '新会话' : s.title, state.session)).join('')}</select>
    ${button('newSession', '', 'plus', 'icon new', 'aria-label="新建会话" title="新建会话"')}
    ${button('details', '', 'sliders', 'icon details', 'aria-label="Agent 详情" title="Agent 详情"')}</div><span class="br"></span>`,
  )
  $('#session').onchange = () => guarded(() => changeSession($('#session').value))
  renderBanner()
  thread.classList.remove('stale')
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
// What the reader opened in each turn's trace, kept across repaints: card choices, the one
// open row, and outputs shown in full. Entries for turns no longer shown are dropped.
const opened = new Map()
function seen(id) {
  if (!opened.has(id)) opened.set(id, { cards: new Map(), row: null, full: new Set() })
  return opened.get(id)
}
// Replies render as filtered Markdown. The prompt stays plain text. Each part of a turn has a
// fixed data-part, so a live update matches parts by name, not by position. A long prompt or
// reply folds (fold.js).
function turnHTML(m, a, rewindable) {
  const id = esc(m.turn_id)
  const running = m.status === 'running'
  const trace = m.trace || []
  const from = sourceOf(m)
  const rewind = rewindable
    ? button('rollback', '回退', 'history', '', `data-id="${id}" title="回到这条消息之前"`)
    : ''
  const user =
    m.action === 'send'
      ? `<div class="meta" data-part="from">${sender(m)}<small>${esc(time(m.created_at))}</small>${rewind}</div>
      ${partHTML(m, {
        kind: 'ask',
        key: m.turn_id + ':ask',
        tag: 'p',
        cls: 'q user' + (from ? ' ' + from : ''),
        name: ['data-part', 'ask'],
        inner: esc(m.prompt),
        chars: (m.prompt || '').length,
      })}`
      : ''
  // A failed turn keeps the answer it already wrote; the error shows below it.
  const body =
    (m.answer
      ? partHTML(m, {
          kind: 'answer',
          key: m.turn_id + ':answer',
          tag: 'div',
          cls: 'a md',
          name: ['data-part', 'answer'],
          inner: markdown(m.turn_id, m.answer, running),
          chars: m.answer.length,
        })
      : '') +
    (m.error ? `<p class="a error" data-part="error">${esc(m.error.message || m.error)}</p>` : '') +
    (running && !m.answer && !m.error && !trace.length
      ? '<p class="a pending" data-part="pending">正在处理…</p>'
      : '')
  return `<article class="turn${running ? ' live' : ''}" data-turn="${id}">${user}<div class="meta" data-part="by">${logo(a.backend)}<b>${esc(a.name)}</b>
      <small>${m.action === 'compact' ? '压缩会话 · ' : ''}${esc(labels[m.status] || m.status)}</small>
      ${m.answer ? button('copy', '复制', 'copy', '', `data-id="${id}"`) : ''}</div>
      ${trace.length ? `<div class="trace" data-part="tools">${traceHTML(m, seen(m.turn_id))}</div>` : ''}${body}</article>`
}
const nearBottom = () => thread.scrollHeight - thread.scrollTop - thread.clientHeight < 120
const atEnd = (el) => el.scrollHeight - el.scrollTop - el.clientHeight < 24
// Boxes marked data-stick (the live process card, command output) stay at their end while
// they grow, unless the reader scrolled up in them. A box that is new starts at its end.
function stick(root, ends = new Set(), before = new Set()) {
  for (const el of root.querySelectorAll('[data-stick]'))
    if (ends.has(el.dataset.stick) || !before.has(el.dataset.stick)) el.scrollTop = el.scrollHeight
}
// After a paint: put the cursor at the end of a running reply.
function settle() {
  for (const body of thread.querySelectorAll('.turn.live > .a.md, .turn.live > .a.pending')) {
    if (body.querySelector('.caret')) continue
    const blocks = [...body.querySelectorAll('p, li, h1, h2, h3, h4, h5, h6, th, td, pre > code')]
    const loose = body.lastChild?.nodeType === Node.TEXT_NODE && body.lastChild.data.trim()
    const last = (!loose && blocks.filter((b) => !b.querySelector('p, li, td, pre')).at(-1)) || body
    last.insertAdjacentHTML('beforeend', '<span class="caret" aria-hidden="true"></span>')
  }
}
// A reader inside a result that still shows whole keeps it whole: once it grows past the cut,
// the lines being read would be left out.
function hold(root) {
  for (const box of root.querySelectorAll('.td-out[data-box]:not(.td-long)'))
    if (!atEnd(box)) seen(box.closest('.turn').dataset.turn).full.add(box.dataset.box)
}
// The row above the shown turns while earlier ones exist: 显示更早的 20 轮, its load, or why it
// failed. A view of a lost agent cannot load more.
function earlierHTML() {
  const s = state.earlier
  if (s?.loading)
    return '<div class="earlier" data-part="earlier" role="status" tabindex="-1"><span class="spin" aria-hidden="true"></span>正在加载更早的对话…</div>'
  if (s?.error)
    return `<div class="earlier error" data-part="earlier" role="alert">${icon('alert')}更早的对话加载失败：${esc(s.error.message)}${button('earlier', '重试', 'refresh', 'line small')}</div>`
  return `<div class="earlier" data-part="earlier">${button('earlier', `显示更早的 ${WINDOW} 轮`, 'history', 'line small')}</div>`
}
const shown = () => (state.missing ? state.missing.turns : state.turns)
const shownAgent = () => (state.missing ? state.missing.agent : current())
function renderTurns(items, a = current()) {
  hold(thread)
  const ids = new Set(items.map((m) => m.turn_id))
  keepOnly(ids)
  keepFolds(ids)
  for (const id of opened.keys()) if (!ids.has(id)) opened.delete(id)
  resize(thread.querySelector('.turn')?.clientWidth)
  if (!items.length) {
    const hint = state.missing ? '没有可显示的对话记录。' : '输入第一条消息，开始这段会话。'
    put(
      thread,
      `<div class="center"><div class="box">${logo(a.backend)}<h2>${esc(a.name)}</h2>
    <p class="muted">${hint}</p></div></div>`,
    )
    return
  }
  setNewest(items.at(-1).turn_id)
  const html =
    (state.more && !state.missing ? earlierHTML() : '') +
    items.map((m) => turnHTML(m, a, !state.missing)).join('')
  if (painted.get(thread) === html) return
  painted.set(thread, html)
  patch(thread, html, true)
}
const isElement = (n) => n.nodeType === Node.ELEMENT_NODE
// Containers patched in place: turns, the trace, reply bodies, process cards, tool rows and
// their details, down to the text blocks of a result box. A kept element takes the new
// attributes, so a focused row, card head or result box stays focused and keeps its scroll,
// and a block that turns far keeps the height it was laid out with: the lines in view stay.
const patched =
  '.turn, .trace, .a.md, .fold-bar, .proc, .proc-head, .proc-body, .tl-row, .tl-detail, .td-head, .td-k, .td-box, .td-box > pre'
const same = (a, b) => a.tagName === b.tagName && a.matches(patched) && b.matches(patched)
function attributes(el, from) {
  for (const { name } of [...el.attributes]) if (!from.hasAttribute(name)) el.removeAttribute(name)
  for (const { name, value } of from.attributes)
    if (el.getAttribute(name) !== value) el.setAttribute(name, value)
}
// Turns match by data-turn, trace entries by data-key, parts of a turn by data-part,
// everything else in order.
const named = (n) => (isElement(n) && (n.dataset.turn || n.dataset.key || n.dataset.part)) || ''
// Bring `into` to the child nodes of `from`, text included, keeping every unchanged node in
// place. Changed text is updated in place; containers are patched one level down, so a
// growing reply keeps its earlier paragraphs. Nodes compare natively, without serializing,
// so a large result costs one pass.
function morph(into, from) {
  const old = [...into.childNodes]
  const byName = new Map(old.filter(named).map((n) => [named(n), n]))
  const loose = old.filter((n) => !named(n))
  const next = [...from.childNodes]
  let l = 0
  const wanted = next.map((node) => {
    let keep = named(node) ? byName.get(named(node)) : loose[l++]
    if (keep && keep.nodeType !== node.nodeType) keep = null
    else if (keep && !keep.isEqualNode(node)) {
      if (!isElement(keep)) keep.data = node.data
      else if (same(keep, node)) {
        attributes(keep, node)
        morph(keep, node)
      } else keep = null
    }
    return keep || node
  })
  // Drop what goes first: kept nodes then stay where they are, and moving a node would
  // take the focus off it.
  const kept = new Set(wanted)
  for (const n of old) if (!kept.has(n)) n.remove()
  wanted.forEach((want, i) => {
    if (into.childNodes[i] !== want) into.insertBefore(want, into.childNodes[i] || null)
  })
}
// Bring `root` (with `self`, root itself) to `html` in place. Markdown details the reader
// opened stay open by their data-key, so an unchanged reply compares equal and a replaced
// one opens again. Boxes marked data-stick follow their end only in a live update
// (`follow`); after a reader's click only a box that is new starts at its end.
function patch(root, html, follow, self = false) {
  // A fold bar with the focus leaves the page while its message is measured again; the
  // focus goes to the bar that replaces it.
  const bar = root.contains(document.activeElement) && document.activeElement.closest('.fold-bar')
  const boxes = [...root.querySelectorAll('[data-stick]')]
  const ends = new Set(follow ? boxes.filter(atEnd).map((b) => b.dataset.stick) : [])
  const open = new Set([...root.querySelectorAll('details[open]')].map((d) => d.dataset.key))
  const next = document.createElement('template')
  next.innerHTML = html
  for (const d of next.content.querySelectorAll('details[data-key]'))
    if (open.has(d.dataset.key)) d.setAttribute('open', '')
  const from = self ? next.content.firstElementChild : next.content
  for (const c of root.querySelectorAll('.caret')) c.remove()
  if (self) attributes(root, from)
  morph(root, from)
  refold(root)
  if (bar && !bar.isConnected)
    root.querySelector(`[data-fold-for="${CSS.escape(bar.dataset.foldFor)}"]`)?.focus({ preventScroll: true })
  settle()
  stick(root, ends, new Set(boxes.map((b) => b.dataset.stick)))
}
// Parts shown before their size was known are measured once; a turn with a part over its
// limit renders again, now with the part's bar (and folded unless it stays open). The thread
// then no longer matches the HTML it was built from, so the next render compares afresh.
function refold(root) {
  const { measured, turns } = measure(root)
  if (measured) painted.delete(thread)
  for (const id of turns) {
    const el = thread.querySelector(`.turn[data-turn="${CSS.escape(id)}"]`)
    const m = shown().find((t) => t.turn_id === id)
    if (el && m) patch(el, turnHTML(m, shownAgent(), !state.missing), false, true)
  }
}
// Heights change above or inside the view (a message folds): the turn at the top of the view
// stays where it is, and a reader at the bottom stays there.
function steady(fn) {
  const bottom = nearBottom()
  const edge = thread.getBoundingClientRect().top
  const turn = [...thread.querySelectorAll('.turn')].find((t) => t.getBoundingClientRect().bottom > edge)
  const top = turn?.getBoundingClientRect().top
  fn()
  if (bottom) thread.scrollTop = thread.scrollHeight
  else if (turn?.isConnected) thread.scrollTop += turn.getBoundingClientRect().top - top
}
// Only the turn's own article changes, and inside it only the parts whose content changed,
// so selections, focus, scroll positions and open details stay. While it runs, the view
// follows new text only when the reader is at the bottom; a reader's click never moves it.
function paintTurn(m, follow = true) {
  const el = thread.querySelector(`.turn[data-turn="${CSS.escape(m.turn_id)}"]`)
  if (!el) return
  const bottom = follow && nearBottom()
  if (follow) hold(el)
  patch(el, turnHTML(m, shownAgent(), !state.missing), follow, true)
  painted.delete(thread)
  if (bottom) thread.scrollTop = thread.scrollHeight
}
// R5: the selected agent left the list. Keep its last view and never pick another agent.
function lose(agent, turns = []) {
  saveDraft()
  state.missing = { agent, turns }
  state.current = null
  state.session = null
  state.sessions = null
  state.stamp = null
  state.last.delete(state.key)
  sessionStorage.removeItem('last-agent:' + state.key)
  tree.setCurrent(state.key, null)
  paint()
}
// What the page knew about an agent before it vanished.
function known(key, id) {
  if (key === state.key && current()?.agent_id === id) return { agent: current(), turns: state.turns }
  return { agent: tree.find(key, id) || { agent_id: id, name: id, backend: '' }, turns: [] }
}

// Fetch everything a view needs without touching the page.
// mode 'enter': first visit, fall back to the newest agent.
// mode 'pick': the agent was chosen explicitly and must still exist.
// mode 'list': refresh the list only.
// `light(agent)` true: the history is already streamed, so only the list is fetched.
// `idle` (a refresh): what the page shows, as { stamp, session, from, count }. The last turn
// alone tells whether anything changed; only then is the window fetched again.
async function fetchView(key, id, mode, light = () => false, idle = null) {
  for (let attempt = 0; ; attempt++) {
    const agents = await listAgents(key)
    let agent = id ? agents.find((a) => a.agent_id === id) : null
    if (!agent && mode === 'enter') agent = [...agents].sort(newestFirst)[0] || null
    if (!agent) return { key, agents, agent: null, lost: mode === 'pick' && !!id }
    if (light(agent)) return { key, agents, agent, light: true }
    try {
      if (idle && (await unchanged(key, agent, idle.stamp))) return { key, agents, agent, light: true }
      return { key, agents, agent, ...(await conversation(key, agent, idle)) }
    } catch (e) {
      // The agent was closed or deleted between the list and its history.
      if (e.code !== 'AGENT_NOT_FOUND' || attempt) throw e
      if (mode !== 'enter') {
        const rest = agents.filter((a) => a.agent_id !== agent.agent_id)
        return { key, agents: rest, agent: null, lost: true }
      }
    }
  }
}
// What a refresh compares: the agent's state, its sessions and the last turn of the session.
const stampOf = (a, sessions, last) =>
  JSON.stringify([a.status, a.conflict, sessions, last?.turn_id, last?.status])
// An idle refresh asks for the session list and the last turn without its trace.
async function unchanged(key, agent, stamp) {
  const params = { agent_id: agent.agent_id }
  const quick = { ...params, session_id: agent.active_session_id, limit: 1, include_trace: false }
  const [sessions, last] = await Promise.all([
    call('session/list', agent.backend, params, key),
    call('agent/messages', agent.backend, quick, key),
  ])
  return (
    sessions.active_session_id === last.session_id &&
    stampOf(agent, sessions, last.items.at(-1)) === stamp
  )
}
// The turns a reply of the newest `limit` shows: back to `from` (the oldest turn shown) while
// it is there, else the newest `count`. Earlier turns may exist when the reply left some out
// or was full: one turn more than needed is asked for to tell.
function frame({ session_id, items }, limit, from, count) {
  let start = from ? items.findIndex((m) => m.turn_id === from) : -1
  if (start < 0) start = Math.max(0, items.length - count)
  return { session_id, items: items.slice(start), more: start > 0 || items.length === limit }
}
// The window of the active session: the newest WINDOW turns when the view opens; on a refresh
// every turn still shown and any new ones, so nothing leaves the page under the reader.
async function conversation(key, agent, idle = null) {
  let session = agent.active_session_id
  for (let tries = 0; tries < 3; tries++) {
    const params = { agent_id: agent.agent_id }
    const from = idle?.session === session ? idle.from : null
    const count = from ? idle.count : WINDOW
    let limit = count + (from ? 2 : 1)
    const ask = () =>
      call('agent/messages', agent.backend, { ...params, session_id: session, limit }, key)
    let [sessions, history] = await Promise.all([
      call('session/list', agent.backend, params, key),
      ask(),
    ])
    // More new turns than room left: look further back for the oldest one shown, twice at most.
    const found = () => history.items.some((m) => m.turn_id === from)
    for (let i = 0; from && i < 2 && history.items.length === limit && !found(); i++) {
      limit += WINDOW
      history = await ask()
    }
    if (sessions.active_session_id === history.session_id)
      return { sessions, history: frame(history, limit, from, count) }
    session = sessions.active_session_id
  }
  throw Error('会话正在切换，请稍后重试')
}
// Commit a fetched view in one step.
function apply(view, force, gone) {
  state.agents = view.agents
  tree.update(view.key, view.agents)
  if (view.lost) return lose(gone.agent, gone.turns)
  const a = view.agent
  if (!a) {
    state.current = null
    state.session = null
    state.sessions = null
    state.stamp = null
    tree.setCurrent(view.key, null)
    return paint()
  }
  const changed = current()?.agent_id !== a.agent_id
  const head = (x) => JSON.stringify([x?.status, x?.conflict, x?.name, x?.model])
  const retitle = head(current()) !== head(a)
  state.current = a
  state.missing = null
  state.last.set(view.key, a.agent_id)
  tree.setCurrent(view.key, a.agent_id)
  if (view.light) {
    if (retitle) header(state.sessions)
    return
  }
  const { sessions, history } = view
  const switching = state.session !== history.session_id
  if (switching) {
    saveDraft()
    state.session = history.session_id
    setDraft(state.drafts.get(state.session) || '')
  }
  const stamp = stampOf(a, sessions, history.items.at(-1))
  if (force || switching || changed || stamp !== state.stamp) {
    const bottom = nearBottom()
    state.stamp = stamp
    state.turns = history.items
    state.more = history.more
    if (force || switching || changed) state.earlier = null
    state.sessions = sessions
    header(sessions)
    renderTurns(history.items)
    if (bottom || force || switching) thread.scrollTop = thread.scrollHeight
  }
}
function enter(key, push) {
  if (state.key && current()) sessionStorage.setItem('last-agent:' + state.key, current().agent_id)
  state.key = key
  setProjectKey(key)
  if (push) history.pushState({ project: key }, '', '?project=' + encodeURIComponent(key))
  Object.assign(state, {
    agents: [],
    current: null,
    missing: null,
    session: null,
    sessions: null,
    turns: [],
    more: false,
    earlier: null,
    stamp: null,
  })
  document.title = here().name + ' · Agent Hub'
}
// While a navigation runs, the old header, thread and composer stay visible but inert.
function setBusy(on) {
  navigating = on
  main.classList.toggle('busy', on)
  main.setAttribute('aria-busy', on)
  for (const el of [$('#chatbar .where'), $('#chatbar .tools-r'), $('#banner'), thread, $('#bottom')])
    if (el) el.inert = on
}
function trouble(error, key, id, retry) {
  const name = id ? known(key, id).agent.name : project(key).name
  state.trouble = { title: `无法打开「${name}」`, message: error.message, retry }
  if (state.key) return renderBanner()
  // Nothing was shown yet, so the failure takes the whole view.
  put($('#chatbar'), menu())
  put(
    thread,
    `<div class="center"><div class="box error" role="alert"><b>${esc(state.trouble.title)}</b><p>${esc(error.message)}</p>${button('retryNav', '重试', 'refresh', 'line small')}</div></div>`,
  )
}
// Foreground navigation. Data is fetched first and committed in one step.
async function navigate(key, id = null, { mode = 'pick', push = true } = {}) {
  const token = ++nav
  saveDraft()
  setBusy(true)
  const entering = key !== state.key
  try {
    const [operator, view] = await Promise.all([
      entering || !state.operator ? post('operator/settings', {}, key) : state.operator,
      fetchView(key, id, mode),
    ])
    if (token !== nav) return false
    const gone = view.lost ? known(key, id) : null
    if (entering) enter(key, push)
    state.operator = operator
    state.trouble = null
    apply(view, true, gone)
    if (entering) closeDrawers()
    return true
  } catch (e) {
    if (token !== nav) return false
    trouble(e, key, id, () => navigate(key, id, { mode, push }))
    return false
  } finally {
    if (token === nav) setBusy(false)
  }
}
// Entering another project closes any open drawer: drawers belong to the project
// that opened them, so forms never submit into another project.
function closeDrawers() {
  const drawer = $('#drawer')
  if (!drawer.open) return
  drawer.close()
  notice(`已切换到「${here().name}」，已关闭未提交的窗口`)
}
const remembered = (key) => state.last.get(key) || sessionStorage.getItem('last-agent:' + key)
const go = (key, push = true) => navigate(key, remembered(key), { mode: 'enter', push })
const reload = (id = current()?.agent_id) =>
  navigate(state.key, id || null, { mode: id ? 'pick' : 'list' })
// A poll asked for while one is in flight runs right after it.
let again = false
const refreshSoon = () => (polling ? (again = true) : poll())
// A local change (a sent message shown at once) voids any poll that started before it.
let edits = 0
async function poll() {
  if (!state.key || navigating || polling) return
  polling = true
  const token = nav,
    key = state.key,
    id = current()?.agent_id || null,
    session = state.session,
    seen = edits
  // While the shown turn runs the stream owns it, so the poll fetches the agent list only.
  // A finished turn or a newer one brings back the full history.
  const live = state.turns.findLast((t) => t.status === 'running')
  const light = (a) =>
    !!live &&
    a.status === 'running' &&
    a.active_turn_id === live.turn_id &&
    a.active_session_id === session
  try {
    const from = state.turns[0]?.turn_id ?? null
    const idle = { stamp: state.stamp, session, from, count: state.turns.length }
    const view = await fetchView(key, id, id ? 'pick' : 'list', light, idle)
    if (token !== nav || navigating || key !== state.key || id !== (current()?.agent_id || null))
      return
    if (seen !== edits) return void (again = true)
    apply(view, false, view.lost ? known(key, id) : null)
  } catch (e) {
    notice(e.message, true)
  } finally {
    polling = false
    if (again) {
      again = false
      poll()
    }
  }
}
// Streaming: while the shown agent runs, only its running turn is fetched, and only the
// stream writes that turn until it ends; then the whole view refreshes once. Each request
// belongs to the view and turn that asked. A reply, an error or the cleanup of a request
// for another view is dropped, and such a request never holds up the new view.
let flight = null
const viewNow = () => [nav, state.key, state.session, current()?.agent_id].join('\n')
const content = (t) => JSON.stringify([t.status, t.answer, t.trace, t.error])
async function stream() {
  const a = current()
  const turn = state.turns.findLast((t) => t.status === 'running')
  if (!a || a.status !== 'running' || !turn || navigating || state.missing) return
  const view = viewNow()
  const ticket = view + '\n' + turn.turn_id
  if (flight === ticket) return
  flight = ticket
  const mine = () => !navigating && viewNow() === view
  try {
    const params = { agent_id: a.agent_id, turn_id: turn.turn_id }
    const [fresh] = (await call('agent/messages', a.backend, params, state.key)).items
    if (!mine()) return
    const i = state.turns.findIndex((t) => t.turn_id === turn.turn_id)
    // A finished copy from a full refresh is final.
    if (i < 0 || state.turns[i].status !== 'running') return
    // A long reply can show older text after a throttled parse; repaint it once it is due.
    const changed =
      content(state.turns[i]) !== content(fresh) || overdue(fresh.turn_id, fresh.answer || '')
    state.turns[i] = fresh
    if (changed) paintTurn(fresh)
    if (fresh.status !== 'running') refreshSoon()
  } catch (e) {
    if (!mine()) return
    // The turn can vanish through a rollback elsewhere; the refresh shows what is left.
    if (e.code === 'TURN_NOT_FOUND') refreshSoon()
    else notice(e.message, true)
  } finally {
    if (flight === ticket) flight = null
  }
}
async function select({ id, project }) {
  setRail(false, false)
  return navigate(project, id, { mode: 'pick' })
}
// `guard` wraps each request for the add drawer that asked. A late reply for a closed or
// replaced drawer is dropped before it changes the project list or reports an error.
async function addAndOpen(path, guard = (request) => request) {
  const added = await guard(addProject(path))
  const registry = await guard(post('operator/projects', {}))
  state.projects = registry.projects
  tree.setProjects(registry.projects)
  if ($('#drawer').open) $('#drawer').close()
  await go(added.key)
}
// 显示更早的 20 轮. The API has no paging yet: the newest turns are fetched again, 20 more than
// shown. Turns already shown stay as they are, and the turn at the top keeps its place on
// screen. Refreshes that started before the reply are void: they would bring the old window.
// Each load holds the row with its own ticket. A load whose view moved on (another agent or
// session, a navigation, a window that no longer starts at the same turn) only gives the row
// back. The focus returns to the row only if the reader left it there.
async function earlier() {
  const a = current()
  if (navigating || state.missing || !a || state.earlier?.loading) return
  const ticket = { loading: true },
    token = nav,
    key = state.key,
    session = state.session,
    first = state.turns[0]?.turn_id
  const limit = state.turns.length + WINDOW + 1
  const row = () => thread.querySelector('.earlier')
  const focus = document.activeElement
  const held = !focus || focus === document.body || !!row()?.contains(focus)
  edits++
  state.earlier = ticket
  renderTurns(state.turns)
  if (held) row()?.focus({ preventScroll: true })
  let reply, error
  try {
    reply = await invoke('agent/messages', { session_id: session, limit })
  } catch (e) {
    error = e
  }
  // A view that changed (apply) has let go of the row already.
  if (state.earlier !== ticket) return
  const ours = !!row()?.contains(document.activeElement)
  const same =
    token === nav &&
    !navigating &&
    key === state.key &&
    session === state.session &&
    current()?.agent_id === a.agent_id
  const anchor = thread.querySelector(`.turn[data-turn="${CSS.escape(first)}"]`)
  const at = reply ? reply.items.findIndex((m) => m.turn_id === first) : -1
  state.earlier = same && error ? { error } : null
  if (same && reply && anchor && state.turns[0]?.turn_id === first && at >= 0) {
    edits++
    const start = Math.max(0, at - WINDOW)
    state.more = start > 0 || reply.items.length === limit
    const top = anchor.getBoundingClientRect().top
    state.turns = [...reply.items.slice(start, at), ...state.turns]
    renderTurns(state.turns)
    thread.scrollTop += anchor.getBoundingClientRect().top - top
  } else {
    if (shownAgent()) renderTurns(shown(), shownAgent())
    // The shown turns changed meanwhile (a rollback elsewhere): the next refresh brings them.
    if (same && reply) {
      state.stamp = null
      refreshSoon()
    }
  }
  if (ours) (row()?.querySelector('button') || thread).focus({ preventScroll: true })
}
async function changeSession(session_id) {
  if (navigating) return
  if (session_id) await invoke('session/switch', { session_id })
  else await invoke('session/create')
  await reload()
}
async function rollback({ id }) {
  if (navigating) return
  const session = state.session
  const result = await invoke('session/rollback', { turn_id: id })
  state.drafts.set(session, result.draft)
  if (session === state.session) {
    setDraft(result.draft)
    await reload()
    draft.focus()
    notice('已回到这条消息之前。已运行的文件操作会保留。')
  }
}
async function send() {
  const prompt = draft.value
  const a = current()
  if (navigating || !prompt.trim() || !a || a.status === 'running') return
  const token = nav,
    key = state.key,
    id = a.agent_id,
    session = state.session
  const job = await invoke('agent/send', { prompt, wait: false })
  if (session === state.session && draft.value === prompt) setDraft('')
  // Show the message and the running state at once, even when a poll replaced the agent
  // record meanwhile. Polls that started earlier are void; the stream then owns the turn.
  const ours =
    token === nav &&
    !navigating &&
    key === state.key &&
    session === state.session &&
    current()?.agent_id === id
  if (ours) {
    edits++
    const started = new Date().toISOString()
    Object.assign(current(), {
      status: 'running',
      active_turn_id: job.turn_id,
      active_started_at: started,
    })
    // A poll that finished during the send may already list the turn.
    if (!state.turns.some((t) => t.turn_id === job.turn_id))
      state.turns = [
        ...state.turns,
        {
          turn_id: job.turn_id,
          action: 'send',
          source: 'console',
          prompt,
          status: 'running',
          created_at: started,
          answer: '',
          trace: [],
        },
      ]
    tree.update(state.key, state.agents)
    header(state.sessions)
    renderTurns(state.turns)
    thread.scrollTop = thread.scrollHeight
  }
  refreshSoon()
}
// Phone layout: the rail is a drawer. The page behind it is inert while it is open.
function setRail(open, focus = true) {
  const was = document.body.classList.contains('open')
  document.body.classList.toggle('open', open)
  $('#menu')?.setAttribute('aria-expanded', open)
  main.inert = open && phone()
  if (!focus || was === open) return
  if (open) ($('#agents .agent.active') || $('#rail .project-row'))?.focus()
  else $('#menu')?.focus()
}

// Quota strip: lowest 5-hour remaining per backend. A lower weekly remaining gets a flag.
const pct = (value) => {
  const n = Number(value)
  return Number.isFinite(n) ? Math.min(100, Math.max(0, Math.round(n))) : null
}
const windows = (u, minutes) =>
  u.buckets.flatMap((g) => g.windows.filter((w) => w.duration_minutes === minutes))
const lowest = (list) => {
  const values = list.map((w) => pct(w.remaining_pct)).filter((v) => v != null)
  return values.length ? Math.min(...values) : null
}
function summary(u) {
  const five = lowest(windows(u, 300))
  const week = lowest(windows(u, 10080))
  return { five, week, shown: five ?? week, warn: week != null && five != null && week < five }
}
const tone = (value) => (value == null ? '' : value <= 0 ? 'danger' : value < 25 ? 'warn' : '')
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
const period = (m) =>
  m === 10080 ? '每周' : m === 300 ? '5 小时' : Number.isFinite(m) && m > 0 ? m / 60 + ' 小时' : '当前周期'
function usageItem(b) {
  const u = state.usage[b]
  const name = title(b)
  if (!u)
    return `<span class="qs-item"><span class="qs-label">${name}<b>…</b></span><span class="bar skel"></span></span>`
  if (u.error)
    return `<span class="qs-item is-error"><span class="qs-label">${name}<b>失败</b></span><span class="bar"><i style="width:0"></i></span></span>`
  const { week, shown, warn } = summary(u)
  const flag = warn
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
          .map((w) => {
            const value = pct(w.remaining_pct)
            return `<div class="qp-row"><span>${period(Number(w.duration_minutes))}</span><span class="bar ${tone(value)}"><i style="width:${value ?? 0}%"></i></span><b class="${tone(value)}">${value == null ? '—' : value + '%'}</b><small>${esc(resets(w.resets_at))}</small></div>`
          })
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
  return `<section class="qp-sec" data-backend="${esc(b)}"><div class="qp-sec-head">${logo(b)}${title(b)}<small>${esc(meta)}</small></div>${body}</section>`
}
function renderUsage() {
  const bad = engines.some((b) => state.usage[b]?.error)
  const card = $('#usage')
  card.innerHTML = `${icon('barChart')}${engines.map(usageItem).join('')}<span class="${bad ? 'alert' : 'chev'}">${icon(bad ? 'alert' : 'chevronDown')}</span>`
  const said = engines.map((b) => {
    const u = state.usage[b]
    if (!u) return title(b) + ' 更新中'
    if (u.error) return title(b) + ' 更新失败'
    const { five, week, warn } = summary(u)
    const head = five == null ? ' 暂无 5 小时数据' : ` 5 小时剩余 ${five}%`
    return title(b) + head + (warn ? `，每周剩余 ${week}%，低于 5 小时剩余` : '')
  })
  card.setAttribute('aria-label', `额度：${said.join('；')}。查看明细`)
  $('#quotaBody').innerHTML = engines.map(usageDetail).join('')
}
// The panel opens upward from the strip, so its height is limited by the space above it.
function placeUsage() {
  const pop = $('#quotaPop'),
    r = $('#usage').getBoundingClientRect()
  const width = Math.min(360, innerWidth - 16)
  pop.style.width = width + 'px'
  pop.style.left = Math.max(8, Math.min(r.left, innerWidth - width - 8)) + 'px'
  pop.style.bottom = innerHeight - r.top + 6 + 'px'
  pop.style.maxHeight = Math.max(120, Math.min(560, r.top - 14)) + 'px'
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
  tree ??= projectTree({ load: (key) => listAgents(key, background), labels })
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
    rail: setRail,
    // Drawers report the project they acted in. Only that project's view follows up.
    created: (key, id) => {
      if (key !== state.key) return false
      tree.clearSearch()
      return navigate(key, id, { mode: 'pick' })
    },
    closed: (key) => key === state.key && navigate(key, null, { mode: 'list' }),
    // Drawers may act only in the project and navigation they were opened for.
    token: () => nav,
    fresh: (key, token) => token === nav && !navigating && key === state.key,
  }),
  refresh,
  rollback,
  earlier,
  send,
  select,
  menu: () => setRail(!document.body.classList.contains('open')),
  pickOther: () => {
    if (phone()) setRail(true)
    else $('#agents .agent')?.focus()
  },
  stop: () => (navigating ? null : invoke('agent/cancel')),
  newSession: () => changeSession(),
  retry: () => init(),
  retryNav: () => state.trouble?.retry(),
  copy: async ({ id }) => {
    const turns = state.missing ? state.missing.turns : state.turns
    await navigator.clipboard.writeText(turns.find((t) => t.turn_id === id).answer)
    notice('已复制')
  },
  copyCode: async (_, control) => {
    const code = control.closest('.md-code').querySelector('pre').textContent
    await navigator.clipboard.writeText(code.replace(/\n$/, ''))
    control.innerHTML = icon('check')
    control.title = '已复制'
    setTimeout(() => {
      control.innerHTML = icon('copy')
      control.title = '复制代码'
    }, 1500)
    notice('已复制代码')
  },
}
installDrop(actions.addProject, addAndOpen)
document.addEventListener('click', (e) => {
  const control = e.target.closest('[data-action]')
  if (!control) return
  const fn = actions[control.dataset.action]
  if (fn) guarded(() => fn(control.dataset, control), control.tagName === 'BUTTON' ? control : null)
})
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    // An open quota panel closes first; the rail stays.
    if ($('#quotaPop').matches(':popover-open')) return
    if (document.body.classList.contains('open')) setRail(false)
  }
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName)
  if (e.key === '/' && !typing && !$('#drawer').open) {
    e.preventDefault()
    if (phone()) setRail(true, false)
    $('#filter').focus()
  }
})
$('#quotaPop').addEventListener('beforetoggle', (e) => {
  const open = e.newState === 'open'
  $('#usage').setAttribute('aria-expanded', open)
  if (open) placeUsage()
})
// Long messages fold by their height, which follows the width of the thread: a new width
// measures the shown turns again.
let measuring = 0
window.addEventListener('resize', () => {
  if ($('#quotaPop').matches(':popover-open')) placeUsage()
  if (!phone() && document.body.classList.contains('open')) setRail(false, false)
  clearTimeout(measuring)
  measuring = setTimeout(() => {
    if (shown().length && (state.missing || current())) steady(() => renderTurns(shown(), shownAgent()))
  }, 150)
})
// Every history step starts a new navigation, even back to the committed project:
// it must void any slower navigation still in flight.
window.addEventListener('popstate', () => {
  const key = new URLSearchParams(location.search).get('project') || history.state?.project
  if (key) go(key, false)
})
// Trace controls: a card head opens or closes its card, a row its detail (one per turn), 显示全部
// shows a cut part in full, the copy button copies the whole result. Only that turn repaints.
thread.addEventListener('click', (e) => {
  const bar = e.target.closest('[data-fold-for]')
  if (bar) return unfold(bar)
  const control = e.target.closest('[data-trace]')
  const id = control?.closest('.turn')?.dataset.turn
  const m = id && (state.missing ? state.missing.turns : state.turns).find((t) => t.turn_id === id)
  if (!m) return
  const { trace: act, key } = control.dataset
  const view = seen(id)
  if (act === 'copy') {
    const output = entryOf(m, key)?.output || ''
    return guarded(async () => {
      await navigator.clipboard.writeText(output)
      notice(`已复制 ${size(output)}`)
    })
  }
  if (act === 'card') view.cards.set(key, control.getAttribute('aria-expanded') !== 'true')
  if (act === 'row') {
    view.row = view.row === key ? null : key
    // Opening a row is the reader's choice for its card too: when the turn ends, a live card
    // with a row the reader opened stays open, with its detail and focus.
    if (view.row) view.cards.set(control.closest('.proc').dataset.key, true)
  }
  if (act !== 'all') return paintTurn(m, false)
  // The 显示全部 button is gone; the full part takes the focus. A reader at its end stays at
  // the end, one at its start stays there.
  const box = () => thread.querySelector(`[data-box="${CSS.escape(key)}"]`)
  const end = box() && atEnd(box())
  view.full.add(key)
  paintTurn(m, false)
  if (end) box().scrollTop = box().scrollHeight
  box()?.focus()
})
// Open or close a long message; the bar keeps the focus. Closing keeps the bar where it was on
// screen, opening keeps the start of the message where it was.
function unfold(bar) {
  const m = shown().find((t) => t.turn_id === bar.dataset.turnOf)
  if (!m) return
  const open = bar.getAttribute('aria-expanded') !== 'true'
  const fixed = () => (open ? document.getElementById(bar.getAttribute('aria-controls')) : bar)
  const top = fixed()?.getBoundingClientRect().top
  choose(m.turn_id, bar.dataset.foldFor, open)
  paintTurn(m, false)
  const now = fixed()
  if (now?.isConnected && top !== undefined) thread.scrollTop += now.getBoundingClientRect().top - top
}
// Moving the focus into the hidden part of a closed message (a link, a code copy button)
// opens it.
thread.addEventListener('focusin', (e) => {
  const part = e.target.closest('.folded')
  if (!part || e.target.getBoundingClientRect().bottom <= part.getBoundingClientRect().bottom) return
  const bar = thread.querySelector(`[aria-controls="${CSS.escape(part.id)}"]`)
  if (bar) unfold(bar)
})
// An image that loads makes its message taller: a message measured short is measured again
// and folds once it passes its limit.
thread.addEventListener(
  'load',
  (e) => {
    const part = e.target.tagName === 'IMG' && e.target.closest('[data-fold]')
    const m = part && shown().find((t) => t.turn_id === part.closest('.turn')?.dataset.turn)
    if (m && forget(part.dataset.fold)) steady(() => paintTurn(m, false))
  },
  true,
)
// An https image that fails to load shows its address instead, now and in later repaints.
thread.addEventListener(
  'error',
  (e) => {
    const img = e.target
    if (img.tagName !== 'IMG' || !img.closest('.a.md')) return
    imageFailed(img.getAttribute('src'))
    img.replaceWith(imageGap(document, img.getAttribute('src')))
  },
  true,
)
draft.oninput = () => setDraft(draft.value)
draft.onkeydown = (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    if (!$('#send').disabled) guarded(send, $('#send'))
  }
}
init().catch((e) => {
  put(
    thread,
    `<div class="center"><div class="box error">${esc(e.message)} ${button('retry', '重试', 'refresh', 'line small')}</div></div>`,
  )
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
setInterval(() => {
  if (!document.hidden && !$('#drawer').open) poll()
}, 2500)
setInterval(() => {
  if (!document.hidden) stream()
}, 700)
setInterval(() => {
  if (!document.hidden && tree) tree.refreshOpen()
}, 30 * 1000)
