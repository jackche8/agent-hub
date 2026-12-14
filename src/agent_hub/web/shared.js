import { icons } from './icons.js'

export const $ = (selector) => document.querySelector(selector)
export const engines = ['agy', 'codex']
export const title = (b) => (b === 'agy' ? 'AGY' : 'Codex')
export const esc = (value) =>
  String(value ?? '').replace(
    /[&<>"']/g,
    (c) =>
      ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
      })[c],
  )
export const icon = (name) => icons[name] || ''
export const logo = (b) => `<span class="logo ${esc(b)}">${b === 'agy' ? 'A' : '&gt;_'}</span>`
export const option = (key, text, selected) =>
  `<option value="${esc(key)}" ${key === selected ? 'selected' : ''}>${esc(text)}</option>`
export const button = (action, text, symbol = '', cls = '', attr = '') =>
  `<button class="${cls}" data-action="${action}" ${attr}>${icon(symbol)}${esc(text)}</button>`
export const time = (date) =>
  new Date(date).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })

// The page switches projects in place. Each request names its project explicitly.
export let projectKey = new URLSearchParams(location.search).get('project')
export const setProjectKey = (key) => (projectKey = key)
export async function post(path, body, project = projectKey) {
  const r = await fetch('/api/' + path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(project ? { 'X-Agent-Project': project } : {}),
    },
    body: JSON.stringify(body),
  })
  const result = await r.json()
  if (!r.ok || result.status === 'error') {
    const error = Error(result.error?.message || '操作失败，请重试')
    error.code = result.error?.code
    throw error
  }
  return result
}
export const call = (path, backend = 'agy', params = {}, project = projectKey) =>
  post(path, { backend, params }, project)
// Newest agents first. The tree and the first-entry pick share this order.
export const newestFirst = (a, b) => String(b.created_at || '').localeCompare(String(a.created_at || ''))
// Run at most `max` jobs at once; later jobs wait in order.
export function limiter(max) {
  let active = 0
  const waiting = []
  const next = () => {
    if (active >= max || !waiting.length) return
    active++
    const { job, resolve, reject } = waiting.shift()
    job()
      .then(resolve, reject)
      .finally(() => {
        active--
        next()
      })
  }
  return (job) =>
    new Promise((resolve, reject) => {
      waiting.push({ job, resolve, reject })
      next()
    })
}
// Status dot. Running agents breathe; with reduced motion only the opacity changes, slowly.
export const dot = (status, label = '') =>
  `<span class="dot ${esc(status || '')}"${label ? ` title="${esc(label)}"` : ''}></span>`
// Creation or message entry. Missing or null means older data without a recorded source.
export const sourceOf = (item) => (item?.source === 'mcp' || item?.source === 'console' ? item.source : null)
export const sourceBadge = (source) =>
  source === 'mcp'
    ? '<span class="src mcp" title="由 MCP 调用创建">MCP</span>'
    : source === 'console'
      ? '<span class="src console" title="在控制台创建">控制台</span>'
      : ''
let timer
export function notice(message, bad = false) {
  if (bad && $('#drawer').open) {
    $('#problem').textContent = message
    $('#problem').hidden = false
    return
  }
  clearTimeout(timer)
  const toast = $('#toast')
  // It shows under the conversation's top bar, centred on the conversation: clear of the draft
  // and its send button on every screen.
  const bar = $('#chatbar')?.getBoundingClientRect()
  if (bar?.width) Object.assign(toast.style, { top: bar.bottom + 8 + 'px', left: bar.left + bar.width / 2 + 'px' })
  toast.hidden = false
  toast.textContent = message
  toast.classList.toggle('bad', bad)
  timer = setTimeout(() => (toast.hidden = true), bad ? 9000 : 3500)
}
// Thrown for a late reply that belongs to a drawer no longer shown. It is dropped on purpose.
export const dropped = Error('drawer reply dropped')
export async function guarded(fn, control) {
  if (control) control.disabled = true
  $('#problem').hidden = true
  try {
    await fn()
  } catch (e) {
    if (e !== dropped) notice(e.message, true)
  } finally {
    if (control) control.disabled = false
  }
}
