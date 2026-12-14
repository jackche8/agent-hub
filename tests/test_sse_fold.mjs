/**
 * Runnable verification harness for L2-contract.md frontend SSE sync, folding, and `at`-offset rendering.
 * Run: node tests/test_sse_fold.mjs
 */
import assert from 'node:assert/strict'

// ============================================================================
// Part A: Reference Frontend Engine (mirrors L2-contract.md §4 & §5.3 verbatim)
// ============================================================================

const MAX_CLIENT_BUFFER = 256
const RETRY_DELAYS_MS = [500, 1000, 2000, 4000, 5000]
const TITLE_RETRY_DELAYS_MS = [1000, 2000, 4000]

/**
 * Pure presentation helper: convert one turn snapshot into ordered render blocks.
 * - Explicit rule for turns WITH integer `at` on any trace entry (AGY L2):
 *   slice `answer` by Unicode code points (`Array.from`) so JS matches Python `len(str)`
 *   and never splits UTF-16 surrogate pairs (emoji, CJK Ext-B, etc.).
 * - Explicit rule for turns WITHOUT `at` (Codex and pre-L2 AGY history):
 *   render all trace entries first (interleaving `kind === 'message'` and tool cards),
 *   then render `answer` as a single block at the end.
 */
export function buildRenderBlocks(turn) {
  const trace = turn.trace || []
  const answer = turn.answer || ''
  const hasOffsets = trace.some((t) => typeof t.at === 'number')

  if (!hasOffsets) {
    const blocks = []
    for (const t of trace) {
      if (t.kind === 'message') {
        blocks.push({ type: 'text', text: t.output || '' })
      } else {
        const last = blocks.at(-1)
        if (last?.type === 'tools') last.items.push(t)
        else blocks.push({ type: 'tools', items: [t] })
      }
    }
    if (answer) blocks.push({ type: 'text', text: answer })
    return blocks
  }

  const chars = Array.from(answer)
  const blocks = []
  let cursor = 0

  for (const t of trace) {
    if (typeof t.at === 'number') {
      const pos = Math.max(cursor, Math.min(t.at, chars.length))
      if (pos > cursor) {
        blocks.push({ type: 'text', text: chars.slice(cursor, pos).join('') })
        cursor = pos
      }
    }
    const last = blocks.at(-1)
    if (last?.type === 'tools') last.items.push(t)
    else blocks.push({ type: 'tools', items: [t] })
  }

  if (cursor < chars.length) {
    blocks.push({ type: 'text', text: chars.slice(cursor).join('') })
  }
  return blocks
}

export function createSyncEngine(deps) {
  let es = null
  let activeConnId = 0
  let connBootId = null

  // Map<`${projectKey}\0${backend}`, ListScope>
  // state: 'unsynced' | 'syncing' | 'synced'
  const listScopes = new Map()
  const listKey = (projectKey, backend) => `${projectKey}\0${backend}`

  const convScope = {
    state: 'unsynced',
    gen: 0,
    titleGen: 0,
    projectKey: null,
    agentId: null,
    backend: null,
    targetMeta: null, // R5-2: minimal identity { agent_id, name, backend } for safe lose() before list loads
    sessionId: null,
    msgSeq: -1,
    sessionSeq: -1,
    buffer: [],
    overflowed: false,
    retryAttempt: 0,
    retryTimer: null,
    titleRetryTimer: null,
  }

  const state = {
    tree: new Map(), // `${projectKey}\0${backend}` -> Map<agent_id, summary>
    current: null,
    missing: null,
    sessions: null,
    turns: [],
    paintLog: [],
  }

  function clearRetry(scope) {
    if (scope.retryTimer !== null) {
      deps.clearTimer(scope.retryTimer)
      scope.retryTimer = null
    }
    if ('titleRetryTimer' in scope && scope.titleRetryTimer !== null) {
      deps.clearTimer(scope.titleRetryTimer)
      scope.titleRetryTimer = null
    }
  }

  function pushBuffered(scope, item) {
    if (scope.overflowed) return
    if (scope.buffer.length >= MAX_CLIENT_BUFFER) {
      scope.buffer = []
      scope.overflowed = true
      return
    }
    scope.buffer.push(item)
  }

  function getOrCreateListScope(projectKey, backend) {
    const k = listKey(projectKey, backend)
    if (!listScopes.has(k)) {
      listScopes.set(k, {
        projectKey,
        backend,
        state: 'unsynced',
        gen: 0,
        seq: -1,
        buffer: [],
        overflowed: false,
        retryAttempt: 0,
        retryTimer: null,
      })
    }
    return listScopes.get(k)
  }

  function connectSSE(projectKey, agentId, backend = null, targetHint = null) {
    if (es) es.close()
    const connId = ++activeConnId
    connBootId = null

    const targetChanged =
      (agentId ? projectKey : null) !== convScope.projectKey ||
      (agentId || null) !== convScope.agentId ||
      (agentId ? backend : null) !== convScope.backend

    // Cancel any pending retries for old connection
    clearRetry(convScope)
    for (const s of listScopes.values()) clearRetry(s)

    convScope.gen++
    convScope.titleGen++
    convScope.state = agentId ? 'syncing' : 'unsynced'
    convScope.projectKey = agentId ? projectKey : null
    convScope.agentId = agentId || null
    convScope.backend = agentId ? backend : null
    convScope.buffer = []
    convScope.overflowed = false
    convScope.retryAttempt = 0

    // R5-2 fix: keep minimal target identity (known() equivalent) so lose() never receives null
    // if the newly navigated agent is deleted before agent/list resolves.
    if (agentId) {
      const fromTree = projectKey && backend ? state.tree.get(listKey(projectKey, backend))?.get(agentId) : null
      const base = targetHint || fromTree
      convScope.targetMeta = base
        ? { agent_id: agentId, name: base.name || agentId, backend: base.backend || backend || '' }
        : { agent_id: agentId, name: agentId, backend: backend || '' }
    } else {
      convScope.targetMeta = null
    }

    // R4-3 fix: when navigation target changes (e.g. Agent A -> Agent B), immediately clear
    // old conversation ownership so syncConversation never passes Agent A's session_id or
    // renders Agent A's history under Agent B's header. Same-agent resync keeps trusted view.
    if (targetChanged) {
      convScope.sessionId = null
      convScope.msgSeq = -1
      convScope.sessionSeq = -1
      state.current = null
      state.sessions = null
      state.turns = []
      if (agentId) state.missing = null
    }

    if (projectKey && backend) getOrCreateListScope(projectKey, backend)

    const url =
      projectKey && agentId
        ? `/api/events?project=${encodeURIComponent(projectKey)}&agent_id=${encodeURIComponent(agentId)}`
        : '/api/events'
    const source = deps.openEventSource(url, (type, data) => {
      if (connId !== activeConnId) return
      onSSE(connId, type, data)
    })
    es = source
    return connId
  }

  function scheduleListRetry(scope, connId, failedGen) {
    clearRetry(scope)
    const delay = RETRY_DELAYS_MS[Math.min(scope.retryAttempt, RETRY_DELAYS_MS.length - 1)]
    scope.retryAttempt++
    scope.retryTimer = deps.setTimer(() => {
      scope.retryTimer = null
      if (connId !== activeConnId || failedGen !== scope.gen) return
      syncAgentList(scope.projectKey, scope.backend)
    }, delay)
  }

  function scheduleConvRetry(connId, failedGen) {
    clearRetry(convScope)
    const delay = RETRY_DELAYS_MS[Math.min(convScope.retryAttempt, RETRY_DELAYS_MS.length - 1)]
    convScope.retryAttempt++
    convScope.retryTimer = deps.setTimer(() => {
      convScope.retryTimer = null
      if (connId !== activeConnId || failedGen !== convScope.gen) return
      syncConversation()
    }, delay)
  }

  async function syncAgentList(projectKey, backend) {
    const connId = activeConnId
    const scope = getOrCreateListScope(projectKey, backend)
    clearRetry(scope)
    const gen = ++scope.gen
    scope.state = 'syncing'
    scope.buffer = []
    scope.overflowed = false

    let res
    try {
      res = await deps.call('agent/list', backend, {}, projectKey)
    } catch {
      if (gen !== scope.gen || connId !== activeConnId) return
      // Keep last trusted tree slice; stay unsynced and retry with backoff.
      scope.state = 'unsynced'
      scheduleListRetry(scope, connId, gen)
      return
    }

    if (gen !== scope.gen || connId !== activeConnId) return
    if (connBootId && res.boot_id !== connBootId) {
      connectSSE(convScope.projectKey, convScope.agentId, convScope.backend)
      return
    }

    const slice = new Map()
    for (const a of res.agents) slice.set(a.agent_id, { ...a })
    state.tree.set(listKey(projectKey, backend), slice)
    scope.seq = res.sync_seq
    scope.retryAttempt = 0
    scope.state = 'synced'

    if (projectKey === convScope.projectKey && backend === convScope.backend && convScope.agentId) {
      const fresh = slice.get(convScope.agentId)
      if (!fresh) {
        handleCurrentAgentLost()
        scope.buffer = []
        scope.overflowed = false
        return
      }
      state.current = { ...fresh }
      if (
        convScope.state === 'synced' &&
        fresh.active_session_id !== convScope.sessionId &&
        scope.seq > Math.min(convScope.sessionSeq, convScope.msgSeq)
      ) {
        syncConversation()
      }
    }

    if (scope.overflowed) {
      scope.buffer = []
      scope.overflowed = false
      syncAgentList(projectKey, backend)
      return
    }

    const pending = scope.buffer
    scope.buffer = []
    for (const e of pending) {
      if (gen !== scope.gen || connId !== activeConnId || scope.state !== 'synced') break
      applyListEvent(e)
    }
  }

  async function syncConversation(hintSessionId = null) {
    if (!convScope.projectKey || !convScope.agentId || !convScope.backend) return
    const connId = activeConnId
    const { projectKey, agentId, backend } = convScope
    clearRetry(convScope)
    const gen = ++convScope.gen
    convScope.titleGen++
    convScope.state = 'syncing'
    convScope.buffer = []
    convScope.overflowed = false

    let sessionsRes, historyRes
    try {
      // R4-3 fix: only reuse state.current.active_session_id when it belongs to THIS (projectKey, agentId)
      // AND we already have a synced session for it; initial load for a newly selected agent omits session_id.
      const ownedCurrent =
        state.current &&
        state.current.project_key === projectKey &&
        state.current.agent_id === agentId
          ? state.current.active_session_id
          : null
      let targetSession = hintSessionId || (convScope.sessionId ? ownedCurrent : null)
      for (let tries = 0; tries < 3; tries++) {
        ;[sessionsRes, historyRes] = await Promise.all([
          deps.call('session/list', backend, { agent_id: agentId }, projectKey),
          deps.call(
            'agent/messages',
            backend,
            { agent_id: agentId, ...(targetSession ? { session_id: targetSession } : {}), limit: 10000 },
            projectKey,
          ),
        ])
        if (gen !== convScope.gen || connId !== activeConnId) return
        if (sessionsRes.active_session_id === historyRes.session_id) break
        targetSession = sessionsRes.active_session_id
      }
      if (sessionsRes.active_session_id !== historyRes.session_id) {
        throw Object.assign(new Error('会话正在切换，请稍后重试'), { code: 'SESSION_SWITCHING' })
      }
    } catch (err) {
      if (gen !== convScope.gen || connId !== activeConnId) return
      if (err?.code === 'AGENT_NOT_FOUND') {
        handleCurrentAgentLost()
        return
      }
      // Keep last trusted conversation screen; mark unsynced and retry with backoff.
      // NEVER set 'synced' here so buffered/new events cannot corrupt stale state.
      convScope.state = 'unsynced'
      scheduleConvRetry(connId, gen)
      return
    }

    if (connBootId && (sessionsRes.boot_id !== connBootId || historyRes.boot_id !== connBootId)) {
      connectSSE(projectKey, agentId, backend)
      return
    }

    convScope.sessionId = historyRes.session_id
    convScope.sessionSeq = sessionsRes.sync_seq
    convScope.msgSeq = historyRes.sync_seq
    convScope.retryAttempt = 0
    convScope.state = 'synced'

    state.sessions = sessionsRes
    state.turns = historyRes.items.map((t) => ({ ...t, trace: (t.trace || []).map((x) => ({ ...x })) }))
    state.paintLog.push({ kind: 'snapshot', sessionId: convScope.sessionId, turns: snapshotTurns() })

    if (convScope.overflowed) {
      convScope.buffer = []
      convScope.overflowed = false
      syncConversation()
      return
    }

    const pending = convScope.buffer
    convScope.buffer = []
    for (const ev of pending) {
      if (gen !== convScope.gen || connId !== activeConnId || convScope.state !== 'synced') break
      applyConvEvent(ev.type, ev.data)
    }

    const listScope = listScopes.get(listKey(projectKey, backend))
    if (
      gen === convScope.gen &&
      convScope.state === 'synced' &&
      listScope &&
      listScope.state === 'synced' &&
      state.current?.active_session_id &&
      state.current.active_session_id !== convScope.sessionId &&
      listScope.seq > Math.min(convScope.sessionSeq, convScope.msgSeq)
    ) {
      syncConversation()
    }
  }

  async function refreshSessionTitles(targetSeq, attempt = 0) {
    if (convScope.state !== 'synced') return
    const connId = activeConnId
    const gen = convScope.gen
    if (convScope.titleRetryTimer !== null) {
      deps.clearTimer(convScope.titleRetryTimer)
      convScope.titleRetryTimer = null
    }
    const titleGen = ++convScope.titleGen
    const { projectKey, agentId, backend } = convScope
    if (!backend) return

    let res
    try {
      res = await deps.call('session/list', backend, { agent_id: agentId }, projectKey)
    } catch {
      if (
        gen !== convScope.gen ||
        titleGen !== convScope.titleGen ||
        connId !== activeConnId ||
        convScope.state !== 'synced'
      ) {
        return
      }
      // Bounded retry on transient title refresh failure (3 attempts: 1s, 2s, 4s).
      if (attempt < TITLE_RETRY_DELAYS_MS.length) {
        const delay = TITLE_RETRY_DELAYS_MS[attempt]
        convScope.titleRetryTimer = deps.setTimer(() => {
          convScope.titleRetryTimer = null
          if (
            gen !== convScope.gen ||
            titleGen !== convScope.titleGen ||
            connId !== activeConnId ||
            convScope.state !== 'synced'
          ) {
            return
          }
          refreshSessionTitles(targetSeq, attempt + 1)
        }, delay)
      }
      return
    }
    if (
      gen !== convScope.gen ||
      titleGen !== convScope.titleGen ||
      connId !== activeConnId ||
      convScope.state !== 'synced'
    ) {
      return
    }
    if (connBootId && res.boot_id !== connBootId) {
      connectSSE(projectKey, agentId, backend)
      return
    }
    // R3-1 fix: if active_session_id diverged from the displayed history, do NOT advance
    // sessionSeq or patch dropdown alone; immediately trigger a full conversation resync.
    if (res.active_session_id !== convScope.sessionId) {
      syncConversation(res.active_session_id)
      return
    }
    convScope.sessionSeq = Math.max(convScope.sessionSeq, targetSeq, res.sync_seq)
    state.sessions = res
  }

  function onSSE(connId, type, data) {
    if (type === 'connected' || type === 'resync') {
      if (type === 'connected') connBootId = data.boot_id
      for (const s of [...listScopes.values()]) {
        syncAgentList(s.projectKey, s.backend)
      }
      if (convScope.projectKey && convScope.agentId) {
        syncConversation()
      }
      return
    }

    if (!connBootId || data.boot_id !== connBootId) return

    if (type === 'agent.updated') {
      const scope = listScopes.get(listKey(data.project_key, data.backend))
      if (scope) {
        if (scope.state !== 'synced') pushBuffered(scope, data)
        else applyListEvent(data)
      }
      return
    }

    if (data.project_key !== convScope.projectKey || data.agent_id !== convScope.agentId) return
    if (convScope.state !== 'synced') {
      pushBuffered(convScope, { type, data })
    } else {
      applyConvEvent(type, data)
    }
  }

  function applyListEvent(e) {
    const scope = listScopes.get(listKey(e.project_key, e.backend))
    if (!scope || scope.state !== 'synced' || e.seq <= scope.seq) return
    scope.seq = e.seq

    const k = listKey(e.project_key, e.backend)
    const slice = state.tree.get(k) || new Map()
    state.tree.set(k, slice)
    const isCurrent = e.project_key === convScope.projectKey && e.agent_id === convScope.agentId

    if (e.deleted || e.closed) {
      slice.delete(e.agent_id)
      if (isCurrent) handleCurrentAgentLost()
      return
    }

    slice.set(e.agent_id, { ...e })
    if (isCurrent) {
      state.current = { ...e }
      if (
        convScope.state === 'synced' &&
        e.active_session_id !== convScope.sessionId &&
        e.seq > Math.min(convScope.sessionSeq, convScope.msgSeq)
      ) {
        syncConversation()
      }
    }
  }

  function applyConvEvent(type, e) {
    if (convScope.state !== 'synced') return

    if (type === 'session.changed') {
      if (e.reason === 'titled') {
        if (e.seq > convScope.sessionSeq) refreshSessionTitles(e.seq)
        return
      }
      if (e.seq > Math.min(convScope.sessionSeq, convScope.msgSeq)) {
        syncConversation()
      }
      return
    }

    if (e.session_id !== convScope.sessionId) return
    if (e.seq <= convScope.msgSeq) return
    convScope.msgSeq = e.seq

    if (type === 'turn.started') {
      if (!state.turns.some((t) => t.turn_id === e.turn_id)) {
        state.turns.push({
          turn_id: e.turn_id,
          session_id: e.session_id,
          action: e.action,
          prompt: e.prompt,
          source: e.source,
          status: 'running',
          inherited: Boolean(e.inherited),
          rollbackable: Boolean(e.rollbackable),
          created_at: e.created_at,
          answer: '',
          trace: [],
        })
        state.paintLog.push({ kind: 'turn', turn_id: e.turn_id, turns: snapshotTurns() })
      }
      return
    }

    const turn = state.turns.find((t) => t.turn_id === e.turn_id)
    if (!turn) {
      syncConversation()
      return
    }

    if (type === 'turn.delta') {
      turn.answer = (turn.answer || '') + e.delta
    } else if (type === 'turn.answer') {
      turn.answer = e.answer
    } else if (type === 'turn.trace') {
      if (!turn.trace) turn.trace = []
      if (e.index < 0 || e.deleteCount < 0 || e.index + e.deleteCount > turn.trace.length) {
        syncConversation()
        return
      }
      turn.trace.splice(e.index, e.deleteCount, ...e.entries)
      // R4-2 fix: Codex candidate switch updates trace and answer atomically in a single fold/paint.
      if (Object.hasOwn(e, 'answer')) {
        turn.answer = e.answer
      }
    } else if (type === 'turn.finished') {
      Object.assign(turn, {
        status: e.status,
        answer: e.answer,
        usage: e.usage,
        error: e.error,
        workspace_changed: e.workspace_changed,
        workspace_note: e.workspace_note,
        ...(Object.hasOwn(e, 'inherited') ? { inherited: Boolean(e.inherited) } : {}),
        ...(Object.hasOwn(e, 'rollbackable') ? { rollbackable: Boolean(e.rollbackable) } : {}),
        finished_at: e.finished_at,
      })
    }
    state.paintLog.push({
      kind: type,
      turn_id: turn.turn_id,
      blocks: buildRenderBlocks(turn),
      answer: turn.answer,
      traceLen: (turn.trace || []).length,
    })
  }

  function handleCurrentAgentLost() {
    // R5-2 fix: always supply a valid non-null agent descriptor (never lose(null)) and
    // never borrow the previous agent's turns if the new target never synced history.
    const ownedCurrent =
      state.current &&
      state.current.project_key === convScope.projectKey &&
      state.current.agent_id === convScope.agentId
        ? state.current
        : null
    const agent =
      ownedCurrent ||
      convScope.targetMeta || {
        agent_id: convScope.agentId || '',
        name: convScope.agentId || '未知 Agent',
        backend: convScope.backend || '',
      }
    const turns = convScope.sessionId ? state.turns : []
    try {
      if (deps.onLose) deps.onLose(agent, turns)
      state.missing = { agent, turns }
    } finally {
      connectSSE(null, null, null)
    }
  }

  function snapshotTurns() {
    return state.turns.map((t) => ({
      turn_id: t.turn_id,
      status: t.status,
      answer: t.answer,
      trace: (t.trace || []).map((x) => ({ ...x })),
      blocks: buildRenderBlocks(t),
    }))
  }

  return {
    connectSSE,
    syncAgentList,
    syncConversation,
    refreshSessionTitles,
    listScopes,
    convScope,
    state,
  }
}

// ============================================================================
// Part B: Deterministic Test Harness & Automated Counterexample Verification
// ============================================================================

function deferred() {
  let resolve, reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function createMockEnv() {
  const listeners = new Map()
  let nextEsId = 0
  const calls = []
  let nextTimerId = 1
  const timers = new Map()

  const deps = {
    openEventSource(url, handler) {
      const id = ++nextEsId
      listeners.set(id, { url, handler, closed: false })
      return {
        id,
        close() {
          const rec = listeners.get(id)
          if (rec) rec.closed = true
        },
      }
    },
    call(path, backend, params, projectKey) {
      const d = deferred()
      calls.push({ path, backend, params, projectKey, ...d })
      return d.promise
    },
    setTimer(fn, delay) {
      const id = nextTimerId++
      timers.set(id, { fn, delay })
      return id
    },
    clearTimer(id) {
      timers.delete(id)
    },
    onLose(agent, turns) {
      // Mirrors baseline web/app.js:107,124,332-343: agent.name and agent.backend must be readable!
      assert(agent && typeof agent === 'object', 'lose(agent) must never receive null/undefined')
      assert(typeof agent.name === 'string' && agent.name.length > 0, 'lose(agent.name) must be non-empty string')
      assert(typeof agent.backend === 'string', 'lose(agent.backend) must be string')
      assert(Array.isArray(turns), 'lose(turns) must be array')
    },
  }

  const engine = createSyncEngine(deps)

  function activeUrl() {
    const active = [...listeners.values()].filter((l) => !l.closed).at(-1)
    return active ? active.url : null
  }

  function emit(type, data) {
    const active = [...listeners.values()].filter((l) => !l.closed).at(-1)
    assert(active, 'no active EventSource')
    active.handler(type, data)
  }

  function takeCall(path) {
    const i = calls.findIndex((c) => c.path === path)
    assert(i >= 0, `expected call ${path}, queue=[${calls.map((c) => c.path).join(',')}]`)
    return calls.splice(i, 1)[0]
  }

  async function flushMicrotasks() {
    for (let i = 0; i < 8; i++) await Promise.resolve()
  }

  async function fireNextTimer() {
    const first = timers.entries().next()
    assert(!first.done, 'expected scheduled retry timer')
    const [id, { fn }] = first.value
    timers.delete(id)
    fn()
    await flushMicrotasks()
  }

  return { engine, calls, timers, emit, takeCall, flushMicrotasks, fireNextTimer, activeUrl }
}

const BOOT = 'b0010001'
const P = 'proj_1'
const A = 'agt_1'

const agentSummary = (overrides = {}) => ({
  boot_id: BOOT,
  seq: 1,
  project_key: P,
  agent_id: A,
  backend: 'agy',
  name: 'AGY',
  model: 'gemini',
  source: 'console',
  status: 'idle',
  active_session_id: 'ses_A',
  active_turn_id: null,
  active_started_at: null,
  last_finished_at: null,
  closed: false,
  deleted: false,
  conflict: null,
  created_at: '2026-12-13T00:00:00Z',
  ...overrides,
})

// ---- Test 1: R3-1 Exact Reviewer Counterexample (title refresh must NOT swallow session switch) ----
async function test_r3_1_title_refresh_does_not_swallow_switch() {
  const { engine, emit, takeCall, flushMicrotasks } = createMockEnv()
  engine.connectSSE(P, A, 'agy')
  emit('connected', { boot_id: BOOT, seq: 9 })

  const listReq = takeCall('agent/list')
  const sessReq = takeCall('session/list')
  const msgReq = takeCall('agent/messages')

  // Exact reviewer R3-1 sequence:
  // 1) session/list@9 reads A; titled@10 arrives in buffer during sync
  emit('session.changed', { boot_id: BOOT, seq: 10, project_key: P, agent_id: A, active_session_id: 'ses_A', reason: 'titled' })
  // 2) Another client switches to B; messages@14 for old session A resolves alongside session/list@9
  listReq.resolve({ boot_id: BOOT, sync_seq: 9, agents: [agentSummary({ active_session_id: 'ses_A' })] })
  sessReq.resolve({ boot_id: BOOT, sync_seq: 9, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'New session' }] })
  msgReq.resolve({ boot_id: BOOT, sync_seq: 14, session_id: 'ses_A', items: [{ turn_id: 'tA1', status: 'completed', answer: 'from A', trace: [] }] })
  await flushMicrotasks()

  assert.equal(engine.convScope.sessionId, 'ses_A')
  assert.equal(engine.convScope.sessionSeq, 9)
  assert.equal(engine.convScope.msgSeq, 14)

  // Replay of titled@10 triggered refreshSessionTitles -> returns B's session/list@14!
  const titleReq = takeCall('session/list')
  titleReq.resolve({
    boot_id: BOOT,
    sync_seq: 14,
    active_session_id: 'ses_B',
    items: [
      { session_id: 'ses_A', title: 'Titled A' },
      { session_id: 'ses_B', title: 'Session B' },
    ],
  })
  await flushMicrotasks()

  // Delayed switched@13 and agent.updated@14 arrive after title refresh resolved
  emit('session.changed', { boot_id: BOOT, seq: 13, project_key: P, agent_id: A, active_session_id: 'ses_B', reason: 'switched' })
  emit('agent.updated', agentSummary({ seq: 14, active_session_id: 'ses_B' }))

  // Full resync MUST have been triggered immediately with hint ses_B (without advancing sessionSeq to 14 on A)!
  assert.equal(engine.convScope.state, 'syncing')
  const resyncSess = takeCall('session/list')
  const resyncMsgs = takeCall('agent/messages')
  assert.equal(resyncMsgs.params.session_id, 'ses_B')
  resyncSess.resolve({ boot_id: BOOT, sync_seq: 15, active_session_id: 'ses_B', items: [{ session_id: 'ses_B', title: 'Session B' }] })
  resyncMsgs.resolve({ boot_id: BOOT, sync_seq: 15, session_id: 'ses_B', items: [{ turn_id: 'tB1', status: 'completed', answer: 'from B', trace: [] }] })
  await flushMicrotasks()

  assert.equal(engine.convScope.state, 'synced')
  assert.equal(engine.convScope.sessionId, 'ses_B')
  assert.equal(engine.state.turns[0].answer, 'from B')
}

// ---- Test 2: R3-2 Counterexample A (agent/list failure must NOT get stuck in syncing) ----
async function test_r3_2a_agent_list_failure_recovers() {
  const { engine, timers, emit, takeCall, flushMicrotasks, fireNextTimer } = createMockEnv()
  engine.connectSSE(P, A, 'agy')
  emit('connected', { boot_id: BOOT, seq: 1 })

  // Establish initial trusted view
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 1, agents: [agentSummary({ status: 'idle' })] })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 1, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  takeCall('agent/messages').resolve({ boot_id: BOOT, sync_seq: 1, session_id: 'ses_A', items: [] })
  await flushMicrotasks()
  assert.equal(engine.state.tree.get(`${P}\0agy`).get(A).status, 'idle')

  // Trigger resync and inject HTTP failure on agent/list
  emit('resync', { reason: 'overflow' })
  takeCall('agent/list').reject(new Error('network blip'))
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 2, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  takeCall('agent/messages').resolve({ boot_id: BOOT, sync_seq: 2, session_id: 'ses_A', items: [] })
  await flushMicrotasks()

  const scope = engine.listScopes.get(`${P}\0agy`)
  assert.equal(scope.state, 'unsynced', 'must mark unsynced, never stuck in syncing')
  assert.equal(timers.size, 1, 'must schedule backoff retry')
  // Last trusted tree stays intact while unsynced; incoming events buffer without mutating tree
  emit('agent.updated', agentSummary({ seq: 3, status: 'running' }))
  assert.equal(engine.state.tree.get(`${P}\0agy`).get(A).status, 'idle', 'must not mutate tree while unsynced')

  // Fire backoff retry -> succeeds
  await fireNextTimer()
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 3, agents: [agentSummary({ status: 'running' })] })
  await flushMicrotasks()
  assert.equal(scope.state, 'synced')
  assert.equal(engine.state.tree.get(`${P}\0agy`).get(A).status, 'running')

  // Subsequent real-time agent.updated applies normally
  emit('agent.updated', agentSummary({ seq: 4, status: 'idle' }))
  assert.equal(engine.state.tree.get(`${P}\0agy`).get(A).status, 'idle')
}

// ---- Test 3: R3-2 Counterexample B (agent/messages failure + tool buffered + turn.finished arrives) ----
async function test_r3_2b_messages_failure_never_corrupts_with_0_tools() {
  const { engine, timers, emit, takeCall, flushMicrotasks, fireNextTimer } = createMockEnv()
  engine.connectSSE(P, A, 'agy')
  emit('connected', { boot_id: BOOT, seq: 1 })

  // Trusted initial state: running turn t1 with 0 tools so far
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 1, agents: [agentSummary({ status: 'running', active_turn_id: 't1' })] })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 1, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  takeCall('agent/messages').resolve({
    boot_id: BOOT,
    sync_seq: 1,
    session_id: 'ses_A',
    items: [{ turn_id: 't1', status: 'running', answer: 'start', trace: [] }],
  })
  await flushMicrotasks()

  // Trigger resync; tool arrives during in-flight request; agent/messages FAILS
  emit('resync', { reason: 'overflow' })
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 2, agents: [agentSummary({ status: 'running', active_turn_id: 't1' })] })
  const sessReq = takeCall('session/list')
  const msgReq = takeCall('agent/messages')

  emit('turn.trace', {
    boot_id: BOOT,
    seq: 3,
    project_key: P,
    agent_id: A,
    session_id: 'ses_A',
    turn_id: 't1',
    index: 0,
    deleteCount: 0,
    entries: [{ id: 'tc1', tool: 'read', status: 'completed', at: 5 }],
  })
  sessReq.resolve({ boot_id: BOOT, sync_seq: 2, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  msgReq.reject(new Error('503 temporary'))
  await flushMicrotasks()

  assert.equal(engine.convScope.state, 'unsynced')
  assert.equal(timers.size, 1)

  // Now turn.finished arrives while still unsynced!
  emit('turn.finished', {
    boot_id: BOOT,
    seq: 4,
    project_key: P,
    agent_id: A,
    session_id: 'ses_A',
    turn_id: 't1',
    status: 'completed',
    answer: 'start+done',
    usage: null,
    error: null,
    workspace_changed: false,
    workspace_note: null,
    finished_at: '2026-12-13T00:01:00Z',
    last_finished_at: '2026-12-13T00:01:00Z',
  })

  // MUST preserve last trusted screen ('running'), NEVER show 'completed' with 0 tools!
  assert.equal(engine.state.turns[0].status, 'running')
  assert.equal(engine.state.turns[0].trace.length, 0)

  // Backoff retry succeeds -> authoritative snapshot brings completed turn WITH the tool!
  await fireNextTimer()
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 4, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  takeCall('agent/messages').resolve({
    boot_id: BOOT,
    sync_seq: 4,
    session_id: 'ses_A',
    items: [{ turn_id: 't1', status: 'completed', answer: 'start+done', trace: [{ id: 'tc1', tool: 'read', status: 'completed', at: 5 }] }],
  })
  await flushMicrotasks()

  assert.equal(engine.convScope.state, 'synced')
  assert.equal(engine.state.turns[0].status, 'completed')
  assert.equal(engine.state.turns[0].trace.length, 1)
  assert.equal(engine.state.turns[0].answer, 'start+done')
}

// ---- Test 4: R3-2 Buffer overflow while unsynced + generation invalidation on switch ----
async function test_r3_2c_buffer_overflow_and_gen_invalidation() {
  const { engine, timers, emit, takeCall, flushMicrotasks, fireNextTimer } = createMockEnv()
  engine.connectSSE(P, A, 'agy')
  emit('connected', { boot_id: BOOT, seq: 1 })
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 1, agents: [agentSummary()] })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 1, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  takeCall('agent/messages').reject(new Error('fail once'))
  await flushMicrotasks()

  assert.equal(engine.convScope.state, 'unsynced')
  // Flood 300 deltas (>256) while unsynced -> buffer must be dropped & bounded
  for (let i = 2; i <= 301; i++) {
    emit('turn.delta', { boot_id: BOOT, seq: i, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', delta: 'x' })
  }
  assert.equal(engine.convScope.overflowed, true)
  assert.equal(engine.convScope.buffer.length, 0, 'overflowed buffer must be discarded')

  // Retry fires, recovers cleanly from authoritative snapshot at seq=301
  await fireNextTimer()
  const retrySess = takeCall('session/list')
  const retryMsgs = takeCall('agent/messages')
  retrySess.resolve({ boot_id: BOOT, sync_seq: 301, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  retryMsgs.resolve({
    boot_id: BOOT,
    sync_seq: 301,
    session_id: 'ses_A',
    items: [{ turn_id: 't1', status: 'running', answer: 'x'.repeat(300), trace: [] }],
  })
  await flushMicrotasks()
  assert.equal(engine.convScope.state, 'synced')
  assert.equal(engine.convScope.overflowed, false)
  assert.equal(engine.state.turns[0].answer.length, 300)

  // Generation invalidation: start a resync that stays in flight, then supersede with newer resync;
  // stale HTTP response resolving later MUST be discarded.
  emit('resync', { reason: 'overflow' })
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 302, agents: [agentSummary()] })
  const staleSess = takeCall('session/list')
  const staleMsgs = takeCall('agent/messages')
  emit('resync', { reason: 'overflow' })
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 303, agents: [agentSummary()] })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 303, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'Fresh' }] })
  takeCall('agent/messages').resolve({ boot_id: BOOT, sync_seq: 303, session_id: 'ses_A', items: [{ turn_id: 't1', status: 'completed', answer: 'fresh', trace: [] }] })
  await flushMicrotasks()
  // Stale response resolves late -> MUST be discarded
  staleSess.resolve({ boot_id: BOOT, sync_seq: 302, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'Stale' }] })
  staleMsgs.resolve({ boot_id: BOOT, sync_seq: 302, session_id: 'ses_A', items: [{ turn_id: 't1', status: 'running', answer: 'stale', trace: [] }] })
  await flushMicrotasks()
  assert.equal(engine.state.turns[0].answer, 'fresh')

  // Generation invalidation on retry timer: start a resync that fails (scheduling retry), then switch to agt_2
  emit('resync', { reason: 'overflow' })
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 304, agents: [agentSummary()] })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 304, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'Fresh' }] })
  takeCall('agent/messages').reject(new Error('fail before switch'))
  await flushMicrotasks()
  assert.equal(timers.size, 1)

  // Switch agent -> old retry timer MUST be cancelled immediately
  engine.connectSSE(P, 'agt_2', 'codex')
  assert.equal(timers.size, 0, 'switching agent must cancel stale retry timers')
}

// ---- Test 5: AGY `at` code-point interleaving (with emoji surrogate pairs) & zero duplicate paint ----
async function test_agy_at_offset_codepoints_and_codex_non_at() {
  const { engine, emit, takeCall, flushMicrotasks } = createMockEnv()
  engine.connectSSE(P, A, 'agy')
  emit('connected', { boot_id: BOOT, seq: 1 })
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 1, agents: [agentSummary()] })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 1, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  takeCall('agent/messages').resolve({ boot_id: BOOT, sync_seq: 1, session_id: 'ses_A', items: [] })
  await flushMicrotasks()

  // Stream: "正文一🚀" (4 Unicode code points, 5 UTF-16 code units!) -> Tool A (at: 4) -> Update A -> "正文二🔥" (+4 code points -> 8) -> Tool B (at: 8) -> "正文三"
  emit('turn.started', { boot_id: BOOT, seq: 2, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', action: 'send', prompt: 'hi', source: 'console', status: 'running', inherited: false, rollbackable: false, created_at: '2026-12-13T00:00:00Z', active_started_at: '2026-12-13T00:00:00Z' })
  emit('turn.delta', { boot_id: BOOT, seq: 3, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', delta: '正文一🚀' })
  // Python len("正文一🚀") == 4; JS "正文一🚀".length == 5!
  emit('turn.trace', { boot_id: BOOT, seq: 4, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', index: 0, deleteCount: 0, entries: [{ id: 'tcA', tool: 'read', status: 'running', at: 4 }] })
  emit('turn.trace', { boot_id: BOOT, seq: 5, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', index: 0, deleteCount: 1, entries: [{ id: 'tcA', tool: 'read', status: 'completed', at: 4 }] })
  emit('turn.delta', { boot_id: BOOT, seq: 6, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', delta: '正文二🔥' })
  emit('turn.trace', { boot_id: BOOT, seq: 7, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', index: 1, deleteCount: 0, entries: [{ id: 'tcB', tool: 'edit', status: 'completed', at: 8 }] })
  emit('turn.delta', { boot_id: BOOT, seq: 8, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', delta: '正文三' })
  emit('turn.finished', { boot_id: BOOT, seq: 9, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', status: 'completed', answer: '正文一🚀正文二🔥正文三', usage: null, error: null, workspace_changed: false, workspace_note: null, inherited: false, rollbackable: false, finished_at: '2026-12-13T00:01:00Z', last_finished_at: '2026-12-13T00:01:00Z' })
  assert.equal(engine.state.turns[0].inherited, false)
  assert.equal(engine.state.turns[0].rollbackable, false)

  // Verify EVERY single paint frame has ZERO duplicated text and exact code-point order!
  for (const frame of engine.state.paintLog.filter((p) => p.blocks)) {
    const joined = frame.blocks.filter((b) => b.type === 'text').map((b) => b.text).join('')
    assert.equal(joined, frame.answer, 'every frame must render answer exactly once without duplication or surrogate split')
  }

  const finalBlocks = buildRenderBlocks(engine.state.turns[0])
  assert.deepEqual(
    finalBlocks.map((b) => (b.type === 'text' ? ['text', b.text] : ['tools', b.items.map((x) => x.id)])),
    [
      ['text', '正文一🚀'],
      ['tools', ['tcA']],
      ['text', '正文二🔥'],
      ['tools', ['tcB']],
      ['text', '正文三'],
    ],
  )
  // MCP answer is 100% preserved untouched
  assert.equal(engine.state.turns[0].answer, '正文一🚀正文二🔥正文三')

  // Edge case: AGY turn with text BEFORE last tool and NO trailing text (e.g., cancelled or tool-last)
  const noTail = buildRenderBlocks({
    answer: '结论🚀已写完',
    trace: [{ id: 'tcW', tool: 'write_file', status: 'completed', at: 6 }],
  })
  assert.deepEqual(
    noTail.map((b) => (b.type === 'text' ? ['text', b.text] : ['tools', b.items.map((x) => x.id)])),
    [
      ['text', '结论🚀已写完'],
      ['tools', ['tcW']],
    ],
  )

  // Explicit Codex rule (no `at` field): trace entries (including kind='message') render first, then answer
  const codexBlocks = buildRenderBlocks({
    answer: '最终答案',
    trace: [
      { id: 'm1', kind: 'message', output: '过程说明' },
      { id: 'c1', kind: 'commandExecution', tool: 'shell', status: 'completed' },
    ],
  })
  assert.deepEqual(
    codexBlocks.map((b) => (b.type === 'text' ? ['text', b.text] : ['tools', b.items.map((x) => x.id)])),
    [
      ['text', '过程说明'],
      ['tools', ['c1']],
      ['text', '最终答案'],
    ],
  )
}

// ---- Test 6: All R2-3 cross-seq scenarios remain 100% green ----
async function test_r2_3_cross_seq_scenarios() {
  // Scenario A: messages@10, tool@11, list@11 -> tool applied, not dropped
  {
    const { engine, emit, takeCall, flushMicrotasks } = createMockEnv()
    engine.connectSSE(P, A, 'agy')
    emit('connected', { boot_id: BOOT, seq: 10 })
    const listReq = takeCall('agent/list')
    const sessReq = takeCall('session/list')
    const msgReq = takeCall('agent/messages')
    emit('turn.trace', { boot_id: BOOT, seq: 11, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', index: 0, deleteCount: 0, entries: [{ id: 'tc1', tool: 'read', status: 'running', at: 0 }] })
    msgReq.resolve({ boot_id: BOOT, sync_seq: 10, session_id: 'ses_A', items: [{ turn_id: 't1', status: 'running', answer: '', trace: [] }] })
    sessReq.resolve({ boot_id: BOOT, sync_seq: 10, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
    listReq.resolve({ boot_id: BOOT, sync_seq: 11, agents: [agentSummary({ status: 'running', active_turn_id: 't1' })] })
    await flushMicrotasks()
    assert.equal(engine.state.turns[0].trace.length, 1)
  }

  // Scenario B: list@10, tool@11, messages@11 -> tool NOT duplicated
  {
    const { engine, emit, takeCall, flushMicrotasks } = createMockEnv()
    engine.connectSSE(P, A, 'agy')
    emit('connected', { boot_id: BOOT, seq: 10 })
    const listReq = takeCall('agent/list')
    const sessReq = takeCall('session/list')
    const msgReq = takeCall('agent/messages')
    emit('turn.trace', { boot_id: BOOT, seq: 11, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', index: 0, deleteCount: 0, entries: [{ id: 'tc1', tool: 'read', status: 'running', at: 0 }] })
    listReq.resolve({ boot_id: BOOT, sync_seq: 10, agents: [agentSummary({ status: 'running', active_turn_id: 't1' })] })
    sessReq.resolve({ boot_id: BOOT, sync_seq: 11, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
    msgReq.resolve({ boot_id: BOOT, sync_seq: 11, session_id: 'ses_A', items: [{ turn_id: 't1', status: 'running', answer: '', trace: [{ id: 'tc1', tool: 'read', status: 'running', at: 0 }] }] })
    await flushMicrotasks()
    assert.equal(engine.state.turns[0].trace.length, 1)
  }

  // Scenario C: list@10, agent.updated(running)@11, messages@12 -> sidebar updates to running
  {
    const { engine, emit, takeCall, flushMicrotasks } = createMockEnv()
    engine.connectSSE(P, A, 'agy')
    emit('connected', { boot_id: BOOT, seq: 10 })
    const listReq = takeCall('agent/list')
    const sessReq = takeCall('session/list')
    const msgReq = takeCall('agent/messages')
    emit('agent.updated', agentSummary({ seq: 11, status: 'running', active_turn_id: 't1' }))
    listReq.resolve({ boot_id: BOOT, sync_seq: 10, agents: [agentSummary({ status: 'idle' })] })
    sessReq.resolve({ boot_id: BOOT, sync_seq: 12, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
    msgReq.resolve({ boot_id: BOOT, sync_seq: 12, session_id: 'ses_A', items: [{ turn_id: 't1', status: 'running', answer: '', trace: [] }] })
    await flushMicrotasks()
    assert.equal(engine.state.tree.get(`${P}\0agy`).get(A).status, 'running')
    assert.equal(engine.state.current.status, 'running')
  }

  // Scenario D: messages@10, rollback@11, sessions@12 -> triggers resync via min(12, 10)
  {
    const { engine, emit, takeCall, flushMicrotasks } = createMockEnv()
    engine.connectSSE(P, A, 'agy')
    emit('connected', { boot_id: BOOT, seq: 10 })
    takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 10, agents: [agentSummary()] })
    const sessReq = takeCall('session/list')
    const msgReq = takeCall('agent/messages')
    emit('session.changed', { boot_id: BOOT, seq: 11, project_key: P, agent_id: A, active_session_id: 'ses_A', reason: 'rolled_back' })
    msgReq.resolve({ boot_id: BOOT, sync_seq: 10, session_id: 'ses_A', items: [{ turn_id: 't1', status: 'completed', answer: 'old', trace: [] }] })
    sessReq.resolve({ boot_id: BOOT, sync_seq: 12, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
    await flushMicrotasks()
    // Must have triggered a fresh resync!
    assert.equal(engine.convScope.state, 'syncing')
    takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 13, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'New session' }] })
    takeCall('agent/messages').resolve({ boot_id: BOOT, sync_seq: 13, session_id: 'ses_A', items: [] })
    await flushMicrotasks()
    assert.equal(engine.state.turns.length, 0)
  }
}

// ---- Test 7: R4-2 Codex candidate switch & commentary restore (甲 -> 乙 -> 乙 becomes commentary -> 甲 restored) ----
async function test_r4_2_codex_candidate_switch_single_paint_no_duplicate() {
  const { engine, emit, takeCall, flushMicrotasks } = createMockEnv()
  engine.connectSSE(P, A, 'codex')
  emit('connected', { boot_id: BOOT, seq: 1 })
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 1, agents: [agentSummary({ backend: 'codex' })] })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 1, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  takeCall('agent/messages').resolve({ boot_id: BOOT, sync_seq: 1, session_id: 'ses_A', items: [] })
  await flushMicrotasks()

  engine.state.paintLog.length = 0
  emit('turn.started', { boot_id: BOOT, seq: 2, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', action: 'send', prompt: 'hi', source: 'console', status: 'running', inherited: false, rollbackable: false, created_at: '2026-12-13T00:00:00Z', active_started_at: '2026-12-13T00:00:00Z' })
  assert.equal(engine.state.turns[0].inherited, false)
  assert.equal(engine.state.turns[0].rollbackable, false)
  // 1) 甲 streams as candidate
  emit('turn.delta', { boot_id: BOOT, seq: 3, project_key: P, agent_id: A, session_id: 'ses_A', turn_id: 't1', delta: '甲' })
  // 2) 乙 replaces 甲 -> single turn.trace with optional answer atomically inserts 甲 into trace and sets answer='乙'
  emit('turn.trace', {
    boot_id: BOOT,
    seq: 4,
    project_key: P,
    agent_id: A,
    session_id: 'ses_A',
    turn_id: 't1',
    index: 0,
    deleteCount: 0,
    entries: [{ id: 'm1', kind: 'message', tool: 'message', server: '', status: 'completed', arguments: '', output: '甲' }],
    answer: '乙',
  })
  // 3) 乙 completes as commentary -> 甲 restored as candidate, 乙 retained in trace (single atomic event!)
  emit('turn.trace', {
    boot_id: BOOT,
    seq: 5,
    project_key: P,
    agent_id: A,
    session_id: 'ses_A',
    turn_id: 't1',
    index: 0,
    deleteCount: 1,
    entries: [{ id: 'm2', kind: 'message', tool: 'message', server: '', status: 'completed', arguments: '', output: '乙' }],
    answer: '甲',
  })
  // 4) Final answer arrives -> 甲 returns to trace alongside 乙, answer='终'
  emit('turn.trace', {
    boot_id: BOOT,
    seq: 6,
    project_key: P,
    agent_id: A,
    session_id: 'ses_A',
    turn_id: 't1',
    index: 0,
    deleteCount: 0,
    entries: [{ id: 'm1', kind: 'message', tool: 'message', server: '', status: 'completed', arguments: '', output: '甲' }],
    answer: '终',
  })

  const paintedTexts = engine.state.paintLog
    .filter((p) => p.blocks)
    .map((p) => p.blocks.filter((b) => b.type === 'text').map((b) => b.text))

  assert.deepEqual(paintedTexts, [['甲'], ['甲', '乙'], ['乙', '甲'], ['甲', '乙', '终']])
  // Guarantee NO frame ever painted ['甲', '甲'] or ['乙', '乙']
  for (const frame of paintedTexts) {
    assert.equal(new Set(frame).size, frame.length, `duplicate text rendered in frame: ${JSON.stringify(frame)}`)
  }
  emit('turn.finished', {
    boot_id: BOOT,
    seq: 7,
    project_key: P,
    agent_id: A,
    session_id: 'ses_A',
    turn_id: 't1',
    status: 'completed',
    answer: '终',
    usage: null,
    error: null,
    workspace_changed: false,
    workspace_note: null,
    inherited: false,
    rollbackable: true,
    finished_at: '2026-12-13T00:01:00Z',
    last_finished_at: '2026-12-13T00:01:00Z',
  })
  assert.equal(engine.state.turns[0].inherited, false)
  assert.equal(engine.state.turns[0].rollbackable, true)
}

// ---- Test 8: R4-3 Switch Agent A -> B must NEVER carry Agent A's session_id or show A's history under B ----
async function test_r4_3_switch_agent_never_sends_old_session_id() {
  const { engine, timers, emit, takeCall, flushMicrotasks, fireNextTimer } = createMockEnv()
  const B = 'agt_2'

  // 1) Sync Agent A (ses_A)
  engine.connectSSE(P, A, 'agy')
  emit('connected', { boot_id: BOOT, seq: 1 })
  takeCall('agent/list').resolve({
    boot_id: BOOT,
    sync_seq: 1,
    agents: [
      agentSummary({ agent_id: A, active_session_id: 'ses_A' }),
      agentSummary({ agent_id: B, name: 'AGY-B', active_session_id: 'ses_B' }),
    ],
  })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 1, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'Sess A' }] })
  const firstMsgA = takeCall('agent/messages')
  assert.equal(firstMsgA.params.session_id, undefined, 'initial load for Agent A omits session_id')
  firstMsgA.resolve({ boot_id: BOOT, sync_seq: 1, session_id: 'ses_A', items: [{ turn_id: 'tA', status: 'completed', answer: 'history of A', trace: [] }] })
  await flushMicrotasks()
  assert.equal(engine.state.current.agent_id, A)
  assert.equal(engine.state.turns[0].answer, 'history of A')

  // 2) Switch to Agent B -> old conversation ownership MUST be cleared immediately
  engine.connectSSE(P, B, 'agy')
  assert.equal(engine.state.current, null)
  assert.equal(engine.state.turns.length, 0)
  emit('connected', { boot_id: BOOT, seq: 2 })

  const listB = takeCall('agent/list')
  const sessB = takeCall('session/list')
  const msgB = takeCall('agent/messages')
  // Critical R4-3 assertion: Agent B's first history request MUST NOT pass Agent A's ses_A!
  assert.equal(msgB.params.agent_id, B)
  assert.equal(msgB.params.session_id, undefined, 'Agent B first agent/messages must NOT carry Agent A session_id')

  // Even if Agent B's first messages request fails transiently after list resolves,
  // B's screen must NOT display A's old history!
  listB.resolve({
    boot_id: BOOT,
    sync_seq: 2,
    agents: [
      agentSummary({ agent_id: A, active_session_id: 'ses_A' }),
      agentSummary({ agent_id: B, name: 'AGY-B', active_session_id: 'ses_B' }),
    ],
  })
  sessB.resolve({ boot_id: BOOT, sync_seq: 2, active_session_id: 'ses_B', items: [{ session_id: 'ses_B', title: 'Sess B' }] })
  msgB.reject(new Error('transient 503'))
  await flushMicrotasks()
  assert.equal(engine.state.current.agent_id, B)
  assert.equal(engine.state.turns.length, 0, 'must never show Agent A history under Agent B header')
  assert.equal(engine.convScope.state, 'unsynced')
  assert.equal(timers.size, 1)

  // Retry succeeds -> loads Agent B's history cleanly
  await fireNextTimer()
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 3, active_session_id: 'ses_B', items: [{ session_id: 'ses_B', title: 'Sess B' }] })
  const retryMsgB = takeCall('agent/messages')
  assert.equal(retryMsgB.params.session_id, undefined, 'retry before B ever synced still omits session_id')
  retryMsgB.resolve({ boot_id: BOOT, sync_seq: 3, session_id: 'ses_B', items: [{ turn_id: 'tB', status: 'completed', answer: 'history of B', trace: [] }] })
  await flushMicrotasks()
  assert.equal(engine.convScope.state, 'synced')
  assert.equal(engine.convScope.sessionId, 'ses_B')
  assert.equal(engine.state.turns[0].answer, 'history of B')
}

// ---- Test 9: Suggestion — bounded retry on transient refreshSessionTitles failure ----
async function test_title_refresh_bounded_retry_recovers() {
  const { engine, timers, emit, takeCall, flushMicrotasks, fireNextTimer } = createMockEnv()
  engine.connectSSE(P, A, 'agy')
  emit('connected', { boot_id: BOOT, seq: 1 })
  takeCall('agent/list').resolve({ boot_id: BOOT, sync_seq: 1, agents: [agentSummary()] })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 1, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'New session' }] })
  takeCall('agent/messages').resolve({ boot_id: BOOT, sync_seq: 1, session_id: 'ses_A', items: [] })
  await flushMicrotasks()

  emit('session.changed', { boot_id: BOOT, seq: 2, project_key: P, agent_id: A, active_session_id: 'ses_A', reason: 'titled' })
  takeCall('session/list').reject(new Error('blip 1'))
  await flushMicrotasks()
  assert.equal(timers.size, 1, 'title refresh must schedule bounded retry')
  assert.equal(engine.state.sessions.items[0].title, 'New session')

  await fireNextTimer()
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 3, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'First prompt title' }] })
  await flushMicrotasks()
  assert.equal(engine.state.sessions.items[0].title, 'First prompt title')
  assert.equal(timers.size, 0)
}

// ---- Test 10: R5-2a Switch A -> B, B deleted before its first agent/list resolves ----
async function test_r5_2a_switch_to_deleted_agent_before_first_list() {
  const { engine, emit, takeCall, flushMicrotasks, activeUrl } = createMockEnv()
  const B = 'agt_2'

  // Sync Agent A with history, tree also knows Agent B
  engine.connectSSE(P, A, 'agy')
  emit('connected', { boot_id: BOOT, seq: 1 })
  takeCall('agent/list').resolve({
    boot_id: BOOT,
    sync_seq: 1,
    agents: [
      agentSummary({ agent_id: A, name: 'AGY-A', active_session_id: 'ses_A' }),
      agentSummary({ agent_id: B, name: 'AGY-B', active_session_id: 'ses_B' }),
    ],
  })
  takeCall('session/list').resolve({ boot_id: BOOT, sync_seq: 1, active_session_id: 'ses_A', items: [{ session_id: 'ses_A', title: 'A' }] })
  takeCall('agent/messages').resolve({ boot_id: BOOT, sync_seq: 1, session_id: 'ses_A', items: [{ turn_id: 'tA', status: 'completed', answer: 'secret A', trace: [] }] })
  await flushMicrotasks()

  // Switch from A to B; B is deleted before agent/list resolves!
  engine.connectSSE(P, B, 'agy')
  emit('connected', { boot_id: BOOT, seq: 2 })
  const listReq = takeCall('agent/list')
  takeCall('session/list')
  takeCall('agent/messages')

  // agent/list returns WITHOUT B
  listReq.resolve({
    boot_id: BOOT,
    sync_seq: 2,
    agents: [agentSummary({ agent_id: A, name: 'AGY-A', active_session_id: 'ses_A' })],
  })
  await flushMicrotasks()

  // Must NOT throw lose(null), must preserve B's name from targetMeta, turns must be [] (NOT A's history!),
  // and SSE must disconnect from B's detail stream back to summary-only /api/events.
  assert(engine.state.missing, 'must set state.missing')
  assert.equal(engine.state.missing.agent.agent_id, B)
  assert.equal(engine.state.missing.agent.name, 'AGY-B')
  assert.deepEqual(engine.state.missing.turns, [], 'must NOT borrow Agent A history')
  assert.equal(activeUrl(), '/api/events', 'must disconnect detail stream after agent lost')
}

// ---- Test 11: R5-2b First load where session/list rejects AGENT_NOT_FOUND before agent/list resolves ----
async function test_r5_2b_first_load_session_list_agent_not_found() {
  const { engine, emit, takeCall, flushMicrotasks, activeUrl } = createMockEnv()
  const B = 'agt_cold_deleted'

  // Cold initial navigation to B before tree has any summary for B
  engine.connectSSE(P, B, 'codex')
  emit('connected', { boot_id: BOOT, seq: 1 })
  takeCall('agent/list')
  const sessReq = takeCall('session/list')
  takeCall('agent/messages')

  // session/list fails with AGENT_NOT_FOUND first
  sessReq.reject(Object.assign(new Error('No such agent'), { code: 'AGENT_NOT_FOUND' }))
  await flushMicrotasks()

  assert(engine.state.missing, 'must set state.missing without throwing TypeError')
  assert.equal(engine.state.missing.agent.agent_id, B)
  assert.equal(engine.state.missing.agent.name, B)
  assert.equal(engine.state.missing.agent.backend, 'codex')
  assert.deepEqual(engine.state.missing.turns, [])
  assert.equal(activeUrl(), '/api/events', 'must disconnect detail stream on AGENT_NOT_FOUND')
}

const tests = [
  ['R3-1 title refresh does not swallow session switch', test_r3_1_title_refresh_does_not_swallow_switch],
  ['R3-2a agent/list failure marks unsynced and recovers via retry', test_r3_2a_agent_list_failure_recovers],
  ['R3-2b agent/messages failure never applies turn.finished on 0-tool view', test_r3_2b_messages_failure_never_corrupts_with_0_tools],
  ['R3-2c buffer overflow while unsynced & generation invalidation on switch', test_r3_2c_buffer_overflow_and_gen_invalidation],
  ['AGY at-offset code-point slicing (emoji) & Codex non-at rule', test_agy_at_offset_codepoints_and_codex_non_at],
  ['R2-3 all cross-seq scenarios', test_r2_3_cross_seq_scenarios],
  ['R4-2 Codex candidate switch & commentary restore single paint no duplicate', test_r4_2_codex_candidate_switch_single_paint_no_duplicate],
  ['R4-3 switch Agent A->B clears ownership and omits old session_id', test_r4_3_switch_agent_never_sends_old_session_id],
  ['Suggestion: title refresh bounded retry recovers after transient error', test_title_refresh_bounded_retry_recovers],
  ['R5-2a switch A->B where B is deleted before first agent/list resolves', test_r5_2a_switch_to_deleted_agent_before_first_list],
  ['R5-2b cold first load where session/list returns AGENT_NOT_FOUND first', test_r5_2b_first_load_session_list_agent_not_found],
]

for (const [name, fn] of tests) {
  await fn()
  console.log(`PASS: ${name}`)
}
console.log(`ALL ${tests.length} CONTRACT FOLD CHECKS PASSED`)
