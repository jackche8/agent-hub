import { Marked } from './vendor/marked.esm.js'
import DOMPurify from './vendor/purify.es.mjs'
import { esc, icon } from './shared.js'

// Agent replies are Markdown. Inline HTML passes an explicit allowlist: only the tags
// Markdown produces plus a few confirmed inline tags, each with its own attributes. Nothing
// in a reply can name or reach an element outside it (no id, for, form, usemap, name,
// data-* or aria-*), so it cannot trigger page actions or bind to page controls.
const parser = new Marked({ gfm: true, breaks: true, async: false })
const attrs = {
  a: ['href', 'title'],
  img: ['src', 'alt', 'title'],
  td: ['colspan', 'rowspan', 'align'],
  th: ['colspan', 'rowspan', 'align'],
  ol: ['start'],
  details: ['open'],
  abbr: ['title'],
  input: ['type', 'checked', 'disabled'],
}
const tags = [
  ...['p', 'br', 'hr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'pre', 'code'],
  ...['ul', 'ol', 'li', 'dl', 'dt', 'dd', 'table', 'caption', 'thead', 'tbody', 'tfoot', 'tr'],
  ...['strong', 'em', 'b', 'i', 'u', 's', 'del', 'ins', 'mark', 'sub', 'sup', 'small', 'kbd'],
  ...['span', 'div', 'details', 'summary', ...Object.keys(attrs)],
]
const purify = DOMPurify(window)
purify.addHook('uponSanitizeAttribute', (node, data) => {
  if (!attrs[node.nodeName.toLowerCase()]?.includes(data.attrName)) data.keepAttr = false
})
const policy = {
  ALLOWED_TAGS: [...new Set(tags)],
  ALLOWED_ATTR: [...new Set(Object.values(attrs).flat())],
  ALLOW_DATA_ATTR: false,
  ALLOW_ARIA_ATTR: false,
  RETURN_DOM_FRAGMENT: true,
}

// Only https images load. Anything else, or an https image that failed, shows its address.
const failed = new Set()
export function imageGap(doc, src) {
  const gap = doc.createElement('span')
  gap.className = 'img-gap'
  gap.title = '图片未显示：' + src
  gap.append(doc.createElement('b'), doc.createElement('span'))
  gap.firstChild.textContent = '图片未显示'
  gap.lastChild.textContent = src
  return gap
}

// The fragment lives in DOMPurify's inert document, so nothing here loads until it is shown.
function finish(fragment, key) {
  const doc = fragment.ownerDocument
  const make = (tag, attrs = {}) => {
    const el = doc.createElement(tag)
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v)
    return el
  }
  for (const a of fragment.querySelectorAll('a[href]')) {
    a.setAttribute('target', '_blank')
    a.setAttribute('rel', 'noopener noreferrer')
  }
  for (const img of fragment.querySelectorAll('img')) {
    const src = img.getAttribute('src') || ''
    if (/^https:\/\//i.test(src) && !failed.has(src)) {
      img.setAttribute('loading', 'lazy')
      img.setAttribute('decoding', 'async')
      img.setAttribute('referrerpolicy', 'no-referrer')
    } else img.replaceWith(imageGap(doc, src || img.getAttribute('alt') || ''))
  }
  for (const input of fragment.querySelectorAll('input'))
    if (input.getAttribute('type') === 'checkbox') input.setAttribute('disabled', '')
    else input.remove()
  for (const table of fragment.querySelectorAll('table')) {
    const box = make('div', { class: 'md-table', tabindex: '0', role: 'region', 'aria-label': '表格' })
    table.replaceWith(box)
    box.append(table)
  }
  for (const pre of fragment.querySelectorAll('pre')) {
    const box = make('div', { class: 'md-code' })
    const copy = make('button', {
      class: 'icon code-copy',
      'data-action': 'copyCode',
      'aria-label': '复制代码',
      title: '复制代码',
    })
    copy.innerHTML = icon('copy')
    pre.replaceWith(box)
    box.append(copy, pre)
  }
  // Open state belongs to the page, so a repaint can restore it by key.
  fragment.querySelectorAll('details').forEach((d, i) => {
    d.removeAttribute('open')
    d.setAttribute('data-key', `${key}-d${i}`)
  })
  const out = make('div')
  out.append(fragment)
  return out.innerHTML
}

// Parsing is cached per key. While a reply of 20 000 characters or more is still growing it
// is re-parsed at most once per (length / 25) ms, that is every 0.8 to 4 seconds. Until then
// the older HTML is returned. `shown` keeps the text behind the HTML last handed out, apart
// from the cache, so dropping a cache entry never hides that newer text is still unshown.
const cache = new Map()
const shown = new Map()
const pause = (length) => (length < 20000 ? 0 : Math.min(4000, length / 25))
// `behind`: the page shows older text than `text`. `overdue`: and a parse now would show the
// newest, since the pause is over or the cache entry is gone (a failed image, for one).
export const behind = (key, text) => shown.has(key) && shown.get(key) !== text
export function overdue(key, text) {
  if (!behind(key, text)) return false
  const hit = cache.get(key)
  return !hit || performance.now() - hit.at >= pause(text.length)
}
export function markdown(key, text, live = false) {
  const hit = cache.get(key)
  const now = performance.now()
  if (hit?.text !== text && !(live && hit && now - hit.at < pause(text.length))) {
    const html = finish(purify.sanitize(parser.parse(text), policy), key)
    cache.set(key, { text, html, at: now })
  }
  const out = cache.get(key)
  shown.set(key, out.text)
  return out.html
}
// Drop cached replies that are no longer shown.
export function keepOnly(keys) {
  for (const map of [cache, shown])
    for (const key of map.keys()) if (!keys.has(key.split('#')[0])) map.delete(key)
}
export function imageFailed(src) {
  failed.add(src)
  const shown = esc(src)
  for (const [key, hit] of cache) if (hit.html.includes(shown)) cache.delete(key)
}
