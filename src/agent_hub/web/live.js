// The console's event stream and the scopes that pair a snapshot with the events after it
// (L2 contract §3, §5). Only connection and ordering live here; the page decides what a
// snapshot or an event means.

export const RETRY = [500, 1000, 2000, 4000, 5000]
export const TITLE_RETRY = [1000, 2000, 4000]
// Waits before a new stream while the stream and its snapshots come from different server
// instances (app.js restart()).
export const RESTART = [1000, 2000, 4000, 8000, 16000, 30000]
const LIMIT = 256
const TYPES = [
  'connected',
  'resync',
  'agent.updated',
  'turn.started',
  'turn.delta',
  'turn.answer',
  'turn.trace',
  'turn.finished',
  'session.changed',
  'agent.commands',
]

// One rule for every reply that lands after an await: it writes only if its data is at least as
// new as what the page shows. The lists, the conversation and each turn's trace know the place
// in the event stream of what they show (a snapshot's sync_seq, or the seq of the last event
// applied); a branch of the project tree, fed from two lists, counts its writes instead. A reply
// with a sync_seq sits at that place. One without (agent/send, any failure) sits where the page
// was when it was asked, so it writes only if nothing was written since. A reply behind what is
// shown is dropped, success or failure, and the caller asks again if it still needs the data.
// `land` answers, and moves the place to the reply's when it writes. An event is newer than
// what is shown only if its seq is past the place (`e.seq > place`).
export function land(slot, field, at) {
  if (!(at >= slot[field])) return false
  slot[field] = at
  return true
}

// One snapshot and the events after it. 'syncing' while its snapshot loads, 'unsynced' after
// a load failed, 'synced' once the snapshot is shown. Until it is synced, events wait in
// `buffer`; past LIMIT they are dropped and the snapshot loads again once it arrives.
export const scope = (fields = {}) => ({
  state: 'unsynced',
  gen: 0,
  buffer: [],
  overflowed: false,
  attempt: 0,
  timer: null,
  ...fields,
})
export function halt(s) {
  clearTimeout(s.timer)
  s.timer = null
}
// A new load: answers and timers of earlier loads are void.
export function begin(s) {
  halt(s)
  s.state = 'syncing'
  s.buffer = []
  s.overflowed = false
  return ++s.gen
}
export function queue(s, event) {
  if (s.overflowed) return
  if (s.buffer.length >= LIMIT) {
    s.buffer = []
    s.overflowed = true
    return
  }
  s.buffer.push(event)
}
// The snapshot is shown. Returns the events that waited for it, or null when some were
// dropped: then the caller loads again.
export function commit(s) {
  s.state = 'synced'
  s.attempt = 0
  const pending = s.overflowed ? null : s.buffer
  s.buffer = []
  s.overflowed = false
  return pending
}
// A failed load keeps what is shown and tries again, backing off.
export function retry(s, run) {
  halt(s)
  s.state = 'unsynced'
  const gen = s.gen
  s.timer = setTimeout(
    () => {
      s.timer = null
      if (gen === s.gen) run()
    },
    RETRY[Math.min(s.attempt++, RETRY.length - 1)],
  )
}

// One EventSource. `on(type, data)` gets its events until it is closed. After an error it
// opens again, backing off (the browser alone would wait seconds), and every open ends in a
// `connected`. `ready` settles with the first one, or fails with the first error before it.
export function connect(url, on) {
  let source = null,
    timer = null,
    attempt = 0,
    closed = false,
    opened,
    failed
  const ready = new Promise((resolve, reject) => ((opened = resolve), (failed = reject)))
  ready.catch(() => {})
  function open() {
    const here = new EventSource(url)
    source = here
    for (const type of TYPES)
      here.addEventListener(type, (ev) => {
        if (closed || source !== here) return
        const data = JSON.parse(ev.data)
        if (type === 'connected') {
          attempt = 0
          opened()
        }
        on(type, data)
      })
    here.onerror = () => {
      here.close()
      if (closed || source !== here) return
      failed(Error('无法连接服务的事件流，请重试'))
      timer = setTimeout(open, RETRY[Math.min(attempt++, RETRY.length - 1)])
    }
  }
  open()
  return {
    ready,
    close() {
      closed = true
      clearTimeout(timer)
      source?.close()
    },
  }
}
