import { esc, icon } from './shared.js'

// Long messages close to a fixed height with a fade: replies taller than 560px show 320px,
// process messages taller than 280px show 160px, prompts longer than 8 lines show 5. A bar
// under the message opens it (展开全文 · 共 N 字) and closes it again (收起).
// The page closes a message only when it first shows it finished. It never closes a running
// message, the newest reply of the session or a message the reader saw running, and what it
// showed open stays open. The reader's choice holds for each message while its turn is shown.
const LIMIT = { answer: 560, note: 280 }
const LINES = 8
const chosen = new Map() // part key → { turn, open }
const sizes = new Map() // part key → { turn, chars, tall }, measured in a column `width` wide
const watched = new Set() // turns shown while running
let width = 0
let newest = null

// The turn that holds the newest reply of the session; the page sets it before rendering.
export const setNewest = (id) => (newest = id)

const amount = (n) =>
  n >= 10000 ? `${(n / 10000).toFixed(1).replace(/\.0$/, '')} 万字` : `${n.toLocaleString('zh-CN')} 字`
const domId = (key) => esc('fold:' + key.replace(/\s/g, '_'))

// One message part of turn `m`. `kind`: 'answer', 'note' or 'ask'. `key` names it among all
// parts; `name` = [attribute, value] names it among its siblings, and its bar as value/fold,
// so a repaint keeps both in place. A finished part carries its key (data-fold); one whose
// size is not known yet also its length (data-chars), until measure() reads it.
export function partHTML(m, { kind, key, tag, cls, name: [attr, value], inner, chars }) {
  const named = `${attr}="${esc(value)}"`
  const running = m.status === 'running'
  if (running) watched.add(m.turn_id)
  if (running) return `<${tag} class="${cls}" ${named}>${inner}</${tag}>`
  const size = sizes.get(key)
  const fold = `${named} data-fold="${esc(key)}"`
  if (size?.chars !== chars)
    return `<${tag} class="${cls}" ${fold} data-chars="${chars}">${inner}</${tag}>`
  if (!size.tall) return `<${tag} class="${cls}" ${fold}>${inner}</${tag}>`
  const shut = !watched.has(m.turn_id) && (kind === 'ask' || m.turn_id !== newest)
  const open = chosen.get(key)?.open ?? !shut
  if (open) chosen.set(key, { turn: m.turn_id, open })
  const id = domId(key)
  const label = open ? '收起' : `展开全文<small>共 ${amount(chars)}</small>`
  return `<${tag} class="${cls}${open ? '' : ' folded'}" ${fold} id="${id}">${inner}</${tag}><button type="button" class="fold-bar text" ${attr}="${esc(value)}/fold" data-fold-for="${esc(key)}" data-turn-of="${esc(m.turn_id)}" aria-expanded="${open}" aria-controls="${id}">${icon('chevronDown')}${label}</button>`
}

// Sizes hold for the width of the column of turns they were measured in (at most 760px, so a
// wide window that changes size keeps them). A new width drops them, so every part shows
// unfolded once more and is measured again. A change under 24px keeps them: it hardly moves
// a message across its limit.
export function resize(at) {
  if (!at || Math.abs(at - width) < 24) return
  width = at
  sizes.clear()
}
// Measure the parts shown before their size was known, all reads in one pass, and mark them
// measured. Returns how many it measured and the turns that hold a part taller than its
// limit: they render again, with the bar. A part that holds the focus (the reader is in it)
// stays open, as if the reader opened it: closing it would hide what they are on.
export function measure(root) {
  const parts = [...root.querySelectorAll('[data-chars]')]
  if (parts.length && !width) width = parts[0].closest('[data-turn]').clientWidth
  const tall = parts.map((el) => {
    if (!el.matches('.q')) return el.scrollHeight > LIMIT[el.matches('.tl-note') ? 'note' : 'answer']
    const s = getComputedStyle(el)
    const pad = parseFloat(s.paddingTop) + parseFloat(s.paddingBottom)
    return el.scrollHeight - pad > LINES * parseFloat(s.lineHeight) + 1
  })
  const turns = new Set()
  parts.forEach((el, i) => {
    const turn = el.closest('[data-turn]').dataset.turn
    sizes.set(el.dataset.fold, { turn, chars: +el.dataset.chars, tall: tall[i] })
    if (tall[i] && el.contains(document.activeElement)) chosen.set(el.dataset.fold, { turn, open: true })
    el.removeAttribute('data-chars')
    if (tall[i]) turns.add(turn)
  })
  return { measured: parts.length, turns }
}
// A part measured short grew after it was measured (an image loaded): measure it again.
// Returns whether it was short. A folded part stays folded; the reader's choice stays.
export function forget(key) {
  if (sizes.get(key)?.tall !== false) return false
  sizes.delete(key)
  return true
}
export const choose = (turn, key, open) => chosen.set(key, { turn, open })

// Forget what belongs to turns no longer shown.
export function keepOnly(ids) {
  for (const map of [chosen, sizes]) for (const [key, v] of map) if (!ids.has(v.turn)) map.delete(key)
  for (const id of watched) if (!ids.has(id)) watched.delete(id)
}
