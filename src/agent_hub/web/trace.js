import { dot, esc, icon } from './shared.js'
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
// Long output: past LINES lines or CHARS characters only the first HEAD and last TAIL lines show.
const HEAD = 150
const TAIL = 50
const LINES = 400
const CHARS = 200000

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
const line = (s) => {
  const first = String(s ?? '').trim().split('\n')[0]
  return first.length > 120 ? first.slice(0, 120) + '…' : first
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
// Edits as [old, new] text pairs: AGY Target/Replacement (single or Edits), old_string/new_string.
function pairs(a) {
  if (!a) return []
  const list = Array.isArray(field(a, 'edits')) ? field(a, 'edits') : [a]
  return list
    .filter((e) => e && typeof e === 'object')
    .map((e) => [
      field(e, 'target') ?? field(e, 'old_string'),
      field(e, 'replacement') ?? field(e, 'new_string'),
    ])
    .filter(([was, now]) => typeof was === 'string' && typeof now === 'string')
}
const count = (s) => (s ? s.split('\n').length : 0)
// A web search's terms: every query (or its one query or page), then a find-in-page pattern.
const terms = (w) =>
  [...(Array.isArray(w.queries) && w.queries.length ? w.queries : [w.query || w.url]), w.pattern]
    .map(text)
    .filter(Boolean)
// Codex file changes: [{ path, kind: { type }, diff }]. A new or deleted file may come as
// plain content; then every line counts as added or removed.
function changes(t) {
  const list = parse(t.output)
  if (!Array.isArray(list)) return []
  return list
    .filter((c) => c && typeof c.diff === 'string')
    .map((c) => {
      const type = c.kind?.type
      const marked = /^[+-]/m.test(c.diff)
      const mark = !marked && type === 'add' ? '+' : !marked && type === 'delete' ? '-' : ''
      const lines = c.diff.replace(/\n$/, '').split('\n').map((l) => mark + l)
      return { path: String(c.path || ''), lines }
    })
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
  if (!t.kind || t.kind === 'tool') {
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
  return { name, server, summary: line(said), path: paths.includes(hit.key), ...more }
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
  return `<button type="button" class="tl-row" data-trace="row" data-key="${esc(key)}" data-status="${esc(state)}" aria-expanded="${open}" title="${esc(tip)}">${statusHTML(t)}<span class="tl-name">${esc(d.name)}</span>${arg}</button>`
}
function cardHTML(group, view, live) {
  const open = view.cards.get(group.key) ?? live
  const fails = group.items.filter(([t]) => failed(t)).length
  const rows = group.items
    .map(([t, key]) => {
      const shown = view.row === key
      const detail = shown ? `<div class="tl-detail" data-key="${esc(key)}/d">${detailHTML(t, key, view.full.has(key))}</div>` : ''
      return rowHTML(t, key, shown) + detail
    })
    .join('')
  return `<section class="proc${live ? ' live' : ''}" data-key="${esc(group.key)}"><button type="button" class="proc-head" data-trace="card" data-key="${esc(group.key)}" aria-expanded="${open}">${icon('chevronRight')}<b>执行过程</b><span>工具 ${group.items.length}</span>${fails ? `<span class="proc-fail">${fails} 失败</span>` : ''}${live ? `<span class="proc-live">${dot('running')}运行中</span>` : ''}</button><div class="proc-body"${live ? ` data-stick="${esc(group.key)}"` : ''}>${rows}</div></section>`
}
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
// `view`: { cards: Map(card key → open), row: open row key or null, full: Set(row keys) }.
// A card the reader never touched is open while it is the live end of a running turn.
export function traceHTML(m, view) {
  const trace = m.trace || []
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
        ? `<div class="a md tl-note" data-key="${esc(g.key)}">${markdown(`${m.turn_id}#${g.self}`, g.note.output || '')}</div>`
        : cardHTML(g, view, running && i === groups.length - 1),
    )
    .join('')
}

// ---------- Details (only for the open row) ----------

// An MCP result made only of text items shows as that text; a result with an `output` text
// (AGY commands) shows that text and then its other fields; other JSON is indented.
function pretty(s) {
  const v = parse(s)
  if (!v) return s
  const items = Array.isArray(v.content) && v.content
  if (items?.length && items.every((c) => c?.type === 'text')) return items.map((c) => c.text).join('\n')
  if (typeof v.output === 'string') {
    const rest = Object.entries(v).filter(([k, x]) => k !== 'output' && x !== null && typeof x !== 'object')
    return [v.output.replace(/\r\n/g, '\n'), ...rest.map(([k, x]) => `${k}: ${x}`)].join('\n')
  }
  return JSON.stringify(v, null, 2)
}
// Codex command output is plain terminal text, even when it looks like JSON.
const shown = (t) => (t.kind === 'commandExecution' ? t.output : pretty(t.output))
export function size(s) {
  const n = new TextEncoder().encode(s).length
  return n < 1024 ? n + ' B' : n < 1048576 ? (n / 1024).toFixed(1) + ' KB' : (n / 1048576).toFixed(1) + ' MB'
}
function clip(body) {
  const lines = body.split('\n')
  if (lines.length <= LINES && body.length <= CHARS) return null
  const head = lines.slice(0, HEAD).join('\n').slice(0, 40000)
  const tail = lines.slice(-TAIL).join('\n').slice(-16000)
  const rest = lines.length - count(head) - count(tail)
  const gap =
    rest > 0
      ? `中间 ${rest.toLocaleString()} 行未显示`
      : `中间 ${size(body.slice(head.length, body.length - tail.length))} 未显示`
  return { head, tail, gap }
}
const box = (cls, body, name, stick = '') =>
  `<pre class="td-pre ${cls}" tabindex="0" role="region" aria-label="${name}"${stick}>${esc(body)}</pre>`
function diffHTML(path, lines) {
  const s = stats(lines)
  const rows = lines
    .map((l) => {
      const k = l.startsWith('@@') ? 'hunk' : l.startsWith('+') ? 'add' : l.startsWith('-') ? 'del' : ''
      return `<div class="df-line ${k}">${esc(l || ' ')}</div>`
    })
    .join('')
  return `<div class="td-diff"><div class="df-head"><span class="df-path">${esc(path)}</span>${statsHTML(s)}</div><div class="df-body" tabindex="0" role="region" aria-label="${esc(path)} 改动">${rows}</div></div>`
}
function inputHTML(t, d) {
  const a = parse(t.arguments)
  if (t.kind === 'webSearch') {
    const asked = terms(a || { query: t.arguments })
    return `<ul class="td-chips">${asked.map((q) => `<li>${esc(q)}</li>`).join('')}</ul>`
  }
  if (t.kind === 'commandExecution') return box('td-in', unwrap(t.arguments), '输入')
  const agy = !t.kind || t.kind === 'tool'
  if (agy && a && typeof field(a, 'commandline') === 'string')
    return box('td-in', field(a, 'commandline'), '输入')
  const edits = agy && pairs(a)
  if (edits?.length) return diffHTML(text(field(a, 'path')) || d.summary, pairLines(edits))
  return t.arguments ? box('td-in', pretty(t.arguments), '输入') : '<p class="td-empty">无</p>'
}
// Command output reads like a terminal: it stays at its end while it grows.
function outputHTML(t, d, key, body, cut) {
  if (!t.output) return `<p class="td-empty">${t.status === 'running' ? '还没有输出' : '没有返回内容'}</p>`
  const stick = d.name === '命令' ? ` data-stick="${esc(key)}/o"` : ''
  if (!cut) return box('td-out', body, '结果', stick)
  return `<div class="td-out td-long" tabindex="0" role="region" aria-label="结果（部分）"${stick}><pre>${esc(cut.head)}</pre><div class="td-gap">${cut.gap}</div><pre>${esc(cut.tail)}</pre></div>`
}
// Input and result of one entry, with line count, size, 显示全部 for a cut output, and a
// copy button for the whole result.
export function detailHTML(t, key, full = false) {
  const d = describe(t)
  const copy = t.output
    ? `<button type="button" class="icon" data-trace="copy" data-key="${esc(key)}" aria-label="复制全部结果" title="复制全部结果">${icon('copy')}</button>`
    : ''
  const head = `<div class="td-head"><b>${esc([d.server, d.name].filter(Boolean).join(' · '))}</b><span class="td-status${failed(t) ? ' bad' : ''}">${esc(label(t))}</span>${copy}</div>`
  if (t.kind === 'fileChange') return head + changes(t).map((f) => diffHTML(f.path, f.lines)).join('')
  const body = t.output ? shown(t) : ''
  const cut = !full && body ? clip(body) : null
  const name = t.status === 'running' ? '输出（进行中）' : failed(t) ? '错误' : '结果'
  const all = cut ? `<button type="button" class="line small" data-trace="all" data-key="${esc(key)}">显示全部</button>` : ''
  const facts = body ? `<span class="td-size">${count(body).toLocaleString()} 行 · ${size(t.output)}</span>` : ''
  return `${head}<div class="td-k">${t.kind === 'webSearch' ? '关键词' : '输入'}</div>${inputHTML(t, d)}<div class="td-k">${name}${facts}${all}</div>${outputHTML(t, d, key, body, cut)}`
}
