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
import { behind, imageFailed, imageGap, keepOnly, markdown, overdue } from './markdown.js'
import { drawers } from './drawers.js'
import { entryOf, layout, size, traceHTML } from './trace.js'
import { choose, forget, keepOnly as keepFolds, measure, partHTML, resize, setNewest } from './fold.js'
import { RESTART, TITLE_RETRY, asked, begin, commit, connect, halt, land, queue, retry, scope } from './live.js'
import { slashMenu } from './slash.js'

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
// A session opens with its newest 20 turns; 显示更早 adds the 20 before the oldest shown.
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
  turns: [], // the newest turns of the session, WINDOW when it opens, and earlier pages above
  older: 0, // how many of `turns`, from the start, came from earlier pages
  more: false, // earlier turns exist
  earlier: null, // loading earlier turns: { loading } while it runs, { error } when it failed
  drafts: new Map(JSON.parse(sessionStorage.getItem('agent-hub:drafts') || '[]')),
  last: new Map(),
  usage: {},
}
let tree
// `nav` counts foreground navigations. Live updates read it but never change it, so they
// can never void a navigation.
let nav = 0,
  navigating = false,
  refreshing = false,
  lastRefresh = 0
const current = () => state.current
const invoke = (path, params = {}) =>
  call(path, current().backend, { agent_id: current().agent_id, ...params })
const main = $('main')
const draft = $('#draft')
const thread = $('#thread')
const phone = () => matchMedia('(max-width: 640px)').matches
// Slash commands (L3 §4.1): the list above the draft shows what agent/commands answered for
// the shown agent, asked each time the list opens. It is for display only; the server decides
// on send. The last answer stays shown while the next one loads; another agent starts empty.
const commands = { req: 0, snapshot: null, loading: false, error: null }
const slash = slashMenu({
  draft,
  pop: $('#slash'),
  need: () => askCommands(),
  write(text) {
    setDraft(text)
    draft.focus()
    draft.setSelectionRange(text.length, text.length)
  },
})
const paintSlash = () =>
  slash.show({ backend: current()?.backend, snapshot: commands.snapshot, loading: commands.loading, error: commands.error })
// Another agent shows: its list is not known yet, and replies asked for the last one drop.
function forgetCommands() {
  Object.assign(commands, { req: commands.req + 1, snapshot: null, loading: false, error: null })
  paintSlash()
}
async function askCommands() {
  const a = current()
  if (!a || commands.loading) return
  const req = ++commands.req
  Object.assign(commands, { loading: true, error: null })
  paintSlash()
  let snapshot = commands.snapshot,
    error = null
  try {
    const res = await call('agent/commands', a.backend, { agent_id: a.agent_id }, state.key)
    snapshot = { commands: res.commands, unsupported_commands: res.unsupported_commands }
  } catch (e) {
    error = e.message
  }
  if (req !== commands.req) return
  Object.assign(commands, { snapshot, error, loading: false })
  paintSlash()
}
const project = (key) => state.projects.find((p) => p.key === key) || { name: key, folder: '' }
const here = () => project(state.key)
// Search and lazy branches share at most four agent list requests at a time.
const background = limiter(4)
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
  slash.paint()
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
    <div class="tools-r"><span id="ctx" class="ctx" role="meter" aria-label="上下文占用" aria-valuemin="0" aria-valuemax="100" hidden></span><select id="session" aria-label="选择会话" ${running ? 'disabled' : ''}>${sessions.items.map((s) => option(s.session_id, s.title === 'New session' ? '新会话' : s.title, state.session)).join('')}</select>
    ${button('newSession', '', 'plus', 'icon new', 'aria-label="新建会话" title="新建会话"')}
    ${button('details', '', 'sliders', 'icon details', 'aria-label="Agent 详情" title="Agent 详情"')}</div><span class="br"></span>`,
  )
  $('#session').onchange = () => guarded(() => changeSession($('#session').value))
  renderContext()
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
// How full the session's context is, from the newest turn that reports usage: {used, size} in
// tokens. A usage without a size has nothing to measure against, and nothing shows.
const tokens = (n) => (n >= 999_500 ? `${+(n / 1e6).toFixed(1)}M` : n >= 1000 ? `${Math.round(n / 1000)}k` : String(n))
function renderContext() {
  const el = $('#ctx')
  if (!el) return
  const u = state.turns.findLast((t) => t.usage)?.usage
  el.hidden = !(u?.size > 0 && u.used >= 0)
  if (el.hidden) return
  const pct = Math.round((u.used / u.size) * 100)
  const level = pct >= 90 ? 'danger' : pct >= 70 ? 'warn' : ''
  const full = `${u.used.toLocaleString('en-US')} / ${u.size.toLocaleString('en-US')} tokens`
  el.className = `ctx ${level}`
  el.title = `上下文已用 ${full}（${pct}%）`
  el.setAttribute('aria-valuenow', Math.min(pct, 100))
  el.setAttribute('aria-valuetext', `${pct}%，已用 ${full}`)
  put(
    el,
    `<span class="bar ${level}"><i style="width:${Math.min(pct, 100)}%"></i></span><b>${pct}%</b><span class="of">· ${tokens(u.used)} / ${tokens(u.size)}</span>`,
  )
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
// A compacted context is a divider, not a reply: the turns before it stay readable.
function compactHTML(m) {
  const from = sourceOf(m)
  const who = from === 'mcp' ? 'MCP 调用' : from === 'console' ? '你（控制台）' : ''
  const when = [who, time(m.created_at)].filter(Boolean)
  const meta = `<small>${when.map((x) => '· ' + esc(x)).join(' ')}</small>`
  const say =
    m.status === 'running'
      ? '<span class="spin" aria-hidden="true"></span>正在压缩上下文…'
      : m.status === 'completed'
        ? `${icon('layers')}上下文已压缩${meta}`
        : `${icon('alert')}压缩未完成：${esc(m.error?.message || m.error || labels[m.status] || m.status)}${meta}`
  return `<article class="turn compact${m.status === 'running' ? ' live' : ''}" data-turn="${esc(m.turn_id)}">
    <div class="sl-compact${m.status === 'running' || m.status === 'completed' ? '' : ' bad'}" role="note" title="之前的对话仍可查看，之后只带着压缩后的摘要继续">${say}</div></article>`
}
// The command of a /review prompt stands out from its arguments.
function askHTML(m) {
  const cmd = m.action === 'review' && /^(\/\S+)([\s\S]*)$/.exec(m.prompt || '')
  return cmd ? `<code class="sl-tok">${esc(cmd[1])}</code>${esc(cmd[2])}` : esc(m.prompt)
}
// Replies render as filtered Markdown. The prompt stays plain text. Each part of a turn has a
// fixed data-part, so a live update matches parts by name, not by position. A long prompt or
// reply folds (fold.js). 回退 shows while the agent is idle, where the server says the turn can
// be undone (AGY never, decision #26; a turn inherited by a fork never). A turn that came live
// does not say yet (the turn events lack it until L3-3) and keeps the rule before it: Codex can.
// The server checks again on 回退.
function turnHTML(m, a, rewindable) {
  if (m.action === 'compact') return compactHTML(m)
  const id = esc(m.turn_id)
  const running = m.status === 'running'
  const { trace, answer } = layout(m)
  const from = sourceOf(m)
  const rewind =
    rewindable && a.status === 'idle' && (m.rollbackable ?? a.backend !== 'agy')
      ? button('rollback', '回退', 'history', '', `data-id="${id}" title="回到这条消息之前"`)
      : ''
  const user =
    m.action === 'send' || m.action === 'review'
      ? `<div class="meta" data-part="from">${sender(m)}<small>${esc(time(m.created_at))}</small>${rewind}</div>
      ${partHTML(m, {
        kind: 'ask',
        key: m.turn_id + ':ask',
        tag: 'p',
        cls: 'q user' + (from ? ' ' + from : ''),
        name: ['data-part', 'ask'],
        inner: askHTML(m),
        chars: (m.prompt || '').length,
      })}`
      : ''
  // A failed turn keeps the answer it already wrote; the error shows below it.
  const body =
    (answer
      ? partHTML(m, {
          kind: 'answer',
          key: m.turn_id + ':answer',
          tag: 'div',
          cls: 'a md',
          name: ['data-part', 'answer'],
          inner: markdown(m.turn_id, answer, running),
          chars: answer.length,
        })
      : '') +
    (m.error ? `<p class="a error" data-part="error">${esc(m.error.message || m.error)}</p>` : '') +
    (running && !m.answer && !m.error && !trace.length
      ? '<p class="a pending" data-part="pending">正在处理…</p>'
      : '')
  return `<article class="turn${running ? ' live' : ''}" data-turn="${id}">${user}<div class="meta" data-part="by">${logo(a.backend)}<b>${esc(a.name)}</b>
      <small>${m.action === 'review' ? '代码审查 · ' : ''}${esc(labels[m.status] || m.status)}</small>
      ${m.answer ? button('copy', '复制', 'copy', '', `data-id="${id}"`) : ''}</div>
      ${trace.length ? `<div class="trace" data-part="tools">${traceHTML(m, seen(m.turn_id), trace)}</div>` : ''}${body}</article>`
}
// Results of /model and /mcp: shown once, in the session they ran in, after the turn that was
// last then. They live in this page only. /model shows the configured model, not what a running
// thread uses; a listed model fills /model in.
let results = [],
  resultCount = 0
const unset = (v, say) => (v ? esc(v) : say)
function modelHTML(d, summary) {
  if (d.mode !== 'get')
    return `<p class="sl-sum">${esc(summary)}</p><dl class="sl-kv"><dt>之前</dt><dd><code>${unset(d.previous_configured_model, '跟随目录默认')}</code> · ${unset(d.previous_configured_effort, '模型默认')}</dd></dl>`
  const rows = (d.models || []).map((m) => {
    const on = m.id === d.configured_model
    return `<button type="button" class="${on ? 'on' : ''}" data-action="useCommand" data-text="/model ${esc(m.id)} " title="填入 /model ${esc(m.id)}">
<span class="sl-mark">${on ? icon('check') : ''}</span><code>${esc(m.id)}</code><span>${esc(m.label)}${m.is_default ? ' · 默认' : ''}</span><small>${esc((m.efforts || []).join(' / '))}</small></button>`
  })
  return `<dl class="sl-kv"><dt>配置</dt><dd><code>${unset(d.configured_model, '跟随目录默认')}</code> · ${unset(d.configured_effort, '模型默认')}</dd></dl>
<div class="sl-models">${rows.join('')}</div>`
}
function mcpHTML(d, summary) {
  const rows = (d.servers || []).map(
    (x) => `<tr><td><code>${esc(x.name)}</code></td><td>${unset(x.runtime_status, '—')}</td>
<td>${x.live_tools ? `${x.live_tools.length} 个工具` : x.tools_error ? `<span class="error">${esc(x.tools_error)}</span>` : '—'}</td><td>${unset(x.auth_status, '')}</td></tr>`,
  )
  return `<p class="sl-sum">${esc(summary)}</p>${rows.length ? `<div class="sl-scroll"><table class="sl-mcp"><tbody>${rows.join('')}</tbody></table></div>` : ''}`
}
function resultHTML(r) {
  const name = `/${r.command}${r.args ? ' ' + r.args : ''}`
  return `<section class="sl-fb" data-part="result:${r.id}" aria-label="${esc(name)} 的结果">
<div class="meta"><span class="sl-ico">${icon(r.command === 'mcp' ? 'plug' : 'sliders')}</span><b><code>${esc(name)}</code></b><small>仅本次显示</small>
${button('dropResult', '', 'close', 'icon sl-close', `data-id="${r.id}" aria-label="关闭这条结果" title="关闭这条结果"`)}</div>
${r.command === 'model' ? modelHTML(r.data, r.summary) : mcpHTML(r.data, r.summary)}</section>`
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
  // Each result follows the turn it came after; one whose turn is gone goes last.
  const cards = state.missing ? [] : results.filter((r) => r.session === state.session)
  const after = (id) => cards.filter((r) => r.after === id).map(resultHTML).join('')
  // An empty session shows its results, or else what to do first.
  if (!items.length) {
    const hint = state.missing ? '没有可显示的对话记录。' : '输入第一条消息，开始这段会话。'
    put(
      thread,
      cards.length
        ? cards.map(resultHTML).join('')
        : `<div class="center"><div class="box">${logo(a.backend)}<h2>${esc(a.name)}</h2>
    <p class="muted">${hint}</p></div></div>`,
    )
    return
  }
  setNewest(items.at(-1).turn_id)
  const html =
    (state.more && !state.missing ? earlierHTML() : '') +
    after(null) +
    items.map((m) => turnHTML(m, a, !state.missing) + after(m.turn_id)).join('') +
    cards.filter((r) => r.after !== null && !ids.has(r.after)).map(resultHTML).join('')
  if (painted.get(thread) === html) return
  painted.set(thread, html)
  paintedTurns.clear()
  patch(thread, html, true)
  fill()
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
// An event that changes nothing shown leaves the turn as it is, its caret too.
const paintedTurns = new Map()
function paintTurn(m, follow = true) {
  const el = thread.querySelector(`.turn[data-turn="${CSS.escape(m.turn_id)}"]`)
  if (!el) return
  const bottom = follow && nearBottom()
  if (follow) hold(el)
  const html = turnHTML(m, shownAgent(), !state.missing)
  if (paintedTurns.get(m.turn_id) === html) return
  paintedTurns.set(m.turn_id, html)
  patch(el, html, follow, true)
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

// ---------- Live data (L2 contract §5, §6) ----------
// One event stream. Snapshots load into scopes: the agent lists of each (project, backend) the
// page keeps current (the current project and the open branches of the tree), and the shown
// agent's sessions and turns. A snapshot is anchored at its sync_seq; only events after it
// apply, and events that arrive while it loads wait for it.
const lists = new Map()
function listOf(key, backend) {
  const k = key + '\0' + backend
  if (!lists.has(k)) lists.set(k, scope({ key, backend, seq: -1, agents: null }))
  return lists.get(k)
}
const conv = scope({
  key: null,
  id: null,
  backend: null,
  meta: null, // the target's name and backend, for a view lost before it loaded
  session: null,
  msgSeq: -1,
  sessionSeq: -1,
  titleGen: 0,
  titleTimer: null,
})
let stream = null
function stopTitles() {
  clearTimeout(conv.titleTimer)
  conv.titleTimer = null
}
// The stream follows one view: the summaries of every project, and the turns and sessions of
// `agent`. Every timer of the old stream stops. A new target clears what the conversation
// owned; the same agent again keeps its last view until the new snapshot.
function watch(key, agent = null) {
  stream?.close()
  stopRestart()
  const id = agent?.agent_id || null
  const s = { key, id, boot: null, epoch: 0, loading: false }
  for (const l of lists.values()) halt(l)
  stopTitles()
  if (conv.key !== (id && key) || conv.id !== id) {
    Object.assign(conv, { session: null, msgSeq: -1, sessionSeq: -1 })
    forgetCommands()
  }
  begin(conv)
  conv.titleGen++
  Object.assign(conv, {
    key: id && key,
    id,
    backend: agent?.backend || null,
    meta: id ? { agent_id: id, name: agent.name || id, backend: agent.backend || '' } : null,
    state: 'unsynced',
    attempt: 0,
  })
  const url = id
    ? `/api/events?project=${encodeURIComponent(key)}&agent_id=${encodeURIComponent(id)}`
    : '/api/events'
  Object.assign(s, connect(url, (type, data) => stream === s && heard(s, type, data)))
  stream = s
  return s
}
// A snapshot came from another server instance than the stream (one restarted between them):
// a new stream, then new snapshots. While they keep differing, each new stream waits longer.
// A snapshot that matches its stream clears the wait (takeList, takeConversation); a stream
// that connects again loads everything anew, in place of a pending restart.
let restarts = 0,
  restartTimer = 0
function restart() {
  if (restartTimer) return
  const wait = RESTART[Math.min(restarts++, RESTART.length - 1)]
  restartTimer = setTimeout(() => watch(state.key, current()), wait)
}
function stopRestart() {
  clearTimeout(restartTimer)
  restartTimer = 0
}
function heard(s, type, data) {
  if (type === 'connected' || type === 'resync') {
    if (type === 'connected') Object.assign(s, { boot: data.boot_id, from: data.seq })
    stopRestart()
    s.epoch++
    // A navigation loads the view it opened the stream for, and again if it reconnected meanwhile.
    return resync(s.loading ? s.key : null)
  }
  if (!s.boot || data.boot_id !== s.boot) return
  if (type === 'agent.updated') {
    const l = lists.get(data.project_key + '\0' + data.backend)
    if (l?.state === 'synced') {
      applyList(l, data)
      showList(l.key)
    } else if (l) queue(l, data)
    return
  }
  if (data.project_key !== conv.key || data.agent_id !== conv.id) return
  if (conv.state === 'synced') applyConv(type, data)
  else queue(conv, { type, data })
}
// After a (re)connect or a resync request every kept scope loads again. Lists of closed
// branches are dropped; a branch loads again when it opens.
function resync(loading = null) {
  for (const [k, l] of lists) {
    if (l.key === loading) continue
    if (l.key === state.key || tree.isOpen(l.key)) syncList(l)
    else {
      halt(l)
      lists.delete(k)
    }
  }
  if (!loading && conv.id) syncConversation()
}

async function syncList(l) {
  const s = stream,
    gen = begin(l)
  let res
  try {
    res = await call('agent/list', l.backend, {}, l.key)
  } catch (e) {
    if (gen !== l.gen || s !== stream) return
    if (!l.attempt && l.key === state.key) notice(e.message, true)
    return retry(l, () => syncList(l))
  }
  if (gen !== l.gen || s !== stream) return
  if (res.boot_id !== s.boot) return restart()
  takeList(l, res)
  showList(l.key)
}
// A list snapshot anchors its scope; the events that waited for it apply on top.
function takeList(l, res) {
  restarts = 0
  l.agents = res.agents
  l.seq = res.sync_seq
  const pending = commit(l)
  if (!pending) return void syncList(l)
  for (const e of pending) applyList(l, e)
}
function applyList(l, e) {
  if (e.seq <= l.seq) return
  l.seq = e.seq
  const old = l.agents.find((a) => a.agent_id === e.agent_id)
  const rest = l.agents.filter((a) => a !== old)
  if (e.deleted || e.closed) return void (l.agents = rest)
  const { boot_id, seq, project_key, deleted, closed, ...summary } = e
  l.agents = [...rest, { ...old, ...summary }]
}
// Both lists of a project, once both are known, go to the tree; for the current project also
// to the page.
function showList(key) {
  const ls = engines.map((b) => lists.get(key + '\0' + b))
  if (ls.some((l) => !l?.agents)) return
  const agents = ls.flatMap((l) => l.agents)
  tree.update(key, agents)
  if (key !== state.key) return
  state.agents = agents
  if (!current() && !state.missing) return paint()
  for (const l of ls) if (current() && l.state === 'synced') track(l)
}
// The shown agent follows its summary: closed or deleted elsewhere it is lost, and another
// active session loads the conversation again.
function track(l) {
  const a = current()
  if (l.backend !== a.backend || conv.id !== a.agent_id) return
  const fresh = l.agents.find((x) => x.agent_id === a.agent_id)
  if (!fresh) return lost()
  const head = (x) => JSON.stringify([x.status, x.conflict, x.name, x.model])
  const turn = (x) => JSON.stringify([x.status, x.active_turn_id, x.last_finished_at])
  state.current = fresh
  if (head(a) !== head(fresh)) header(state.sessions)
  if (a.status !== fresh.status) renderTurns(state.turns)
  if (fresh !== a && turn(fresh) === turn(a)) settingsAgain()
  if (
    conv.state === 'synced' &&
    fresh.active_session_id !== conv.session &&
    l.seq > Math.min(conv.sessionSeq, conv.msgSeq)
  )
    syncConversation(fresh.active_session_id)
}
// The settings shown (state.operator) have no place in the stream. Every read, the page's and
// the drawers', is numbered when asked and only the newest asked lands: a later one may follow
// a change. A read overtaken that way is dropped, success or failure; a reader that shows the
// settings (a drawer, `again`) asks again. A save's reply is the newest of all and overtakes
// every read in flight, and entering a project overtakes the reads of the one left.
const settings = { asked: 0 }
function takeSettings(res) {
  state.operator = res
  if (current() && state.sessions) header(state.sessions)
}
async function readSettings(key, again = false) {
  for (;;) {
    const mark = ++settings.asked
    let res, error
    try {
      res = await post('operator/settings', {}, key)
    } catch (e) {
      error = e
    }
    // The caller's project is gone: its view drops the reply.
    if (key !== state.key || mark === settings.asked) {
      if (error) throw error
      if (key === state.key) takeSettings(res)
      return res
    }
    if (!again) return null
  }
}
async function saveSettings(key, value) {
  const res = await post('operator/settings', { settings: value }, key)
  settings.asked++
  if (key === state.key) takeSettings(res)
  return res
}
// The server sends no event when the settings change; it sends every agent's summary again. So
// a new summary of the shown agent that starts or ends no turn loads the settings again, for
// the policy button. A failure leaves them.
const settingsAgain = () => readSettings(state.key).catch(() => {})
// The shown agent was closed or deleted, or vanished before its view loaded. Its last view
// stays read-only, never another agent's turns, and the stream lets go of its turns.
function lost() {
  const owned = current()?.agent_id === conv.id ? current() : null
  const agent = owned ||
    conv.meta || { agent_id: conv.id || '', name: conv.id || '未知 Agent', backend: conv.backend || '' }
  try {
    lose(agent, owned && conv.session ? state.turns : [])
  } finally {
    watch(state.key, null)
  }
}

// Turns load as an outline, their calls without arguments and results (contract §6.2). Each
// turn's trace sits at `traceSeq`, the place of what wrote it last: the reply it came in, or
// the trace event applied since.
const outline = (items, seq) => {
  for (const m of items) {
    m.traceSeq = seq
    if (m.trace?.some((t) => t.kind !== 'message')) m.lite = true
  }
  return items
}
// The newest page of the active session and the session list. A first look at an agent names
// no session; the server answers with the active one (contract §5.1). The page holds the newest
// WINDOW turns, or for the same session (`keep`) as many as came after earlier pages.
async function snapshot(key, agent, keep = null, session = null) {
  const params = { agent_id: agent.agent_id }
  const limit = Math.min(10000, Math.max(WINDOW, keep?.count || 0))
  for (let tries = 0; tries < 3; tries++) {
    const page = { ...params, ...(session ? { session_id: session } : {}), limit, include_trace: 'outline' }
    const [sessions, history] = await Promise.all([
      call('session/list', agent.backend, params, key),
      call('agent/messages', agent.backend, page, key),
    ])
    if (sessions.active_session_id === history.session_id) {
      const items = outline(history.items, history.sync_seq)
      const shown = history.session_id === keep?.session ? items : items.slice(-WINDOW)
      const boot = sessions.boot_id === history.boot_id ? history.boot_id : null
      return {
        sessions,
        history: { ...history, items: shown, more: history.has_more || shown.length < items.length },
        boot,
      }
    }
    session = sessions.active_session_id
  }
  throw Error('会话正在切换，请稍后重试')
}
// The conversation loads again from its newest page; pages loaded with `before` are dropped
// (contract §6.4) and the turns after them stay.
async function syncConversation(session = null) {
  if (!conv.id || !conv.backend) return
  const s = stream,
    gen = begin(conv)
  conv.titleGen++
  stopTitles()
  const owned = current()?.agent_id === conv.id && conv.session
  const keep = owned ? { session: conv.session, count: state.turns.length - state.older } : null
  let view
  try {
    view = await snapshot(conv.key, { agent_id: conv.id, backend: conv.backend }, keep, session)
  } catch (e) {
    if (gen !== conv.gen || s !== stream) return
    if (e.code === 'AGENT_NOT_FOUND') return lost()
    if (!conv.attempt) notice(e.message, true)
    return retry(conv, () => syncConversation())
  }
  if (gen !== conv.gen || s !== stream) return
  if (view.boot !== s.boot) return restart()
  if (!current() || current().agent_id !== conv.id) return
  showConversation(view)
  takeConversation(view)
}
function showConversation({ sessions, history }) {
  const switching = state.session !== history.session_id
  if (switching) {
    saveDraft()
    state.session = history.session_id
    setDraft(state.drafts.get(state.session) || '')
    state.earlier = null
  }
  const bottom = nearBottom()
  state.sessions = sessions
  state.turns = history.items
  state.older = 0
  state.more = history.more
  header(sessions)
  renderTurns(state.turns)
  if (bottom || switching) thread.scrollTop = thread.scrollHeight
}
// The conversation snapshot anchors its scope; the events that waited for it apply on top.
function takeConversation({ sessions, history }) {
  restarts = 0
  conv.session = history.session_id
  conv.sessionSeq = sessions.sync_seq
  conv.msgSeq = history.sync_seq
  const pending = commit(conv)
  if (!pending) return void syncConversation()
  const gen = conv.gen
  for (const { type, data } of pending) {
    if (gen !== conv.gen || conv.state !== 'synced') return
    applyConv(type, data)
  }
  // A list newer than both snapshots names another active session.
  const a = current(),
    l = lists.get(conv.key + '\0' + conv.backend)
  if (
    gen === conv.gen &&
    a?.agent_id === conv.id &&
    l?.state === 'synced' &&
    a.active_session_id !== conv.session &&
    l.seq > Math.min(conv.sessionSeq, conv.msgSeq)
  )
    return void syncConversation(a.active_session_id)
  if (gen === conv.gen) fill()
}
// Whether a turn can be undone, as far as the event says (L3 §4.2: inherited, rollbackable).
const undoable = (e) => Object.fromEntries(['inherited', 'rollbackable'].filter((k) => Object.hasOwn(e, k)).map((k) => [k, e[k]]))
function applyConv(type, e) {
  if (type === 'session.changed') {
    if (e.reason === 'titled') return void (e.seq > conv.sessionSeq && titles(e.seq))
    if (e.seq > Math.min(conv.sessionSeq, conv.msgSeq)) syncConversation()
    return
  }
  if (e.session_id !== conv.session || e.seq <= conv.msgSeq) return
  conv.msgSeq = e.seq
  if (type === 'turn.started') {
    if (!state.turns.some((t) => t.turn_id === e.turn_id)) {
      const bottom = nearBottom()
      const { turn_id, session_id, action, prompt, source, created_at } = e
      const head = { turn_id, session_id, action, prompt, source, created_at, status: 'running', answer: '', ...undoable(e) }
      state.turns.push({ ...head, trace: [], traceSeq: e.seq })
      renderTurns(state.turns)
      if (bottom) thread.scrollTop = thread.scrollHeight
    }
    // Compacting drops the pages loaded with `before` (contract §6.4).
    if (e.action === 'compact') syncConversation()
    return
  }
  const turn = state.turns.find((t) => t.turn_id === e.turn_id)
  if (!turn) return void syncConversation()
  if (type === 'turn.delta') turn.answer = (turn.answer || '') + e.delta
  else if (type === 'turn.answer') turn.answer = e.answer
  else if (type === 'turn.trace') {
    // A whole trace loaded after this event holds it already (whole).
    if (e.seq > turn.traceSeq) {
      turn.trace ??= []
      if (e.index < 0 || e.deleteCount < 0 || e.index + e.deleteCount > turn.trace.length)
        return void syncConversation()
      turn.trace.splice(e.index, e.deleteCount, ...e.entries)
      turn.traceSeq = e.seq
    }
    // Codex changes its candidate reply and the trace in one step: one event, one paint.
    if (Object.hasOwn(e, 'answer')) turn.answer = e.answer
  } else if (type === 'turn.finished') {
    const { status, answer, usage, error, workspace_changed, workspace_note, finished_at } = e
    Object.assign(turn, { status, answer, usage, error, workspace_changed, workspace_note, finished_at }, undoable(e))
    renderContext()
    if (turn.action === 'compact') return void syncConversation()
  }
  repaint(turn)
}
// A titled session refreshes the session list only. A list that names another active session
// loads the conversation instead. A failed refresh tries again, three times at most.
async function titles(seq, attempt = 0) {
  if (conv.state !== 'synced') return
  const s = stream,
    gen = conv.gen,
    mark = ++conv.titleGen
  stopTitles()
  const mine = () => s === stream && gen === conv.gen && mark === conv.titleGen && conv.state === 'synced'
  let res
  try {
    res = await call('session/list', conv.backend, { agent_id: conv.id }, conv.key)
  } catch {
    if (!mine() || attempt >= TITLE_RETRY.length) return
    conv.titleTimer = setTimeout(() => mine() && titles(seq, attempt + 1), TITLE_RETRY[attempt])
    return
  }
  if (!mine()) return
  if (res.boot_id !== s.boot) return restart()
  if (res.active_session_id !== conv.session) return void syncConversation(res.active_session_id)
  conv.sessionSeq = Math.max(conv.sessionSeq, seq, res.sync_seq)
  state.sessions = res
  header(res)
}
// Live events repaint their turn, once a frame at most.
const dirty = new Set()
let frame = 0
function repaint(m) {
  dirty.add(m.turn_id)
  frame ||= requestAnimationFrame(() => {
    frame = 0
    for (const id of dirty) {
      const turn = state.missing ? null : state.turns.find((t) => t.turn_id === id)
      if (turn) paintTurn(turn)
    }
    dirty.clear()
    catchUp()
  })
}
// A long reply that grows faster than it is parsed shows older text for a moment
// (markdown.js); its newest text shows once the pause is over, even when no event follows.
let lag = 0
function catchUp() {
  clearTimeout(lag)
  const late = () =>
    state.missing ? [] : state.turns.filter((m) => m.status === 'running' && behind(m.turn_id, layout(m).answer))
  if (!late().length) return
  lag = setTimeout(() => {
    for (const m of late()) if (overdue(m.turn_id, layout(m).answer)) paintTurn(m)
    catchUp()
  }, 700)
}
// A card that shows its rows (the live card, or one the reader opened) needs its turn's whole
// trace: it loads by turn (contract §6.1) and replaces the outline, unless the trace shown is
// newer: an event or a newer snapshot wrote it after the reply's sync_seq (live.js land). Then
// the reply, or its failure, is dropped and the trace loads again while a card still needs it.
// Traces load only for a conversation in sync, whose turns are the stream's instance; one
// loading again fills its turns once it is (takeConversation). A load in flight holds off
// another for the same turn only in its own view, the stream and connection it was asked on:
// a reply for an earlier view is dropped, since every view fills its own turns.
const filling = new Map()
function fill() {
  if (state.missing || !current() || conv.state !== 'synced') return
  for (const m of state.turns) {
    const v = opened.get(m.turn_id)
    const open = m.status === 'running' || (v && [...v.cards.values()].some(Boolean))
    if (m.lite && open) whole(m.turn_id)
  }
}
async function whole(id) {
  const s = stream,
    busy = filling.get(id)
  if (!s || conv.state !== 'synced' || (busy && busy.s === s && busy.epoch === s.epoch)) return
  const from = asked(s),
    at = state.turns.find((t) => t.turn_id === id)?.traceSeq
  filling.set(id, from)
  let res, error
  try {
    res = await invoke('agent/messages', { session_id: state.session, turn_id: id, include_trace: true })
  } catch (e) {
    error = e
  }
  if (filling.get(id) === from) filling.delete(id)
  if (s !== stream || from.epoch !== s.epoch) return
  if (res && res.boot_id !== s.boot) return restart()
  const m = state.turns.find((t) => t.turn_id === id)
  if (!m?.lite) return
  if (!land(from, stream, m, 'traceSeq', res ? res.sync_seq : at)) return fill()
  if (error) return notice(error.message, true)
  m.trace = res.items[0].trace || []
  m.lite = false
  paintTurn(m, false)
}

// Fetch the view of a navigation without touching the page. The stream follows the target
// first, so its snapshots are anchored in it (contract §5.2).
// mode 'enter': first visit, fall back to the newest agent.
// mode 'pick': the agent was chosen explicitly and must still exist.
// mode 'list': the lists only.
// Snapshots from another server instance than the stream wait as restart() does before a new
// stream; only a changing list counts against the four tries.
async function look(key, id, mode, mine) {
  let renew = false,
    carried = null,
    tries = 0
  const apart = () => new Promise((done) => setTimeout(done, RESTART[Math.min(restarts++, RESTART.length - 1)]))
  while (tries < 4) {
    const hint = id ? tree.find(key, id) || { agent_id: id } : null
    const reuse = !renew && stream?.key === key && stream.id === id && stream.boot
    const s = reuse ? stream : watch(key, hint)
    renew = false
    s.loading = true
    await s.ready
    if (!mine()) return null
    const epoch = s.epoch,
      ls = engines.map((b) => listOf(key, b)),
      gens = ls.map(begin)
    // Lists loaded for the stream before hold for this one if it missed no event after them:
    // it connected at or before their sync_seq (one sequence per server instance).
    const kept = carried?.boot === s.boot && s.from <= carried.seq
    const res = kept ? carried.res : await Promise.all(engines.map((b) => call('agent/list', b, {}, key)))
    carried = null
    if (!mine()) return null
    // The server restarted after the stream connected.
    if (res.some((r) => r.boot_id !== s.boot)) {
      await apart()
      if (!mine()) return null
      renew = true
      continue
    }
    const agents = res.flatMap((r) => r.agents)
    const view = { key, agents, s, epoch, ls, gens, res }
    let agent = id ? agents.find((a) => a.agent_id === id) : null
    if (!agent && mode === 'enter') agent = [...agents].sort(newestFirst)[0] || null
    if (!agent) return { ...view, agent: null, lost: mode === 'pick' && !!id }
    // The turns of another agent need a stream of their own.
    if (agent.agent_id !== s.id) {
      tries++
      id = agent.agent_id
      carried = { res, boot: s.boot, seq: Math.min(...res.map((r) => r.sync_seq)) }
      continue
    }
    conv.backend = agent.backend
    conv.meta = { agent_id: agent.agent_id, name: agent.name, backend: agent.backend }
    try {
      begin(conv)
      const shot = await snapshot(key, agent)
      if (!mine()) return null
      if (shot.boot !== s.boot) {
        await apart()
        if (!mine()) return null
        renew = true
        continue
      }
      return { ...view, agent, ...shot }
    } catch (e) {
      if (!mine()) return null
      // The agent was closed or deleted between the list and its history.
      if (e.code !== 'AGENT_NOT_FOUND') throw e
      if (mode !== 'enter') {
        const other = (a) => a.agent_id !== agent.agent_id
        const rest = res.map((r) => ({ ...r, agents: r.agents.filter(other) }))
        return { ...view, agents: agents.filter(other), res: rest, agent: null, lost: true }
      }
      tries++
    }
  }
  throw Error('Agent 列表正在变化，请稍后重试')
}
// Commit a fetched view in one step. Then its snapshots anchor the scopes and the events that
// waited for them apply.
function apply(view, gone) {
  const { key, s } = view
  s.loading = false
  state.agents = view.agents
  tree.update(key, view.agents)
  const a = view.agent
  if (view.lost) lose(gone.agent, gone.turns)
  else if (!a) {
    state.current = null
    state.session = null
    state.sessions = null
    tree.setCurrent(key, null)
    paint()
  } else {
    state.current = a
    state.missing = null
    state.last.set(key, a.agent_id)
    tree.setCurrent(key, a.agent_id)
    const { sessions, history } = view
    if (state.session !== history.session_id) {
      saveDraft()
      state.session = history.session_id
      setDraft(state.drafts.get(state.session) || '')
    }
    Object.assign(state, { sessions, turns: history.items, older: 0, more: history.more, earlier: null })
    header(sessions)
    renderTurns(history.items)
    thread.scrollTop = thread.scrollHeight
    takeConversation(view)
  }
  view.ls.forEach((l, i) => stream === s && view.gens[i] === l.gen && takeList(l, view.res[i]))
  if (stream !== s) return
  showList(key)
  if (stream !== s) return
  // Without a shown agent the stream needs no turns.
  if (!current() && s.id) return void watch(key, null)
  if (s.epoch !== view.epoch) resync()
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
    older: 0,
    more: false,
    earlier: null,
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
// A failed navigation keeps the view shown, and the stream goes back to it.
function stay() {
  if (!state.key) {
    stream?.close()
    stream = null
    return
  }
  const id = current()?.agent_id || null
  if (stream?.key === state.key && stream.id === id) {
    stream.loading = false
    return resync()
  }
  watch(state.key, current())
}
// Foreground navigation. Data is fetched first and committed in one step. `landed` settles
// when the newest navigation ends.
let landed = Promise.resolve()
async function navigate(key, id = null, { mode = 'pick', push = true } = {}) {
  const token = ++nav
  let end
  landed = new Promise((resolve) => (end = resolve))
  saveDraft()
  setBusy(true)
  const entering = key !== state.key
  try {
    const [operator, view] = await Promise.all([
      entering || !state.operator ? post('operator/settings', {}, key) : state.operator,
      look(key, id, mode, () => token === nav),
    ])
    if (token !== nav) return false
    const gone = view.lost ? known(key, id) : null
    if (entering) {
      enter(key, push)
      settings.asked++
    }
    // Not entering, settings loaded meanwhile (settingsAgain) are newer than none.
    if (entering || !state.operator) state.operator = operator
    state.trouble = null
    apply(view, gone)
    if (entering) closeDrawers()
    return true
  } catch (e) {
    if (token !== nav) return false
    trouble(e, key, id, () => navigate(key, id, { mode, push }))
    stay()
    return false
  } finally {
    if (token === nav) setBusy(false)
    end()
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
// A drawer opens on the view the page lands on. One asked for while a navigation runs, the
// first one included, waits for it: on the view being replaced it could never act.
let started = null
async function settled() {
  await started?.catch(() => {})
  while (navigating) await landed
}
const remembered = (key) => state.last.get(key) || sessionStorage.getItem('last-agent:' + key)
const go = (key, push = true) => navigate(key, remembered(key), { mode: 'enter', push })
const reload = (id = current()?.agent_id) =>
  navigate(state.key, id || null, { mode: id ? 'pick' : 'list' })
// A branch of the tree loads both lists of its project; while the branch stays open (or is
// the current project) the stream keeps them current.
async function loadProject(key) {
  const s = stream,
    ls = engines.map((b) => listOf(key, b)),
    gens = ls.map(begin)
  const res = await Promise.all(engines.map((b) => background(() => call('agent/list', b, {}, key))))
  const mine = (i) => s && s === stream && gens[i] === ls[i].gen && res[i].boot_id === s.boot
  ls.forEach((l, i) => mine(i) && takeList(l, res[i]))
  return res.flatMap((r, i) => (mine(i) ? ls[i].agents : r.agents))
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
// 显示更早的 20 轮: the 20 turns before the oldest shown (contract §6.1), merged above it; the
// turn at the top keeps its place on screen. Each load holds the row with its own ticket. A
// page belongs to the snapshot it was asked in: one that returns for another view, after the
// conversation loaded again or with the window moved, only gives the row back. A rollback that
// removed its first turn (TURN_NOT_FOUND) drops the earlier pages: the conversation loads again.
// The focus returns to the row only if the reader left it there.
async function earlier() {
  const a = current()
  if (navigating || state.missing || !a || state.earlier?.loading || conv.state !== 'synced') return
  const ticket = { loading: true },
    token = nav,
    s = stream,
    gen = conv.gen,
    session = conv.session,
    first = state.turns[0]?.turn_id
  const row = () => thread.querySelector('.earlier')
  const focus = document.activeElement
  const held = !focus || focus === document.body || !!row()?.contains(focus)
  state.earlier = ticket
  renderTurns(state.turns)
  if (held) row()?.focus({ preventScroll: true })
  let reply, error
  try {
    const page = { session_id: session, before: first, limit: WINDOW, include_trace: 'outline' }
    reply = await invoke('agent/messages', page)
  } catch (e) {
    error = e
  }
  // A view that changed (a snapshot) has let go of the row already.
  if (state.earlier !== ticket) return
  const ours = !!row()?.contains(document.activeElement)
  const same =
    token === nav &&
    !navigating &&
    s === stream &&
    gen === conv.gen &&
    session === conv.session &&
    current()?.agent_id === a.agent_id &&
    state.turns[0]?.turn_id === first
  const anchor = thread.querySelector(`.turn[data-turn="${CSS.escape(first)}"]`)
  const gone = same && error?.code === 'TURN_NOT_FOUND'
  state.earlier = same && error && !gone ? { error } : null
  if (same && reply && reply.boot_id !== s.boot) restart()
  else if (same && reply && anchor) {
    const shown = new Set(state.turns.map((t) => t.turn_id))
    const page = outline(reply.items, reply.sync_seq).filter((m) => !shown.has(m.turn_id))
    state.more = reply.has_more
    state.older += page.length
    const top = anchor.getBoundingClientRect().top
    state.turns = [...page, ...state.turns]
    renderTurns(state.turns)
    thread.scrollTop += anchor.getBoundingClientRect().top - top
  } else {
    if (shownAgent()) renderTurns(shown(), shownAgent())
    if (gone) syncConversation()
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
    s = stream,
    key = state.key,
    id = a.agent_id,
    session = state.session,
    l = lists.get(key + '\0' + a.backend),
    gen = conv.gen,
    from = asked(s)
  // The reply carries no sync_seq: it sits where the list and the conversation were now, if
  // they were in sync.
  const at = {
    list: l?.state === 'synced' ? l.seq : NaN,
    conv: conv.state === 'synced' ? conv.msgSeq : NaN,
  }
  const job = await invoke('agent/send', { prompt, wait: false })
  if (session === state.session && draft.value === prompt) setDraft('')
  if (job.kind === 'command') return commandDone(job, { token, key, id, session })
  const ours =
    token === nav &&
    !navigating &&
    s === stream &&
    key === state.key &&
    session === state.session &&
    current()?.agent_id === id
  if (!ours) return
  // Show the running state and the message at once, each only where the stream wrote nothing
  // since the send was asked (live.js land): it may have started, or even ended, the turn.
  const started = new Date().toISOString()
  const old = l?.agents?.find((x) => x.agent_id === id)
  if (old && lists.get(l.key + '\0' + l.backend) === l && land(from, stream, l, 'seq', at.list)) {
    const running = { ...old, status: 'running', active_turn_id: job.turn_id, active_started_at: started }
    l.agents = l.agents.map((x) => (x === old ? running : x))
    showList(key)
  }
  if (gen !== conv.gen || !land(from, stream, conv, 'msgSeq', at.conv) || state.turns.some((t) => t.turn_id === job.turn_id))
    return
  const turn = { turn_id: job.turn_id, action: job.action || 'send', source: 'console', prompt, status: 'running', created_at: started }
  state.turns = [...state.turns, { ...turn, answer: '', trace: [], traceSeq: at.conv }]
  renderTurns(state.turns)
  thread.scrollTop = thread.scrollHeight
}
// An instant command answers at once and writes no turn (L3 §4.2). /model and /mcp show their
// result once, as a card in the session they ran in. /new, /fork, /undo and /rename change the
// session on the server, and its session.changed brings the page there; /undo also puts the
// prompt back in its session's draft. The reply belongs to the agent and the navigation it was
// sent from, not to a session: the command's own events may have moved the view first.
function commandDone(r, { token, key, id, session }) {
  const shown = token === nav && !navigating && key === state.key && current()?.agent_id === id
  if (r.command === 'undo') state.drafts.set(session, r.data.draft)
  if (r.command === 'model' || r.command === 'mcp') {
    const after = session === state.session ? (state.turns.at(-1)?.turn_id ?? null) : null
    results.push({ ...r, id: `r${++resultCount}`, session, after })
    if (shown && session === state.session) {
      renderTurns(state.turns)
      thread.scrollTop = thread.scrollHeight
    }
    return
  }
  if (!shown) return
  if (r.command === 'undo' && session === state.session) {
    setDraft(r.data.draft)
    draft.focus()
  }
  notice(r.summary)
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
  tree ??= projectTree({ load: loadProject, labels })
  tree.setProjects(registry.projects)
  const start = registry.projects.some((p) => p.key === projectKey) ? projectKey : registry.default
  history.replaceState({ project: start }, '')
  refresh()
  await go(start, false)
}
const drawn = drawers(state, {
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
    readSettings,
    saveSettings,
})
const actions = {
  ...drawn,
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
  dropResult: ({ id }) => {
    results = results.filter((r) => r.id !== id)
    renderTurns(state.turns)
    draft.focus()
  },
  useCommand: ({ text }) => {
    setDraft(text)
    draft.focus()
    draft.setSelectionRange(text.length, text.length)
  },
  retry: () => (started = init()),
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
installDrop(async (...args) => {
  await settled()
  drawn.addProject(...args)
}, addAndOpen)
document.addEventListener('click', (e) => {
  const control = e.target.closest('[data-action]')
  if (!control) return
  const name = control.dataset.action
  const fn = actions[name]
  if (!fn) return
  // A drawer asked for from the page opens once the page lands (settled).
  const wait = name in drawn && !control.closest('#drawer')
  guarded(async () => {
    if (wait) await settled()
    await fn(control.dataset, control)
  }, control.tagName === 'BUTTON' ? control : null)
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
  if (act === 'card' && m.lite && !state.missing) whole(m.turn_id)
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
  if (slash.key(e)) return
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    if (!$('#send').disabled) guarded(send, $('#send'))
  }
}
started = init().catch((e) => {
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
