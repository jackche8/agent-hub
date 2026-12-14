import {
  $,
  dot,
  esc,
  guarded,
  icon,
  logo,
  newestFirst,
  post,
  sourceBadge,
  sourceOf,
  title,
} from './shared.js'
import { newer } from './live.js'

export const addProject = (path) => post('operator/project_add', { path })

// Row clock. Idle agents count up from their last finished turn, running agents show this
// turn's elapsed time. Server times are UTC ISO; a local clock that runs behind never shows
// a negative age.
const pad = (n) => String(n).padStart(2, '0')
const age = (iso, now) => Math.max(0, Math.floor((now - Date.parse(iso)) / 1000))
const ago = (s) =>
  s < 10
    ? '刚刚'
    : s < 60
      ? s + '秒'
      : s < 3600
        ? Math.floor(s / 60) + '分'
        : s < 86400
          ? Math.floor(s / 3600) + '时'
          : Math.floor(s / 86400) + '天'
const watch = (s) => {
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${m}:${pad(s % 60)}`
}
function exact(s) {
  const d = Math.floor(s / 86400)
  const h = Math.floor((s % 86400) / 3600)
  const m = Math.floor((s % 3600) / 60)
  if (d) return `${d} 天 ${h} 小时`
  if (h) return `${h} 小时 ${m} 分`
  return m ? `${m} 分 ${pad(s % 60)} 秒` : `${s % 60} 秒`
}
const at = (iso) =>
  new Date(iso).toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
function reading({ run, done }, now) {
  if (run) {
    const s = age(run, now)
    const said = `运行中，本轮已运行 ${exact(s)}`
    return { text: watch(s), said, when: `（${at(run)} 开始）`, kind: ' run' }
  }
  if (done) {
    const s = age(done, now)
    return { text: ago(s), said: `最后一次对话 ${exact(s)}前结束`, when: `（${at(done)}）`, kind: '' }
  }
  return { text: '—', said: '尚未对话', when: '', kind: ' none' }
}
function clock(el, now) {
  const r = reading(el.dataset, now)
  el.className = 'since' + r.kind
  el.title = r.said + r.when
  el.firstChild.textContent = r.said
  el.lastChild.textContent = r.text
}
const tick = (root = document) => {
  const now = Date.now()
  for (const el of root.querySelectorAll('.since')) clock(el, now)
}
// The markup holds only timestamps, so an unchanged list still compares equal on repaint.
function since(a) {
  const run = a.status === 'running' && a.active_started_at
  const stamp = run
    ? `data-run="${esc(a.active_started_at)}"`
    : a.last_finished_at
      ? `data-done="${esc(a.last_finished_at)}"`
      : ''
  return `<span class="since" ${stamp}><span class="vh"></span><span aria-hidden="true"></span></span>`
}

// Sidebar tree. Each project loads its agents on first expansion. Search and the
// source filter also load collapsed projects so matches are never hidden. `load`
// decides how many requests run at once.
export function projectTree({ load, labels }) {
  const tree = $('#tree')
  const list = $('#projects')
  const filter = $('#filter')
  let projects = []
  let current = null
  let selected = null
  let source = 'all'
  let painted = ''
  const nodes = new Map()
  const node = (key) => {
    if (!nodes.has(key)) nodes.set(key, { open: false, status: 'idle', agents: [], error: '', writes: 0 })
    return nodes.get(key)
  }
  const pending = new Map()

  // A quiet refresh keeps the loaded list on screen until the new one arrives. A branch counts
  // its writes (update): a reply, or its failure, lands only if none came after it was asked
  // (live.js newer), since the page keeps the lists of open branches current meanwhile.
  function fetch(key, quiet = false) {
    if (pending.has(key)) return pending.get(key)
    const n = node(key),
      asked = n.writes
    if (!quiet) {
      n.status = 'loading'
      render()
    }
    const job = load(key)
      .then(
        (agents) => {
          if (newer(n, 'writes', asked)) Object.assign(n, { agents: [...agents].sort(newestFirst), status: 'ok', error: '' })
        },
        (e) => {
          if (newer(n, 'writes', asked)) Object.assign(n, { status: 'error', error: e.message })
        },
      )
      .finally(() => {
        pending.delete(key)
        render()
      })
    pending.set(key, job)
    return job
  }

  const query = () => ({ text: filter.value.trim().toLowerCase(), source })
  const active = (q) => q.text || q.source !== 'all'
  function view() {
    const q = query()
    return projects.map((p) => {
      const n = node(p.key)
      if (!active(q)) return { p, n, open: n.open, agents: n.agents, show: true }
      const bySource = n.agents.filter((a) => q.source === 'all' || sourceOf(a) === q.source)
      const nameHit = !!q.text && (p.name + ' ' + p.folder).toLowerCase().includes(q.text)
      const hits = bySource.filter((a) =>
        [a.name, a.model, title(a.backend)].join(' ').toLowerCase().includes(q.text),
      )
      const agents = nameHit ? bySource : hits
      const waiting = n.status === 'loading' || n.status === 'idle'
      const hit = (nameHit && (q.source === 'all' || agents.length > 0)) || hits.length > 0
      const show = hit || waiting || n.status === 'error'
      return { p, n, open: true, agents, hit, searching: true, show }
    })
  }

  function agentRow(a, key) {
    const on = key === current && a.agent_id === selected
    const from = sourceOf(a)
    const tip = [a.name, `${title(a.backend)} ${a.model || '默认模型'}`, labels[a.status] || a.status]
    if (from) tip.push(from === 'mcp' ? '由 MCP 调用创建' : '在控制台创建')
    if (a.conflict) tip.push('配置冲突：' + a.conflict.message)
    return `<button class="agent${on ? ' active' : ''}" data-action="select" data-project="${esc(key)}" data-id="${esc(a.agent_id)}" ${on ? 'aria-current="true"' : ''} title="${esc(tip.join(' · '))}">
      ${dot(a.status, labels[a.status])}${logo(a.backend)}<span class="name">${esc(a.name)}</span>${a.conflict ? `<span class="conflict" aria-label="配置冲突">${icon('alert')}</span>` : ''}${sourceBadge(from)}${since(a)}</button>`
  }

  function body(v) {
    const { n, p } = v
    if (n.status === 'loading' || (n.status === 'idle' && v.searching))
      return `<div class="branch-state" role="status"><span class="spin" aria-hidden="true"></span>${v.searching ? '正在搜索此项目…' : '正在加载 Agent…'}</div>`
    if (n.status === 'error')
      return `<div class="branch-state error" role="alert">${icon('alert')}<div class="grow">加载失败<small>${v.searching ? '搜索结果可能不全。' : ''}${esc(n.error)}</small></div>
        <button class="text" data-action="retryBranch" data-project="${esc(p.key)}">${icon('refresh')}重试</button></div>`
    if (!v.agents.length && !v.searching)
      return `<div class="branch-state"><span class="grow">还没有 Agent</span><button class="text" data-action="create" data-project="${esc(p.key)}">${icon('plus')}新建</button></div>`
    return v.agents.map((a) => agentRow(a, p.key)).join('')
  }

  function project(v) {
    const { p, n } = v
    const here = p.key === current
    const key = esc(p.key)
    const running = n.agents.some((a) => a.status === 'running')
    const count = n.status === 'ok' ? `<span class="count">${n.agents.length}</span>` : ''
    return `<div class="project-node${here ? ' current' : ''}"${here ? ' id="activeProject"' : ''} data-project="${key}">
      <button class="project-row" data-action="toggle" data-project="${key}" aria-expanded="${v.open}" title="${esc(p.folder)}">
        <span class="chev">${icon('chevronRight')}</span><span class="name">${esc(p.name)}</span>${running && !v.open ? dot('running', '有 Agent 运行中') : ''}${count}</button>
      <button class="icon create-child" data-action="create" data-project="${key}" aria-label="在 ${esc(p.name)} 新建子代理" title="新建子代理">${icon('plus')}</button>
      ${v.open ? `<div class="project-body"${here ? ' id="agents"' : ''}>${body(v)}</div>` : ''}</div>`
  }

  function render() {
    const q = query()
    const rows = view()
    const waiting = rows.filter((v) => v.searching && ['loading', 'idle'].includes(v.n.status)).length
    const html =
      (waiting
        ? `<div class="search-status" role="status"><span class="spin" aria-hidden="true"></span>正在搜索 ${waiting} 个未加载的项目…</div>`
        : '') + rows.filter((v) => v.show).map(project).join('')
    $('#noMatches').hidden = !active(q) || waiting > 0 || rows.some((v) => v.hit)
    $('#projectCount').textContent = projects.length
    if (html === painted) return
    // Keep keyboard focus on the same control across repaints.
    const focus = document.activeElement?.closest?.('#projects [data-action]')
    const mark = focus && ['action', 'project', 'id'].map((k) => CSS.escape(focus.dataset[k] || ''))
    list.innerHTML = html
    painted = html
    tick(list)
    if (mark) {
      const [action, key, id] = mark
      const by = `[data-action="${action}"][data-project="${key}"]${id ? `[data-id="${id}"]` : ''}`
      list.querySelector(by)?.focus()
    }
  }

  function search() {
    if (active(query())) for (const p of projects) if (node(p.key).status === 'idle') fetch(p.key)
    render()
  }
  setInterval(() => document.hidden || tick(list), 1000)
  let timer
  filter.addEventListener('input', () => {
    clearTimeout(timer)
    timer = setTimeout(search, 150)
  })
  $('#sources').addEventListener('click', (e) => {
    const choice = e.target.closest('[data-source]')
    if (!choice) return
    source = choice.dataset.source
    for (const el of $('#sources').children) el.setAttribute('aria-pressed', el === choice)
    search()
  })
  tree.addEventListener('click', (e) => {
    const c = e.target.closest('[data-action="toggle"], [data-action="retryBranch"]')
    if (!c) return
    const key = c.dataset.project
    if (c.dataset.action === 'retryBranch') return guarded(() => fetch(key))
    const n = node(key)
    n.open = !n.open
    if (n.open && n.status === 'ok' && key !== current) fetch(key, true)
    else if (n.open && n.status !== 'loading') fetch(key)
    render()
  })

  return {
    setProjects(items) {
      projects = items
      render()
    },
    // Open a project only when it becomes current or a new agent is chosen in it.
    // Repeated calls for the same view keep a branch the user collapsed closed.
    setCurrent(key, id = null) {
      if (key && (key !== current || (id && id !== selected))) node(key).open = true
      current = key
      selected = id
      render()
    },
    // The page keeps the lists of open branches current; a closed one loads again on opening.
    isOpen: (key) => !!nodes.get(key)?.open,
    update(key, agents) {
      const n = node(key)
      n.writes++
      n.agents = [...agents].sort(newestFirst)
      n.status = 'ok'
      n.error = ''
      render()
    },
    find: (key, id) => node(key).agents.find((a) => a.agent_id === id),
    clearSearch() {
      filter.value = ''
      search()
    },
  }
}

export function installDrop(openDialog, add) {
  const rail = $('#rail')
  let over = 0
  function clear() {
    over = 0
    rail.classList.remove('dropping')
  }
  rail.addEventListener('dragenter', (event) => {
    event.preventDefault()
    ++over
    rail.classList.add('dropping')
  })
  rail.addEventListener('dragleave', () => {
    if (--over <= 0) clear()
  })
  rail.addEventListener('dragover', (event) => {
    event.preventDefault()
    event.dataTransfer.dropEffect = 'copy'
  })
  rail.addEventListener('drop', (event) => {
    event.preventDefault()
    clear()
    const transfer = event.dataTransfer
    // OS drag data is available synchronously only during drop. Never upload directory contents.
    const item = Array.from(transfer.items).find((i) => i.kind === 'file')
    const entry = item?.webkitGetAsEntry?.()
    const file = transfer.files[0]
    const uri = transfer
      .getData('text/uri-list')
      .split(/\r?\n/)
      .filter((s) => s && !s.startsWith('#'))
    const text = transfer.getData('text/plain').trim()
    const path = uri[0] || file?.path || (text.startsWith('/') || text.startsWith('file:') ? text : '')
    guarded(async () => {
      if (transfer.files.length > 1 || uri.length > 1) throw Error('请一次拖入一个文件夹')
      if (entry?.isFile) throw Error('请拖入文件夹，不能使用单个文件')
      if (path) return add(path)
      const name = entry?.name || file?.name
      if (!name) throw Error('请拖入本机文件夹，或点击「添加项目」填写路径')
      const metadata =
        entry?.isDirectory && file ? { size: file.size, modified: file.lastModified } : {}
      const { paths, match } = await post('operator/project_candidates', { name, ...metadata })
      if (match) return add(match)
      openDialog({ name, paths })
    })
  })
  window.addEventListener('dragend', clear)
}
