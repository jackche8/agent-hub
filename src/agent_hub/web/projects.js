import { $, button, esc, guarded, icon, post } from './shared.js'

export async function addProject(path) {
  const project = await post('operator/project_add', { path })
  location.assign('?project=' + project.key)
}

function projectNode(p, active, expanded) {
  const arrow = icon('chevronRight')
  const label = `${icon('folder')}<span class="ellipsis"${active ? ' id="folderName"' : ''}>${esc(p.name)}</span>`
  const attrs = `class="project-row" data-project="${p.key}" title="${esc(p.folder)}"`
  const link = `<a ${attrs} href="?project=${p.key}">${expanded ? '' : arrow}${label}</a>`
  const create = button(
    'create',
    '',
    'plus',
    'icon text create-child',
    `data-project="${p.key}" aria-label="在 ${esc(p.name)} 新建子代理" title="新建子代理"`,
  )
  const node = document.createElement('div')
  node.className = 'project-node'
  if (active) node.id = 'activeProject'
  if (active || expanded) {
    const header = active
      ? `<summary ${attrs}>${arrow}${label}</summary>`
      : `<summary class="branch">${arrow}${link}</summary>`
    node.innerHTML = `<details open>${header}<div class="project-body"${active ? ' id="agents"' : ''}></div></details>${create}`
  } else {
    node.innerHTML = link + create
  }
  return node
}

export function projectTree(projects, key, agentRows) {
  const tree = $('#tree')
  const list = $('#projects')
  const filter = $('#filter')
  const saved = JSON.parse(sessionStorage.getItem('project-tree'))
  sessionStorage.removeItem('project-tree')
  const previous = saved?.key === key ? saved : null
  if (previous) {
    filter.value = previous.search
    // Reserve the quota panel's space while loading so scrollTop isn't clamped.
    $('#usage').style.minHeight = previous.usage + 'px'
  }
  const branches = projects.map((p) => {
    const agents = previous?.expanded[p.key] || []
    const node = projectNode(p, p.key === key, agents.length > 0)
    return { key: p.key, text: (p.folder + ' ' + p.name).toLowerCase(), node, agents, html: '' }
  })
  const current = branches.find((p) => p.key === key)
  $('#projectCount').textContent = branches.length
  list.replaceChildren(...branches.map((p) => p.node))

  let lastSearch
  function update(agents) {
    if (agents && current) current.agents = agents
    const search = filter.value.trim().toLowerCase()
    for (const p of branches) {
      if (p !== current && search === lastSearch) continue
      const matches = p.text.includes(search)
      const html = agentRows(p.agents, matches ? '' : search, p.key)
      if (html !== p.html) {
        p.node.querySelector('.project-body').innerHTML = html
        p.html = html
      }
      p.node.hidden = !matches && !html
    }
    lastSearch = search
    $('#noMatches').hidden = !!list.querySelector('.project-node:not([hidden])')
  }
  filter.oninput = () => {
    if (current) current.node.querySelector('details').open = true
    update()
  }

  // Links open a new document. Carry only the labels of open branches across the
  // navigation. Conversations, profiles and live status stay project-specific.
  list.onclick = (event) => {
    const target = event.target.closest('[data-project]')?.dataset.project
    if (!target || target === key || event.ctrlKey || event.metaKey || event.shiftKey) return
    const expanded = {}
    for (const p of branches) {
      if (!p.agents.length || !p.node.querySelector('details[open]')) continue
      expanded[p.key] = p.agents.map(({ agent_id, backend, name, model }) => ({
        agent_id,
        backend,
        name,
        model,
      }))
    }
    const search = filter.value
    const scroll = tree.scrollTop
    const usage = $('#usage').clientHeight
    sessionStorage.setItem(
      'project-tree',
      JSON.stringify({ key: target, expanded, search, scroll, usage }),
    )
  }
  // On phones the tree has no layout until the menu is opened.
  let pendingScroll = previous?.scroll
  function restoreScroll() {
    if (pendingScroll == null || !tree.clientHeight) return
    tree.scrollTop = pendingScroll
    pendingScroll = null
  }
  update()
  restoreScroll()
  return { update, restoreScroll }
}

export function installDrop(openDialog) {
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
      if (path) return addProject(path)
      const name = entry?.name || file?.name
      if (!name) throw Error('请拖入本机文件夹，或点击「添加项目」填写路径')
      const metadata =
        entry?.isDirectory && file ? { size: file.size, modified: file.lastModified } : {}
      const { paths, match } = await post('operator/project_candidates', { name, ...metadata })
      if (match) return addProject(match)
      openDialog({ name, paths })
    })
  })
  window.addEventListener('dragend', clear)
}
