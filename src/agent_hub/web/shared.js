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
export const logo = (b) => `<span class="logo ${b}">${b === 'agy' ? 'A' : '&gt;_'}</span>`
export const option = (key, text, selected) =>
  `<option value="${esc(key)}" ${key === selected ? 'selected' : ''}>${esc(text)}</option>`
export const button = (action, text, symbol = '', cls = '', attr = '') =>
  `<button class="${cls}" data-action="${action}" ${attr}>${icon(symbol)}${esc(text)}</button>`
export const time = (date) =>
  new Date(date).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })

export const projectKey = new URLSearchParams(location.search).get('project')
export async function post(path, body) {
  const r = await fetch('/api/' + path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(projectKey ? { 'X-Agent-Project': projectKey } : {}),
    },
    body: JSON.stringify(body),
  })
  const result = await r.json()
  if (!r.ok || result.status === 'error') throw Error(result.error?.message || '操作失败，请重试')
  return result
}
export const call = (path, backend = 'agy', params = {}) => post(path, { backend, params })
let timer
export function notice(message, bad = false) {
  if (bad && $('#drawer').open) {
    $('#problem').textContent = message
    $('#problem').hidden = false
    return
  }
  clearTimeout(timer)
  const toast = $('#toast')
  toast.hidden = false
  toast.textContent = message
  toast.classList.toggle('bad', bad)
  timer = setTimeout(() => (toast.hidden = true), bad ? 9000 : 3500)
}
export async function guarded(fn, control) {
  if (control) control.disabled = true
  $('#problem').hidden = true
  try {
    await fn()
  } catch (e) {
    notice(e.message, true)
  } finally {
    if (control) control.disabled = false
  }
}
