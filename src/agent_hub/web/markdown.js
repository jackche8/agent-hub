import { Marked } from './vendor/marked.esm.js'
import DOMPurify from './vendor/purify.es.mjs'
import { esc, icon } from './shared.js'

// Agent replies are Markdown. Inline HTML is kept after DOMPurify removes scripts, styles,
// frames, forms, event attributes and unsafe URLs. Reply content can never carry data-*
// attributes or ids, so it cannot trigger page actions or shadow page elements.
const parser = new Marked({ gfm: true, breaks: true, async: false })
const policy = {
  USE_PROFILES: { html: true },
  FORBID_TAGS: [
    'style',
    'form',
    'button',
    'textarea',
    'select',
    'option',
    'dialog',
    'iframe',
    'frame',
    'object',
    'embed',
    'audio',
    'video',
    'source',
    'track',
    'picture',
    'link',
    'meta',
    'base',
  ],
  FORBID_ATTR: [
    'style',
    'id',
    'name',
    'class',
    'srcset',
    'sizes',
    'background',
    'target',
    'tabindex',
    'autofocus',
    'contenteditable',
    'popover',
  ],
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

// Parsing is cached per key. A long reply that is still growing is parsed at most every few
// seconds, so frequent polling never re-parses it on every tick.
const cache = new Map()
const pause = (length) => (length < 20000 ? 0 : Math.min(4000, length / 25))
export function markdown(key, text, live = false) {
  const hit = cache.get(key)
  if (hit?.text === text) return hit.html
  const now = performance.now()
  if (live && hit && now - hit.at < pause(text.length)) return hit.html
  const html = finish(DOMPurify.sanitize(parser.parse(text), policy), key)
  cache.set(key, { text, html, at: now })
  return html
}
// Drop cached replies that are no longer shown.
export function keepOnly(keys) {
  for (const key of cache.keys()) if (!keys.has(key.split('#')[0])) cache.delete(key)
}
export function imageFailed(src) {
  failed.add(src)
  const shown = esc(src)
  for (const [key, hit] of cache) if (hit.html.includes(shown)) cache.delete(key)
}
