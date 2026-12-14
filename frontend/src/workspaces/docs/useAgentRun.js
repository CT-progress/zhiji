/**
 * Agent run 的 SSE 消费与消息状态机（设计 §6 / §7.5）。
 *
 * 职责边界：
 * - **只管会话**：把 11 种 SSE 事件翻译成 `messages[]` 与几个状态位；
 * - **不管文档**：正文读写、撤销快照、选区重映射都由 `DocsWorkspace` 负责，
 *   这里只把 `diff_proposal` 原样存下来供宿主使用；
 * - **事件名只用常量**：全部走 `agentChips.js` 的 `EVENT`，禁止裸字符串。
 *
 * 三个容易踩的坑（都已在下面处理）：
 * 1. `streamSSE` 在 HTTP 非 2xx 时 **reject**（401/409/422 的 JSON 错误体），
 *    必须 try/catch 转成 `error` 状态，否则面板会一直卡在 loading；
 * 2. `AbortError` 不是错误，是用户点了「停止」，要转成「已停止」；
 * 3. `/decision` 的首帧同样是 `run_start`，**不能**据此清空消息列表，
 *    否则用户点确认后整段对话会消失。
 *
 * 关于「打字机」：后端 `step` 事件是整段下发（`delta` 帧在批次 3 的实现里没有
 * 产生点），所以这里做**客户端逐字揭示**，保证 T14 要求的流式观感；
 * `final` / `done` / `stop` 都会立即冲刷队列，不会让用户等动画。
 */

import { onBeforeUnmount, ref } from 'vue'
import { streamSSE } from '../../lib/api.js'
import { EVENT } from './agentChips.js'

/** run 端点前缀 */
const RUNS_PATH = '/api/agent/runs'
/** 打字机每帧间隔（毫秒） */
const TYPE_INTERVAL_MS = 16
/** 打字机把一个 `step` 分多少帧揭示完（越大越慢） */
const TYPE_TICKS = 24
/** diff 卡的状态机取值（与 DiffCard 的 `state` prop 一一对应） */
export const DIFF_STATE = Object.freeze({
  PENDING: 'pending',
  APPLIED: 'applied',
  REJECTED: 'rejected',
  STALE: 'stale',
  SUPERSEDED: 'superseded',
})

let idSeed = 0

/**
 * 生成本地唯一 id（消息 / 卡片用，不进后端）。
 *
 * @param {string} prefix 前缀
 * @returns {string} 形如 `agent-3`
 */
function createId(prefix) {
  idSeed += 1
  return `${prefix}-${idSeed}`
}

/**
 * 生成 panel 级会话 id（设计 §13-7：M1 由前端生成，M2 换成真实会话 id）。
 *
 * @returns {string} uuid 或降级的时间戳串
 */
function newConversationId() {
  const cryptoApi = typeof globalThis !== 'undefined' ? globalThis.crypto : null
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') return cryptoApi.randomUUID()
  return `conv-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

/**
 * 把钉住的选区转成后端 `SelectionSnapshot`（字段名逐字对齐 `state.py`）。
 *
 * @param {object|null} selection 钉住的选区
 * @returns {object|null} 请求体里的 `selection`；无有效选区时为 null
 */
function normalizeSelection(selection) {
  if (!selection) return null
  const text = typeof selection.text === 'string' ? selection.text : ''
  if (!text.trim()) return null
  return {
    start: Math.max(0, Math.trunc(Number(selection.start) || 0)),
    end: Math.max(0, Math.trunc(Number(selection.end) || 0)),
    text,
    block_index: Math.max(0, Math.trunc(Number(selection.blockIndex) || 0)),
    block_count: Math.max(0, Math.trunc(Number(selection.blockCount) || 0)),
  }
}

/**
 * 创建一次会话的状态机。
 *
 * @param {{conversationId?: string}} [options] 可注入会话 id（测试 / 续接用）
 * @returns {object} 状态与操作函数
 */
export function useAgentRun(options = {}) {
  /** 会话流：`{ id, role, text, cards[], expanded }` */
  const messages = ref([])
  /** `idle` / `thinking` / `streaming` / `waiting` / `done` / `error` */
  const status = ref('idle')
  /** 是否有一个请求正在跑（含 decision 续跑） */
  const running = ref(false)
  /** 最近一次错误 `{ code, message, retryable }` */
  const error = ref(null)
  /** 等待确认的挂起操作 `{ run_id, tool_name, summary, base_draft_version }` */
  const pending = ref(null)
  /** 最近一次 `diff_proposal` 载荷（原样，供 DiffOverlay 使用） */
  const proposal = ref(null)
  /** 当前 run id（`/decision` 要用） */
  const runId = ref(null)
  /** `run_start` 带来的 base draft 版本（与当前版本比对判断提案过期） */
  const baseDraftVersion = ref(0)
  /** 后端实际使用的模型名 */
  const modelName = ref('')
  /** 是否是用户主动停止（UI 显示「已停止」而不是「失败」） */
  const stopped = ref(false)
  /** panel 级会话 id */
  const conversationId = ref(options.conversationId || newConversationId())

  let activeController = null
  /** 打字机队列 `[{ message, rest }]` */
  let typeJobs = []
  let typeTimer = null

  // ---- 打字机 ----------------------------------------------------------

  /**
   * 冲刷一帧打字机（每帧按剩余长度均分，长文也不会慢到不可用）。
   *
   * @returns {void}
   */
  function flushTypewriter() {
    for (const job of typeJobs) {
      if (!job.rest) continue
      const size = Math.max(1, Math.ceil(job.rest.length / TYPE_TICKS))
      job.message.text += job.rest.slice(0, size)
      job.rest = job.rest.slice(size)
    }
    typeJobs = typeJobs.filter((job) => Boolean(job.rest))
    if (!typeJobs.length) {
      if (typeTimer) {
        clearInterval(typeTimer)
        typeTimer = null
      }
      if (status.value === 'streaming') status.value = 'thinking'
    }
  }

  /**
   * 把一段文本排队逐字揭示。
   *
   * @param {object} message 目标消息（**必须是响应式代理**，否则改了不刷新）
   * @param {string} text 待揭示文本
   * @returns {void}
   */
  function enqueueTypewriter(message, text) {
    if (!text) return
    typeJobs.push({ message, rest: text })
    if (!typeTimer) typeTimer = setInterval(flushTypewriter, TYPE_INTERVAL_MS)
  }

  /**
   * 立即冲刷全部待揭示文本（`final` / `done` / 停止时调用）。
   *
   * @returns {void}
   */
  function flushTypewriterNow() {
    for (const job of typeJobs) job.message.text += job.rest
    typeJobs = []
    if (typeTimer) {
      clearInterval(typeTimer)
      typeTimer = null
    }
  }

  // ---- 消息工具 --------------------------------------------------------

  /**
   * 追加一条消息并返回它的**响应式代理**。
   *
   * 注意：`messages.value.push(obj)` 之后必须从数组里读回来才是代理，
   * 直接改 `obj.text` 不会触发视图更新。
   *
   * @param {'user'|'agent'} role 角色
   * @param {string} [text=''] 初始文本
   * @returns {object} 消息代理
   */
  function pushMessage(role, text = '') {
    messages.value.push({
      id: createId(role),
      role,
      text,
      cards: [],
      expanded: false,
      //: 本条气泡的文字是否来自 delta 流式增量（用于和随后的 step 去重）
      streamed: false,
    })
    return messages.value[messages.value.length - 1]
  }

  /**
   * 最后一条消息。
   *
   * @returns {object|null} 消息代理
   */
  function lastMessage() {
    return messages.value.length ? messages.value[messages.value.length - 1] : null
  }

  /**
   * 最后一条指定角色的消息。
   *
   * @param {'user'|'agent'} role 角色
   * @returns {object|null} 消息代理
   */
  function lastMessageOf(role) {
    for (let index = messages.value.length - 1; index >= 0; index -= 1) {
      const item = messages.value[index]
      if (item.role === role) return item
    }
    return null
  }

  /**
   * 保证有一条 agent 气泡可挂卡片（没有就新建）。
   *
   * @returns {object} 消息代理
   */
  function ensureAgentMessage() {
    const last = lastMessage()
    if (last && last.role === 'agent') return last
    return pushMessage('agent')
  }

  /**
   * 追加一张卡片并返回它的代理。
   *
   * @param {object} message 消息代理
   * @param {object} card 卡片数据
   * @returns {object} 卡片代理
   */
  function pushCard(message, card) {
    message.cards.push(card)
    return message.cards[message.cards.length - 1]
  }

  /**
   * 按 `call_id` 找轨迹行（跨全部消息与轨迹卡）。
   *
   * @param {string} callId 工具调用 id
   * @returns {object|null} 步骤代理
   */
  function findStep(callId) {
    for (const message of messages.value) {
      for (const card of message.cards) {
        if (card.type !== 'trace') continue
        for (const step of card.steps) {
          if (step.call_id === callId) return step
        }
      }
    }
    return null
  }

  /**
   * 最后一张 diff 卡。
   *
   * @returns {object|null} 卡片代理
   */
  function latestDiffCard() {
    let found = null
    for (const message of messages.value) {
      for (const card of message.cards) {
        if (card.type === 'diff') found = card
      }
    }
    return found
  }

  // ---- 事件处理 --------------------------------------------------------

  /**
   * `run_start`：记 run id / 模型 / base 版本，状态点转「思考中」。
   *
   * `/decision` 的首帧也是 `run_start`，这里**不清空任何已有消息**。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onRunStart(event) {
    runId.value = event.run_id ? String(event.run_id) : runId.value
    modelName.value = event.model ? String(event.model) : modelName.value
    const version = Math.trunc(Number(event.draft_version))
    if (Number.isFinite(version)) baseDraftVersion.value = version
    if (!stopped.value) status.value = 'thinking'
  }

  /**
   * `step`：追加 agent 气泡；上一条 agent 气泡还是空的就复用它（避免碎片气泡）。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onStep(event) {
    const content = typeof event.content === 'string' ? event.content : ''
    if (!content) return
    const last = lastMessage()
    // 流式模式下后端先推 delta 再推同内容的 step。delta 已经把这段文字显示出来了，
    // 这里再打一遍就是重复；消费掉标记后直接返回。
    if (last && last.role === 'agent' && last.streamed) {
      last.streamed = false
      status.value = 'streaming'
      return
    }
    const target = last && last.role === 'agent' && !last.text ? last : pushMessage('agent')
    status.value = 'streaming'
    enqueueTypewriter(target, content)
  }

  /**
   * `delta`：文本增量，直接追加（真流式，不再走客户端逐字揭示）。
   *
   * 后端走 `stream_with_tools` 时每个 chunk 推一帧，首字延迟从「整段生成时间」
   * 降到「首个 chunk 往返」。降级模式不发 delta，仍然由 `step` 走打字机。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onDelta(event) {
    const text = typeof event.text === 'string' ? event.text : ''
    if (!text) return
    flushTypewriterNow()
    let last = lastMessageOf('agent')
    // 上一条 agent 气泡已经挂过工具轨迹，说明模型进入了下一轮，另起一条
    const hasTrace = Boolean(last && last.cards.some((card) => card.type === 'trace'))
    if (!last || hasTrace) last = pushMessage('agent')
    last.text += text
    last.streamed = true
    status.value = 'streaming'
  }

  /**
   * `tool_call`：**立刻**出行，不等 `tool_result`（T14 要求 1 秒内可见）。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onToolCall(event) {
    const message = ensureAgentMessage()
    let card = null
    for (const item of message.cards) {
      if (item.type === 'trace') card = item
    }
    if (!card) card = pushCard(message, { type: 'trace', id: createId('trace'), steps: [] })
    card.steps.push({
      call_id: String(event.call_id || ''),
      name: String(event.name || ''),
      args_preview: String(event.args_preview || ''),
      status: 'running',
    })
    if (status.value !== 'waiting') status.value = 'thinking'
  }

  /**
   * `tool_result`：按 `call_id` 回填状态 / 摘要 / 耗时 / 错误。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onToolResult(event) {
    const callId = String(event.call_id || '')
    const payload = {
      ok: Boolean(event.ok),
      status: event.ok ? 'ok' : 'failed',
      summary: typeof event.summary === 'string' ? event.summary : '',
      data: event.data && typeof event.data === 'object' ? event.data : {},
      latency_ms: Math.max(0, Math.trunc(Number(event.latency_ms) || 0)),
      error: event.error ? String(event.error) : '',
    }
    const step = findStep(callId)
    if (step) {
      Object.assign(step, payload)
      return
    }
    // 缺 tool_call 帧（例如断流后重放）时补一行，别把结果丢了
    const message = ensureAgentMessage()
    const card = pushCard(message, { type: 'trace', id: createId('trace'), steps: [] })
    card.steps.push({
      call_id: callId,
      name: String(event.name || ''),
      args_preview: '',
      ...payload,
    })
  }

  /**
   * `diff_proposal`：存载荷 + 在当前气泡挂一张 diff 卡（状态 `pending`）。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onDiffProposal(event) {
    const payload = {
      call_id: String(event.call_id || ''),
      doc_id: event.doc_id ?? null,
      base_draft_version: Math.max(0, Math.trunc(Number(event.base_draft_version) || 0)),
      mode: event.mode === 'full' ? 'full' : 'blocks',
      blocks: Array.isArray(event.blocks) ? event.blocks : [],
      stats: event.stats && typeof event.stats === 'object' ? event.stats : {},
    }
    proposal.value = payload
    const message = ensureAgentMessage()
    pushCard(message, { type: 'diff', id: createId('diff'), proposal: payload, state: 'pending' })
  }

  /**
   * `approval_required`：状态点转「等待确认」，记下 pending。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onApprovalRequired(event) {
    const raw = event.pending && typeof event.pending === 'object' ? event.pending : {}
    pending.value = {
      run_id: String(event.run_id || runId.value || ''),
      tool_name: String(raw.tool_name || ''),
      summary: String(raw.summary || ''),
      base_draft_version: Math.max(0, Math.trunc(Number(raw.base_draft_version) || 0)),
    }
    status.value = 'waiting'
  }

  /**
   * `artifact`：产物卡（笔记 / 待办 / 资料）。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onArtifact(event) {
    const message = ensureAgentMessage()
    pushCard(message, {
      type: 'artifact',
      id: createId('artifact'),
      kind: String(event.kind || 'note'),
      items: Array.isArray(event.items) ? event.items : [],
    })
  }

  /**
   * `final`：收尾（`truncated` 追加一句说明，`cancelled` 标「已停止」）。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onFinal(event) {
    flushTypewriterNow()
    const finalText = typeof event.text === 'string' ? event.text : ''
    if (finalText) {
      const last = lastMessageOf('agent')
      if (!last) pushMessage('agent', finalText)
      else if (!last.text) last.text = finalText
    }
    if (event.status === 'cancelled') stopped.value = true
    if (event.status === 'truncated') {
      const target = lastMessageOf('agent') || pushMessage('agent')
      const note = '（本次回答触发了步数或长度上限，已截断。可以让我接着写。）'
      target.text = target.text ? `${target.text}\n\n${note}` : note
    }
    status.value = 'done'
  }

  /**
   * `error`：记错误，状态点转「失败」。
   *
   * @param {object} event 事件帧
   * @returns {void}
   */
  function onError(event) {
    flushTypewriterNow()
    error.value = {
      code: String(event.code || 'AGENT_FAILED'),
      message: String(event.message || '运行失败'),
      retryable: Boolean(event.retryable),
    }
    status.value = 'error'
  }

  /**
   * `done`：兜底收流，清 `running`。
   *
   * @returns {void}
   */
  function onDone() {
    flushTypewriterNow()
    running.value = false
    if (status.value === 'thinking' || status.value === 'streaming') status.value = 'done'
  }

  /**
   * 事件总入口：只按 `EVENT` 常量分派。
   *
   * @param {object} event SSE 帧
   * @returns {void}
   */
  function handleEvent(event) {
    const type = event && event.type
    if (!type) return
    if (type === EVENT.RUN_START) onRunStart(event)
    else if (type === EVENT.STEP) onStep(event)
    else if (type === EVENT.DELTA) onDelta(event)
    else if (type === EVENT.TOOL_CALL) onToolCall(event)
    else if (type === EVENT.TOOL_RESULT) onToolResult(event)
    else if (type === EVENT.DIFF_PROPOSAL) onDiffProposal(event)
    else if (type === EVENT.APPROVAL_REQUIRED) onApprovalRequired(event)
    else if (type === EVENT.ARTIFACT) onArtifact(event)
    else if (type === EVENT.FINAL) onFinal(event)
    else if (type === EVENT.ERROR) onError(event)
    else if (type === EVENT.DONE) onDone()
  }

  // ---- 请求 ------------------------------------------------------------

  /**
   * 跑一次 SSE 请求（`/runs` 与 `/decision` 共用）。
   *
   * @param {string} path 端点
   * @param {object} body 请求体
   * @returns {Promise<boolean>} 是否正常收流
   */
  async function runStream(path, body) {
    const controller = new AbortController()
    activeController = controller
    try {
      await streamSSE(path, body, handleEvent, { signal: controller.signal })
      return true
    } catch (err) {
      if (err && (err.name === 'AbortError' || controller.signal.aborted)) {
        // 用户主动停止不是错误
        stopped.value = true
        flushTypewriterNow()
        status.value = 'done'
        return false
      }
      flushTypewriterNow()
      status.value = 'error'
      error.value = {
        code: 'REQUEST_FAILED',
        message: (err && err.message) || '请求失败，请稍后重试',
        retryable: true,
      }
      return false
    } finally {
      if (activeController === controller) activeController = null
      running.value = false
    }
  }

  /**
   * 发起一次新的 run。
   *
   * @param {{goal: string, docId?: string|null, docTitle?: string, draftVersion?: number,
   *   selection?: object|null, model?: string|null}} input 输入
   * @returns {Promise<boolean>} 是否正常收流
   */
  async function send(input = {}) {
    if (running.value) return false
    const goal = String(input.goal ?? '').trim()
    if (!goal) return false

    pushMessage('user', goal)
    error.value = null
    pending.value = null
    proposal.value = null
    runId.value = null
    stopped.value = false
    baseDraftVersion.value = Math.max(0, Math.trunc(Number(input.draftVersion) || 0))
    status.value = 'thinking'
    running.value = true

    const body = {
      goal,
      doc_id: input.docId ? String(input.docId) : null,
      doc_title: String(input.docTitle ?? ''),
      draft_version: baseDraftVersion.value,
      selection: normalizeSelection(input.selection),
      conversation_id: conversationId.value,
      model_name: input.model ? String(input.model) : null,
      allow_write: true,
      source: 'docs',
    }
    return runStream(RUNS_PATH, body)
  }

  /**
   * 对挂起的写操作表态并续跑（`/decision`）。
   *
   * @param {boolean} approved 是否确认
   * @returns {Promise<boolean>} 是否正常收流
   */
  async function decide(approved) {
    if (!runId.value || running.value) return false
    error.value = null
    stopped.value = false
    status.value = 'thinking'
    running.value = true
    const path = `${RUNS_PATH}/${encodeURIComponent(runId.value)}/decision`
    return runStream(path, { approved: Boolean(approved) })
  }

  /**
   * 用户点「停止」：中断请求（不算错误）。
   *
   * @returns {void}
   */
  function stop() {
    if (!running.value) return
    stopped.value = true
    if (activeController) activeController.abort()
  }

  /**
   * 把最新 diff 卡标成「已应用」（只动卡片状态）。
   *
   * @returns {object|null} 卡片代理
   */
  function markApplied() {
    const card = latestDiffCard()
    if (card && (card.state === DIFF_STATE.PENDING || card.state === DIFF_STATE.STALE)) {
      card.state = DIFF_STATE.APPLIED
    }
    return card
  }

  /**
   * 用户确认应用：标「已应用」+ 清 pending（乐观更新，写入结果由宿主拉正文确认）。
   *
   * @returns {object|null} 被应用的 proposal
   */
  function applyProposal() {
    const card = markApplied()
    pending.value = null
    return card ? card.proposal : proposal.value
  }

  /**
   * 把最新 diff 卡标成「已拒绝」。
   *
   * @returns {object|null} 被拒绝的 proposal
   */
  function rejectProposal() {
    const card = latestDiffCard()
    if (card && (card.state === DIFF_STATE.PENDING || card.state === DIFF_STATE.STALE)) {
      card.state = DIFF_STATE.REJECTED
    }
    pending.value = null
    return card ? card.proposal : null
  }

  /**
   * 正文版本变了 → 所有还挂着的提案标「已过期」（设计 §7.5）。
   *
   * @returns {boolean} 是否有卡片被改
   */
  function markStale() {
    let changed = false
    for (const message of messages.value) {
      for (const card of message.cards) {
        if (card.type === 'diff' && card.state === DIFF_STATE.PENDING) {
          card.state = DIFF_STATE.STALE
          changed = true
        }
      }
    }
    return changed
  }

  /**
   * 把最新 diff 卡标成「已被替换」（用户点了重新生成）。
   *
   * @returns {object|null} 卡片代理
   */
  function markSuperseded() {
    const card = latestDiffCard()
    if (card && (card.state === DIFF_STATE.PENDING || card.state === DIFF_STATE.STALE)) {
      card.state = DIFF_STATE.SUPERSEDED
    }
    return card
  }

  /**
   * 清空会话（保留同一个 `conversation_id`，便于后端按会话归档）。
   *
   * @returns {void}
   */
  function reset() {
    stop()
    flushTypewriterNow()
    messages.value = []
    status.value = 'idle'
    error.value = null
    pending.value = null
    proposal.value = null
    runId.value = null
    baseDraftVersion.value = 0
    stopped.value = false
  }

  onBeforeUnmount(() => {
    if (activeController) activeController.abort()
    if (typeTimer) {
      clearInterval(typeTimer)
      typeTimer = null
    }
    typeJobs = []
  })

  return {
    messages,
    status,
    running,
    error,
    pending,
    proposal,
    runId,
    baseDraftVersion,
    modelName,
    stopped,
    conversationId,
    send,
    decide,
    stop,
    applyProposal,
    rejectProposal,
    markStale,
    markApplied,
    markSuperseded,
    reset,
  }
}
