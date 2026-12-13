import { dot, esc, icon } from './shared.js'
import { partHTML } from './fold.js'
import { markdown } from './markdown.js'

// The trace of one turn (decision #24, template A). Tool calls in a row share one process
// card; a process message (kind "message") ends the card and shows as text. Pure
// presentation: a turn snapshot and what the reader opened go in, HTML comes out, so live
// updates and a later event stream use the same code. A result enters the page only when
// its row is opened.

const labels = {
  running: '运行中',
  completed: '完成',
  failed: '失败',
  error: '失败',
  declined: '已拒绝',
  cancelled: '已取消',
}
const names = {
  commandExecution: '命令',
  fileChange: '改动',
  imageView: '看图',
  imageGeneration: '生成图片',
  sleep: '等待',
}
const web = { search: '搜索', openPage: '打开网页', findInPage: '页内查找' }
// Argument fields that say what a call works on, in order; matched without case.
const paths = ['path', 'file_path', 'filepath']
const subjects = [...paths, 'commandline', 'command', 'cmd', 'pattern', 'query', 'url']
// Long text and diffs: past LINES lines or CHARS characters only the first HEAD and last TAIL
// lines show, at most HEAD_CHARS and TAIL_CHARS characters of them.
const HEAD = 150
const TAIL = 50
const LINES = 400
const CHARS = 200000
const HEAD_CHARS = 40000
const TAIL_CHARS = 16000

// AGY entries have no kind, or "tool".
const agy = (t) => !t.kind || t.kind === 'tool'
export const failed = (t) => t.status === 'failed' || t.status === 'error'
const label = (t) => labels[t.status] || t.status || ''
function parse(text) {
  try {
    const v = JSON.parse(text)
    return v && typeof v === 'object' ? v : null
  } catch {
    return null
  }
}
const field = (o, name) => {
  const k = Object.keys(o).find((k) => k.toLowerCase() === name)
  return k === undefined ? undefined : o[k]
}
const text = (v) => (typeof v === 'string' && v.trim() ? v : typeof v === 'number' ? String(v) : '')
// Older AGY arguments were cut at 4096 characters and are no longer JSON; read a known field.
function loose(raw) {
  for (const k of subjects) {
    const m = new RegExp(`"${k}"\\s*:\\s*"((?:[^"\\\\]|\\\\.)*)`, 'i').exec(raw)
    if (!m) continue
    try {
      return { text: JSON.parse(`"${m[1]}"`), key: k }
    } catch {
      return { text: m[1], key: k }
    }
  }
  return { text: raw, key: '' }
}
// A summary is one line. Most are cut at their end; a path is cut at its start, so its file
// name stays (CSS then fits it from the left as well).
const line = (s, path = false) => {
  const first = String(s ?? '').trim().split('\n')[0]
  if (first.length <= (path ? 240 : 120)) return first
  return path ? '…' + first.slice(-240) : first.slice(0, 120) + '…'
}
// `/bin/bash -lc '…'` shows as the script inside, without the outer quotes.
function unwrap(cmd) {
  const body = /^(?:\/(?:usr\/)?bin\/)?(?:ba|z)?sh -lc\s+([\s\S]*)$/.exec(String(cmd).trim())?.[1]
  if (body === undefined) return String(cmd)
  const q = body[0]
  if (q !== "'" && q !== '"') return body
  return body.endsWith(q) && body.length > 1 ? body.slice(1, -1) : body.slice(1)
}
// A script's summary is its first line that does something: not blank, a comment or `set -…`.
const noise = /^(?:#.*|set(?:\s+(?:[-+]o\s+\w+|[-+]\w+|pipefail))+\s*;?)?$/
const lead = (script) => {
  const lines = String(script).split('\n').map((l) => l.trim())
  return lines.find((l) => !noise.test(l)) ?? lines[0] ?? ''
}
// What a call works on: a known field, else a nested one, else the first plain value.
// An `op` or `action` goes in front. `key` names the field the text came from.
function brief(a) {
  const known = (o) => subjects.map((key) => ({ text: text(field(o, key)), key })).find((h) => h.text)
  const nested = Object.values(a).filter((v) => v && typeof v === 'object' && !Array.isArray(v))
  const op = text(field(a, 'op') ?? field(a, 'action'))
  const plain = [a, ...nested].flatMap((o) => Object.values(o).map(text)).filter((v) => v && v !== op)
  const hit = known(a) ?? nested.map(known).find(Boolean) ?? { text: plain[0] || '', key: '' }
  const said = hit.key === 'commandline' ? lead(hit.text) : hit.text
  return { text: [op, said].filter(Boolean).join(' '), key: op ? '' : hit.key }
}
const keyOf = (o, name) => Object.keys(o).find((k) => k.toLowerCase() === name)
// Edits as [old, new] text pairs: AGY Target/Replacement (single or Edits), old_string/new_string.
const pairKeys = (e) => [
  keyOf(e, 'target') ?? keyOf(e, 'old_string'),
  keyOf(e, 'replacement') ?? keyOf(e, 'new_string'),
]
function pairs(a) {
  if (!a) return []
  const list = Array.isArray(field(a, 'edits')) ? field(a, 'edits') : [a]
  return list
    .filter((e) => e && typeof e === 'object')
    .map((e) => pairKeys(e).map((k) => k && e[k]))
    .filter(([was, now]) => typeof was === 'string' && typeof now === 'string')
}
// A web search's terms: its queries, query, page and find-in-page pattern, each once.
const asks = ['queries', 'query', 'url', 'pattern']
const terms = (w) => [
  ...new Set(asks.flatMap((k) => (Array.isArray(w[k]) ? w[k] : [w[k]])).map(text).filter(Boolean)),
]
// Codex file changes: [{ path, kind: { type }, diff }]. A new or deleted file may come as
// plain content; then every line counts as added or removed.
function changeLines(c) {
  const type = c.kind?.type
  const marked = /^[+-]/m.test(c.diff)
  const mark = !marked && type === 'add' ? '+' : !marked && type === 'delete' ? '-' : ''
  return c.diff.replace(/\n$/, '').split('\n').map((l) => mark + l)
}
const isChange = (c) => c && typeof c === 'object' && typeof c.diff === 'string'
function changes(t) {
  const list = parse(t.output)
  if (!Array.isArray(list)) return []
  return list.filter(isChange).map((c) => ({ path: String(c.path || ''), lines: changeLines(c) }))
}
const stats = (lines) => ({
  add: lines.filter((l) => l.startsWith('+') && !l.startsWith('+++')).length,
  del: lines.filter((l) => l.startsWith('-') && !l.startsWith('---')).length,
})
const pairLines = (list) =>
  list.flatMap(([was, now], i) => [
    ...(i ? ['@@'] : []),
    ...was.split('\n').map((l) => '-' + l),
    ...now.split('\n').map((l) => '+' + l),
  ])

// Row facts for one entry: name, server, one-line summary, and +/- counts for edits.
export function describe(t) {
  const raw = String(t.arguments ?? '')
  let a = parse(raw)
  const server = t.server || ''
  if (t.kind === 'commandExecution') return { name: '命令', server, summary: line(lead(unwrap(raw))) }
  if (t.kind === 'fileChange') {
    const files = changes(t)
    const summary = files.map((f) => f.path.split('/').pop()).join(', ')
    return { name: '改动', server, summary, stats: stats(files.flatMap((f) => f.lines)) }
  }
  if (t.kind === 'webSearch') {
    const w = a || { query: raw }
    return { name: web[w.type] || '搜索', server, summary: line(terms(w).join(' · ')) }
  }
  let name = names[t.kind] && (!t.tool || t.tool === t.kind) ? names[t.kind] : t.tool || t.kind || '工具'
  let more = {}
  let hit = a ? brief(a) : loose(raw)
  if (t.kind === 'imageView') hit = { text: hit.text, key: 'path' }
  // AGY entries have no kind (or "tool"); the title names the call and the fields tell what
  // it did. Older arguments may be cut off, so a field is also found in the text.
  const has = (k) => (a ? field(a, k) !== undefined : new RegExp(`"${k}"\\s*:`, 'i').test(raw))
  if (agy(t)) {
    const title = String(t.tool || '')
    const run = /^Run (\S+)$/.exec(title)
    if (a && field(a, 'toolname')) {
      name = String(field(a, 'toolname'))
      more = { server: String(field(a, 'servername') || '') }
      a = field(a, 'arguments') && typeof field(a, 'arguments') === 'object' ? field(a, 'arguments') : {}
      hit = brief(a)
    } else if (has('commandline')) name = '命令'
    else if (/^File /.test(title)) {
      const edits = pairs(a)
      name = ['edits', 'target', 'replacement'].some(has) ? '编辑' : has('content') ? '写入' : '读取'
      if (edits.length) more = { stats: stats(pairLines(edits)) }
      // A cut-off argument may end before its path; the title still names the file.
      if (!paths.includes(hit.key)) hit = { text: title.slice(5), key: 'path' }
    } else if (run) name = run[1]
    else if (a && text(field(a, 'query')) && title.includes(text(field(a, 'query')).slice(0, 20)))
      name = '搜索'
    else name = line(title) || '工具'
  }
  const said = hit.key === 'commandline' ? lead(hit.text) : hit.text
  const path = paths.includes(hit.key)
  return { name, server, summary: line(said, path), path, ...more }
}

// ---------- Rows and cards ----------

function statusHTML(t) {
  const mark =
    t.status === 'running'
      ? dot('running')
      : failed(t)
        ? icon('alert')
        : icon(t.status === 'completed' ? 'check' : 'close')
  return `<span class="tl-st">${mark}<span class="vh">${esc(label(t))}</span></span>`
}
const statsHTML = (s) => (s ? `<span class="tl-stat"><b class="add">+${s.add}</b> <b class="del">−${s.del}</b></span>` : '')
function rowHTML(t, key, open) {
  const d = describe(t)
  const tip = [[d.server, d.name].filter(Boolean).join(' · '), d.summary].filter(Boolean).join(' · ')
  const state = failed(t) ? 'failed' : t.status || ''
  // A path keeps its end in view: it is cut at the start, so the file name shows.
  const said = esc(d.summary) + statsHTML(d.stats)
  const arg = d.path
    ? `<span class="tl-arg path"><bdi>${said}</bdi></span>`
    : `<span class="tl-arg">${said}</span>`
  return `<button type="button" class="tl-row" data-trace="row" data-key="${esc(key)}" data-status="${esc(state)}" aria-expanded="${open}" aria-controls="${domId(key + '/d')}" title="${esc(tip)}">${statusHTML(t)}<span class="tl-name">${esc(d.name)}</span>${arg}</button>`
}
// Element ids for aria-controls; an id holds no white space.
const domId = (key) => esc('tl:' + key.replace(/\s/g, '_'))
function cardHTML(group, view, live) {
  const open = view.cards.get(group.key) ?? live
  const fails = group.items.filter(([t]) => failed(t)).length
  // A closed card holds no rows; its head still counts the calls and failures.
  const rows = (open ? group.items : [])
    .map(([t, key]) => {
      const shown = view.row === key
      const detail = shown
        ? `<div class="tl-detail" id="${domId(key + '/d')}" data-key="${esc(key)}/d">${detailHTML(t, key, view.full)}</div>`
        : ''
      return rowHTML(t, key, shown) + detail
    })
    .join('')
  return `<section class="proc${live ? ' live' : ''}" data-key="${esc(group.key)}"><button type="button" class="proc-head" data-trace="card" data-key="${esc(group.key)}" aria-expanded="${open}" aria-controls="${domId(group.key + '/b')}">${icon('chevronRight')}<b>执行过程</b><span>工具 ${group.items.length}</span>${fails ? `<span class="proc-fail">${fails} 失败</span>` : ''}${live ? `<span class="proc-live">${dot('running')}运行中</span>` : ''}</button><div class="proc-body" id="${domId(group.key + '/b')}"${live ? ` data-stick="${esc(group.key)}"` : ''}>${rows}</div></section>`
}
// A process message reads like a reply, and folds like one when it is long.
const noteHTML = (m, g) =>
  partHTML(m, {
    kind: 'note',
    key: g.key,
    tag: 'div',
    cls: 'a md tl-note',
    name: ['data-key', g.key],
    inner: markdown(`${m.turn_id}#${g.self}`, g.note.output || ''),
    chars: (g.note.output || '').length,
  })
// Trace entries carry an id that stays the same for the whole turn (Codex item id, AGY
// toolCallId), named per kind: "t:<id>" for tool calls, "m:<id>" for messages. Older data has
// no id and falls back to the position among id-less entries of the same kind ("t0", "m0").
export function traceKeys(trace) {
  const seen = { m: 0, t: 0 }
  return trace.map((t) => {
    const kind = t.kind === 'message' ? 'm' : 't'
    return typeof t.id === 'string' && t.id ? `${kind}:${t.id}` : kind + seen[kind]++
  })
}
// The entry behind a row key, for the page's copy action.
export function entryOf(m, key) {
  const keys = traceKeys(m.trace || [])
  return (m.trace || []).find((_, i) => `${m.turn_id}-${keys[i]}` === key)
}
// AGY L2 calls carry `at`: how many code points of the reply had arrived when the call first
// showed (L2 contract §4). The reply is cut there, by code point, so text and calls read in
// the order they happened: text before a call shows as a process message, the text after the
// last call is the reply. Without `at` (Codex, older AGY turns) the whole trace shows first and
// the whole reply after it.
export function layout(m) {
  const trace = m.trace || []
  const answer = m.answer || ''
  if (!trace.some((t) => typeof t.at === 'number')) return { trace, answer }
  const chars = Array.from(answer)
  const out = []
  let cursor = 0
  for (const t of trace) {
    if (typeof t.at === 'number') {
      const pos = Math.max(cursor, Math.min(t.at, chars.length))
      if (pos > cursor) out.push({ kind: 'message', output: chars.slice(cursor, pos).join('') })
      cursor = pos
    }
    out.push(t)
  }
  return { trace: out, answer: chars.slice(cursor).join('') }
}
// `view`: { cards: Map(card key → open), row: open row key or null, full: Set(row keys) }.
// A card the reader never touched is open while it is the live end of a running turn.
// `trace` is the turn's trace as laid out (layout()).
export function traceHTML(m, view, trace = m.trace || []) {
  const keys = traceKeys(trace)
  const groups = []
  trace.forEach((t, i) => {
    const key = `${m.turn_id}-${keys[i]}`
    if (t.kind === 'message') return void groups.push({ note: t, key, self: keys[i] })
    const last = groups.at(-1)
    if (last?.items) last.items.push([t, key])
    else groups.push({ key: `${m.turn_id}-p:${keys[i]}`, items: [[t, key]] })
  })
  const running = m.status === 'running'
  return groups
    .map((g, i) =>
      g.note
        ? noteHTML(m, g)
        : cardHTML(g, view, running && i === groups.length - 1),
    )
    .join('')
}

// ---------- Details (only for the open row) ----------

// The detail shows everything a call carried. A view may lay a value out for reading (MCP
// text items as text, a command's output as text, edits as a diff), and every field it does
// not lay out follows below it. Text that is not JSON shows as it is.

// JSON for reading: numbers keep their source text where the browser can, so none is rounded.
const exact = typeof JSON.rawJSON === 'function'
const source = (_, v, c) => (typeof v === 'number' && c?.source ? JSON.rawJSON(c.source) : v)
function json(s) {
  try {
    const v = JSON.parse(s, exact ? source : undefined)
    return v && typeof v === 'object' ? v : null
  } catch {
    return null
  }
}
const indent = (v) => JSON.stringify(v, null, 2)
// The fields a view did not lay out, one per line: text as it is, other values (null too)
// as JSON. Nothing is left out on the page's own judgement (decision #23).
const rest = (o, used) =>
  Object.entries(o)
    .filter(([k]) => !used.includes(k))
    .map(([k, v]) => `${k}: ${typeof v === 'string' ? v : indent(v)}`)
    .join('\n')
const and = (main, more) => (more ? `${main.replace(/\n+$/, '')}\n\n${more}` : main)
// An MCP text item: its type and text, and nothing else.
const plain = (c) =>
  c?.type === 'text' &&
  typeof c.text === 'string' &&
  Object.keys(c).every((k) => k === 'type' || k === 'text')
// A result as text. Codex command output is terminal text, even when it looks like JSON.
function resultText(t) {
  const s = String(t.output ?? '')
  const v = t.kind === 'commandExecution' ? null : json(s)
  if (!v || Array.isArray(v)) return v ? indent(v) : s
  if (Array.isArray(v.content) && v.content.length && v.content.every(plain))
    return and(v.content.map((c) => c.text).join('\n'), rest(v, ['content']))
  if (typeof v.output === 'string') return and(v.output.replace(/\r\n/g, '\n'), rest(v, ['output']))
  return indent(v)
}
// An input as text: a Codex command as given; an AGY command line or file content as text,
// then its other fields; other JSON indented.
function inputText(t, a) {
  const raw = String(t.arguments ?? '')
  if (!a || t.kind === 'commandExecution') return raw
  if (agy(t) && !Array.isArray(a)) {
    const k = ['commandline', 'content']
      .map((n) => keyOf(a, n))
      .find((k) => typeof a[k] === 'string')
    if (k) return and(a[k], rest(a, [k]))
  }
  return indent(a)
}
export function size(s) {
  const n = new TextEncoder().encode(s).length
  return n < 1024 ? n + ' B' : n < 1048576 ? (n / 1024).toFixed(1) + ' KB' : (n / 1048576).toFixed(1) + ' MB'
}

// One cut for long text and long diffs (see LINES).
// Where text is cut, the cut moves off the middle of a surrogate pair: no character is split.
const pair = (s, i) => s.charCodeAt(i) >>> 10 === 0x36 && s.charCodeAt(i + 1) >>> 10 === 0x37
const edge = (s, i) => (i > 0 && pair(s, i - 1) ? i - 1 : i)
// Lines up to `limit` characters; a first line that alone is longer is cut.
function fit(lines, limit, end = false) {
  const out = []
  let chars = 0
  for (const l of end ? lines.toReversed() : lines) {
    if (chars + l.length > limit) {
      if (!out.length) out.push(end ? l.slice(edge(l, l.length - limit)) : l.slice(0, edge(l, limit)))
      break
    }
    out.push(l)
    chars += l.length + 1
  }
  return end ? out.reverse() : out
}
function clip(lines) {
  let chars = lines.length - 1
  for (const l of lines) chars += l.length
  if (lines.length <= LINES && chars <= CHARS) return null
  const head = fit(lines.slice(0, HEAD), HEAD_CHARS)
  const tail = fit(lines.slice(-TAIL), TAIL_CHARS, true)
  const rest = lines.length - head.length - tail.length
  if (rest > 0) return { head, tail, gap: `中间 ${rest.toLocaleString()} 行未显示` }
  // One long line, or a few: what is left out is part of a line.
  const all = lines.join('\n')
  const hidden = all.slice(head.join('\n').length, all.length - tail.join('\n').length)
  return { head, tail, gap: `中间 ${size(hidden)} 未显示` }
}
// Shown in full, text comes in blocks of at most CHUNK lines and BLOCK characters, so the
// browser lays out only the blocks in view. A longer line of text is split; a diff line,
// which carries its mark at the start, gets a block of its own.
const CHUNK = 200
const BLOCK = 20000
function blocks(lines, split = true) {
  const out = []
  let cur = []
  let chars = 0
  const flush = () => {
    if (cur.length) out.push(cur)
    cur = []
    chars = 0
  }
  for (const l of lines) {
    if (split && l.length > BLOCK) {
      flush()
      for (let i = 0, j; i < l.length; i = j) {
        j = Math.min(edge(l, i + BLOCK), l.length)
        out.push([l.slice(i, j)])
      }
      continue
    }
    if (cur.length === CHUNK || chars + l.length > BLOCK) flush()
    cur.push(l)
    chars += l.length + 1
  }
  flush()
  return out
}
// Blocks before the last CHUNK lines or BLOCK characters are "far": the browser lays them out
// only once they come into view, with a guessed height until then. The end is always laid
// out, so a box kept at its end lands there exactly, whatever the lines wrap to.
function far(list) {
  const out = list.map(() => true)
  let lines = 0
  let chars = 0
  for (let i = list.length - 1; i >= 0 && lines < CHUNK && chars < BLOCK; i--) {
    out[i] = false
    lines += list[i].length
    for (const l of list[i]) chars += l.length + 1
  }
  return out
}
const gapHTML = (cut) => `<div class="td-gap">${cut.gap}</div>`
// A text box. `key` names it for 显示全部 and the focus after it. A newline right after <pre>
// is dropped by the parser, so each block starts with one.
function textHTML(cls, name, body, key, full, stick = '') {
  const lines = body.split('\n')
  const cut = full ? null : clip(lines)
  const pre = (ls, away) => `<pre${away ? ' class="far"' : ''}>\n${esc(ls.join('\n'))}</pre>`
  const all = cut ? [] : blocks(lines)
  const away = far(all)
  const inner = cut
    ? pre(cut.head) + gapHTML(cut) + pre(cut.tail)
    : all.map((b, i) => pre(b, away[i])).join('')
  const html = `<div class="td-box ${cls}${cut ? ' td-long' : ''}" tabindex="0" role="region" aria-label="${name}${cut ? '（部分）' : ''}" data-box="${esc(key)}"${stick}>${inner}</div>`
  return { html, cut, lines: lines.length }
}
function diffHTML(path, lines, key, full, note = '') {
  const cut = full ? null : clip(lines)
  const row = (l) => {
    const k = l.startsWith('@@') ? 'hunk' : l.startsWith('+') ? 'add' : l.startsWith('-') ? 'del' : ''
    return `<div class="df-line ${k}">${esc(l || ' ')}</div>`
  }
  const rows = (ls) => ls.map(row).join('')
  const all = cut ? [] : blocks(lines, false)
  const away = far(all)
  const part = (b, i) => `<div class="df-part${away[i] ? ' far' : ''}">${rows(b)}</div>`
  const inner = cut ? rows(cut.head) + gapHTML(cut) + rows(cut.tail) : all.map(part).join('')
  const html = `<div class="td-diff"><div class="df-head"><span class="df-path">${esc(path)}</span>${note}${statsHTML(stats(lines))}</div><div class="df-body" tabindex="0" role="region" aria-label="${esc(path)} 改动" data-box="${esc(key)}">${inner}</div></div>`
  return { html, cut }
}
// Fields shown after a diff or chips; nothing when the view showed them all.
const moreHTML = (more, key) =>
  more ? textHTML('td-in', '其他字段', more, key + '/more', true).html : ''
// AGY edits as a diff: the path in its head, other fields below.
function editHTML(a, d, key, full) {
  const list = pairs(a)
  if (!list.length) return null
  const pk = paths.map((n) => keyOf(a, n)).find((k) => typeof a[k] === 'string')
  const ek = keyOf(a, 'edits')
  const whole = (e) =>
    e &&
    typeof e === 'object' &&
    pairKeys(e).every((k) => typeof e[k] === 'string') &&
    Object.keys(e).every((k) => pairKeys(e).includes(k))
  const edits = Array.isArray(a[ek]) ? (a[ek].every(whole) ? [ek] : []) : pairKeys(a)
  const diff = diffHTML(pk ? a[pk] : d.summary, pairLines(list), key, full)
  return { html: diff.html + moreHTML(rest(a, [pk, ...edits]), key), cut: diff.cut }
}
function inputHTML(t, d, key, full) {
  const raw = String(t.arguments ?? '')
  if (!raw) return { html: '<p class="td-empty">无</p>' }
  const a = t.kind === 'commandExecution' ? null : json(raw)
  if (t.kind === 'webSearch') {
    const w = parse(raw)
    const asked = terms(w && !Array.isArray(w) ? w : { query: raw })
    const shown = (v) => typeof v === 'string' || typeof v === 'number'
    const used = w ? asks.filter((k) => (Array.isArray(w[k]) ? w[k].every(shown) : shown(w[k]))) : []
    const more = w && !Array.isArray(w) ? rest(a, [...used, ...(web[w.type] ? ['type'] : [])]) : ''
    const chips = asked.map((q) => `<li>${esc(q)}</li>`).join('')
    return { html: `<ul class="td-chips">${chips}</ul>${moreHTML(more, key)}` }
  }
  const edit = agy(t) && a && !Array.isArray(a) && editHTML(a, d, key, full)
  return edit || textHTML('td-in', '输入', inputText(t, a), key, full)
}
// Command output reads like a terminal: it stays at its end while it grows.
function outputHTML(t, d, key, full) {
  if (!t.output)
    return { html: `<p class="td-empty">${t.status === 'running' ? '还没有输出' : '没有返回内容'}</p>` }
  const stick = d.name === '命令' ? ` data-stick="${esc(key)}/o"` : ''
  const box = textHTML('td-out', '结果', resultText(t), key, full, stick)
  return { ...box, facts: `${box.lines.toLocaleString()} 行 · ${size(t.output)}` }
}
const kinds = { add: '新建', delete: '删除', update: '修改' }
// Codex file changes: each file's diff, with what kind of change it is; anything else in the
// list shows as JSON.
function changesHTML(t, key, full) {
  const list = json(t.output)
  if (!Array.isArray(list)) return outputHTML(t, {}, key, full)
  if (!list.length) return { html: '<p class="td-empty">没有改动</p>' }
  const parts = list.map((c) => {
    if (!isChange(c)) return textHTML('td-in', '改动', indent(c), key, full)
    const k = c.kind && typeof c.kind === 'object' ? c.kind : {}
    const moved = k[['move_path', 'movePath'].find((n) => n in k)]
    const type = typeof k.type === 'string' ? (kinds[k.type] ?? k.type) : ''
    // The kind shows in the head when it is a type and a moved-to path, and nothing else;
    // otherwise it also shows in full below.
    const shown = (v) => v === undefined || (typeof v === 'string' && v !== '')
    const known =
      k === c.kind &&
      shown(k.type) &&
      shown(moved) &&
      Object.keys(k).every((n) => ['type', 'move_path', 'movePath'].includes(n)) &&
      !('move_path' in k && 'movePath' in k)
    const note = [type, moved ? '→ ' + moved : ''].filter(Boolean).join(' ')
    const tag = note ? `<span class="df-kind">${esc(note)}</span>` : ''
    const diff = diffHTML(String(c.path ?? ''), changeLines(c), key, full, tag)
    const more = rest(c, ['path', 'diff', ...(known ? ['kind'] : [])])
    return { html: diff.html + moreHTML(more, key), cut: diff.cut }
  })
  return { html: parts.map((p) => p.html).join(''), cut: parts.some((p) => p.cut) }
}
// Input and result of one entry: line count and size, 显示全部 for a cut part, and a copy
// button for the whole result. `full` holds the parts shown in full: the row key for its
// result, `${key}/in` for its input.
export function detailHTML(t, key, full = new Set()) {
  const d = describe(t)
  const copy = t.output
    ? `<button type="button" class="icon" data-trace="copy" data-key="${esc(key)}" aria-label="复制全部结果" title="复制全部结果">${icon('copy')}</button>`
    : ''
  const head = `<div class="td-head"><b>${esc([d.server, d.name].filter(Boolean).join(' · '))}</b><span class="td-status${failed(t) ? ' bad' : ''}">${esc(label(t))}</span>${copy}</div>`
  const part = (name, p, own) => {
    const all = p.cut ? `<button type="button" class="line small" data-trace="all" data-key="${esc(own)}">显示全部</button>` : ''
    const facts = p.facts ? `<span class="td-size">${p.facts}</span>` : ''
    return `<div class="td-k">${name}${facts}${all}</div>${p.html}`
  }
  const changed = t.kind === 'fileChange'
  const asked = inputHTML(t, d, key + '/in', full.has(key + '/in'))
  const input =
    changed && !t.arguments ? '' : part(t.kind === 'webSearch' ? '关键词' : '输入', asked, key + '/in')
  const name = changed ? '改动' : t.status === 'running' ? '输出（进行中）' : failed(t) ? '错误' : '结果'
  const output = changed ? changesHTML(t, key, full.has(key)) : outputHTML(t, d, key, full.has(key))
  // A file change's head already names it; its label shows only to carry 显示全部.
  return head + input + (changed && !output.cut ? output.html : part(name, output, key))
}
