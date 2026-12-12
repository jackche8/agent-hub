import { $, guarded, post } from './shared.js'

export async function addProject(path) {
  const project = await post('operator/project_add', { path })
  location.assign('?project=' + project.key)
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
