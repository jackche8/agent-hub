// The slash command list above the composer (L3 template A). It shows what the page hands it:
// the shown agent's command snapshot as the server sent it (L3 contract §4: `commands`,
// `skills_loaded`, `unsupported_commands`), the agent's backend, and whether a request for the
// snapshot is out or failed. The server decides on send what a command is; the list only helps
// to write one. Typing `/` opens it; ↑↓ pick, Enter or Tab fill the command in, Esc closes.
import { esc, icon } from './shared.js'

const SCOPE = { repo: '项目', user: '个人', system: '系统', admin: '管理员' }
const ICON = {
  compact: 'layers',
  review: 'code',
  new: 'plus',
  fork: 'branch',
  undo: 'history',
  model: 'sliders',
  mcp: 'plug',
  rename: 'edit',
}
const iconOf = (c) => icon((c.kind === 'builtin' && ICON[c.name]) || (c.kind === 'skill' ? 'book' : 'chevronRight'))
function label(c) {
  if (c.source === 'codex_builtin') return '内置'
  if (c.source === 'codex_skill') return SCOPE[c.scope] ? `技能 · ${SCOPE[c.scope]}` : '技能'
  return c.source === 'agy_acp' ? 'AGY' : ''
}
const tag = (c) => (label(c) ? `<span class="sl-tag">${label(c)}</span>` : '')
const why = (c) => `<span class="sl-why">${icon('lock')}${esc(c.unavailable_reason)}</span>`
const CLOSE = `<button type="button" class="icon a-x" data-slash="close" aria-label="关闭命令列表" title="关闭（Esc）">${icon('close')}</button>`
const RETRY = `<button type="button" class="icon" data-slash="retry" aria-label="重新读取命令" title="重新读取">${icon('refresh')}</button>`
const KEYS =
  '<span class="sl-keys"><kbd>↑</kbd><kbd>↓</kbd> 选择 <kbd>Enter</kbd> 填入 <kbd>Esc</kbd> 关闭</span><span class="sl-tap">点选填入</span>'
const note = (head, say, extra = '') =>
  `<div class="a-note" role="note">${icon('alert')}<div><b>${head}</b><p>${say}</p></div>${extra}${CLOSE}</div>`
const loading = (say) => `<div class="a-load"><span class="spin"></span>${say}</div>`

// What the draft is: `\/…` is text; `/word` is a command being typed (`list`) or, after a
// space, one with its arguments (`args`). A word followed by another `/` is a path.
function parse(text) {
  if (text.startsWith('\\/')) return { mode: 'text' }
  const m = /^\/([^\s/]*)(\s|$)/.exec(text)
  if (!m) return { mode: null }
  return m[2] ? { mode: 'args', name: m[1] } : { mode: 'list', name: m[1] }
}
// Names starting with the query first, then names holding it, then descriptions; the ones
// that cannot run now go last.
function match(list, q) {
  q = q.toLowerCase()
  const rank = (c) => {
    const n = c.name.toLowerCase()
    return n.startsWith(q) ? 0 : n.includes(q) ? 1 : String(c.description || '').toLowerCase().includes(q) ? 2 : -1
  }
  const found = list
    .map((c, i) => [rank(c), i, c])
    .filter(([r]) => r >= 0)
    .sort((x, y) => x[0] - y[0] || x[1] - y[1])
    .map(([, , c]) => c)
  return [...found.filter((c) => c.available), ...found.filter((c) => !c.available)]
}
const same = (c, name) => c.name.toLowerCase() === name.toLowerCase()
// Codex refuses its own commands that the console does not run (`unsupported_commands`). Say
// so before sending only once the skills are known: a skill of the same name runs instead.
const refused = (snap, name) =>
  snap?.skills_loaded === true &&
  (snap.unsupported_commands || []).includes(name) &&
  !(snap.commands || []).some((c) => c.available && same(c, name))

export function slashMenu({ draft, pop, need, write }) {
  let data = { backend: null, snapshot: null, loading: false, error: null }
  let items = [],
    drawn = '',
    index = 0,
    closed = false,
    asked = false,
    last = null,
    query = null,
    nope = '',
    nopeTimer = null

  const row = (c, i) =>
    `<div class="a-opt${i === index ? ' on' : ''}${nope === c.name ? ' sl-nope' : ''}" id="slash-${i}" role="option" aria-selected="${i === index}" aria-disabled="${!c.available}" data-i="${i}" title="${esc(c.description)}">
<span class="sl-ico">${iconOf(c)}</span><span class="sl-name">/${esc(c.name)}</span>
<span class="a-desc">${c.available ? `${esc(c.description)}${c.argument_hint ? `<code>${esc(c.argument_hint)}</code>` : ''}` : why(c)}</span>${c.source === 'codex_builtin' ? '' : tag(c)}</div>`
  // A request that failed, or Codex skills still loading, show under the list.
  function status() {
    if (data.error) return `<div class="a-load bad">${icon('alert')}<span>读取失败：${esc(data.error)}</span>${RETRY}</div>`
    return data.snapshot.skills_loaded === false ? loading('正在读取技能…') : ''
  }
  function foot() {
    const from = data.backend === 'agy' ? '列表由 AGY CLI 提供，未列出的 /命令也会原样发送' : 'Codex 内置命令与技能'
    return `<div class="a-foot">${KEYS}<span class="a-src">${from}</span>${CLOSE}</div>`
  }
  // A filled-in command: its usage in one line, and what to type next or why it cannot run.
  function usage(c) {
    let say = ''
    if (!c.available)
      say = c.kind === 'skill' ? `${c.unavailable_reason}，发送后按普通文字交给 Codex。` : `${c.unavailable_reason}。`
    else if (!c.argument_hint && c.kind !== 'cli')
      say = c.kind === 'skill' ? '可在后面补充说明，Enter 发送' : '不需要参数，Enter 发送'
    return `<div class="a-sig"><div class="a-sig-head"><span class="sl-ico">${iconOf(c)}</span>
<code><b>/${esc(c.name)}</b>${c.argument_hint ? ' ' + esc(c.argument_hint) : ''}</code>${tag(c)}${CLOSE}</div>
<p class="a-sig-note">${esc(c.description)}</p>${say ? `<p class="a-sig-note${c.available ? '' : ' off'}">${c.available ? '' : icon('lock')}${esc(say)}</p>` : ''}</div>`
  }
  function render(p) {
    if (p.mode === 'text') return note('按普通文字发送', '以 \\/ 开头的内容不当作命令。')
    const snap = data.snapshot
    if (refused(snap, p.name))
      return note(
        `/${esc(p.name)} 是 Codex 原生命令，控制台暂不支持`,
        `发送会被拒绝。要按普通文字发送，在开头加反斜杠：<code>\\/${esc(p.name)}</code>`,
      )
    if (!snap) return data.error ? note('命令列表读取失败', esc(data.error), RETRY) : loading('正在读取命令…')
    if (p.mode === 'args') {
      const c = (snap.commands || []).find((x) => same(x, p.name))
      return c ? usage(c) : ''
    }
    if (!snap.commands)
      return data.backend === 'agy'
        ? note('命令列表在 AGY 启动后提供', '发送第一条消息后即可看到；现在也可以直接输入 /命令，原样交给 AGY。')
        : note('命令列表暂不可用', '可以直接输入 /命令发送。')
    items = match(snap.commands, p.name)
    if (!items.length) {
      const head = p.name ? `没有名为 /${esc(p.name)} 的命令` : '没有可列出的命令'
      const say = data.backend === 'agy' ? '仍会原样交给 AGY CLI 执行。' : '其他以 / 开头的文字按普通消息发送。'
      return note(head, say) + status()
    }
    index = Math.min(index, items.length - 1)
    return `<div class="a-list" id="slashList" role="listbox" aria-label="斜杠命令">${items.map(row).join('')}</div>${status()}${foot()}`
  }
  function paint() {
    const p = parse(draft.value)
    if (draft.value !== last) {
      last = draft.value
      if (!p.mode || draft.value === '/') closed = false
      if (p.name !== query) index = 0
      query = p.name
    }
    const focused = document.activeElement === draft || pop.contains(document.activeElement)
    items = []
    const html = p.mode && !closed && focused && !draft.disabled ? render(p) : ''
    if (html !== drawn) pop.innerHTML = drawn = html
    pop.hidden = !html
    if (items.length) {
      draft.setAttribute('aria-controls', 'slashList')
      draft.setAttribute('aria-activedescendant', `slash-${index}`)
      pop.querySelector('.a-opt.on')?.scrollIntoView({ block: 'nearest' })
    } else {
      draft.removeAttribute('aria-controls')
      draft.removeAttribute('aria-activedescendant')
    }
    // Each time the list opens on a command the page may load the snapshot again, and while
    // it is open with nothing known nor asked for (another agent shows).
    const was = asked
    asked = !!html && p.mode !== 'text'
    if (asked && (!was || (!data.snapshot && !data.loading && !data.error))) need()
  }
  function pick(c) {
    if (!c) return
    // A built-in that cannot run now stays out of the draft; its reason flashes.
    if (!c.available && c.kind !== 'skill') {
      nope = c.name
      clearTimeout(nopeTimer)
      nopeTimer = setTimeout(() => {
        nope = ''
        paint()
      }, 700)
      return paint()
    }
    write(`/${c.name} `)
  }
  // The page passes every key of the draft here first; true means the list took it.
  function key(e) {
    if (e.isComposing || pop.hidden || e.altKey || e.ctrlKey || e.metaKey) return false
    const n = items.length
    if (n && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
      index = (index + (e.key === 'ArrowDown' ? 1 : -1) + n) % n
      paint()
    } else if (n && ((e.key === 'Enter' || e.key === 'Tab') && !e.shiftKey)) pick(items[index])
    else if (e.key === 'Escape') {
      closed = true
      paint()
    } else return false
    e.preventDefault()
    return true
  }
  // Picking with a mouse or a finger keeps the caret in the draft.
  pop.addEventListener('mousedown', (e) => e.target.closest('button, [role="option"]') && e.preventDefault())
  pop.addEventListener('mousemove', (e) => {
    const o = e.target.closest('[role="option"]')
    if (o && Number(o.dataset.i) !== index) {
      index = Number(o.dataset.i)
      paint()
    }
  })
  pop.addEventListener('click', (e) => {
    const o = e.target.closest('[role="option"]')
    if (o) return pick(items[Number(o.dataset.i)])
    const act = e.target.closest('[data-slash]')?.dataset.slash
    if (act === 'close') {
      closed = true
      draft.focus()
      paint()
    } else if (act === 'retry') need()
  })
  draft.addEventListener('focus', paint)
  draft.addEventListener('blur', () => setTimeout(paint))
  return {
    paint,
    key,
    // New data: the snapshot, the backend, and the state of the request for it.
    show(next) {
      data = { ...data, ...next }
      paint()
    },
  }
}
