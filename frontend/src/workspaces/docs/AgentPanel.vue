<script setup>
/**
 * AgentPanel —— 文档工作区右栏的 Agent 面板宿主（设计 §7.2 / §7.6）。
 *
 * 四段布局：头部状态条 → 会话流 → 输入区 → 底部（提示 + 撤销条）。
 *
 * 契约：
 *   props : `docId` / `docTitle` / `content` / `draftVersion` /
 *           `selection`（**钉住的选区**，可为 null）/ `model` / `undoState`
 *   emits : `apply-diff(proposal)` / `reject-diff(runId)` / `regenerate(runId)` /
 *           `open-artifact({kind,id})` / `undo()`
 *
 * 两处**必要的增量 emit**（设计文档的 emit 列表里没有，但少了就做不出对应交互）：
 * - `open-diff(proposal)`：对比层按 §7.1 挂在编辑区容器上，由 `DocsWorkspace`
 *   渲染，所以面板必须能把「要打开哪份提案」告诉宿主；
 * - `clear-selection()`：输入区选区条上的 × 要清掉**宿主**持有的钉住选区。
 *   语义是「用户主动放弃这个选区」：宿主清掉之后，即使编辑器里的文字仍是选中
 *   状态，也不能让选区条重新冒出来（`useDocSelection` 的 `dismissed` 负责）。
 *
 * 三个交互纪律：
 * 1. chips 的 `pick` **只填输入框、不发送**（T12 验收）；
 * 2. `Ctrl+Enter` 发送由本组件自己处理，`DocsWorkspace` 不再监听；
 * 3. 对比层的确认 / 拒绝 / 重新生成由宿主转发到本组件暴露的
 *    `confirmApply()` / `rejectApply()` / `regenerate()`（见 `defineExpose`）。
 */
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { Eraser, Send, Settings, Sparkles, Square, TriangleAlert, X } from 'lucide-vue-next'
import { api } from '../../lib/api.js'
import { useUiStore } from '../../stores/ui.js'
import { visibleChips } from './agentChips.js'
import { DIFF_STATE, useAgentRun } from './useAgentRun.js'
import AgentMessage from './AgentMessage.vue'
import ArtifactCard from './ArtifactCard.vue'
import DiffCard from './DiffCard.vue'
import PromptChips from './PromptChips.vue'
import ToolTrace from './ToolTrace.vue'

const props = defineProps({
  /** 当前文档 id（无文档时面板仍渲染，只是不能发送） */
  docId: { type: String, default: null },
  /** 当前文档标题 */
  docTitle: { type: String, default: '' },
  /** 当前正文（只用于「文档还是空的」判断与字数提示，不参与写入） */
  content: { type: String, default: '' },
  /** 当前正文版本（`diff_proposal.base_draft_version` 与之比对判过期） */
  draftVersion: { type: Number, default: 0 },
  /** 钉住的选区；`null` 表示没有选区 */
  selection: { type: Object, default: null },
  /** 宿主指定的模型名（为空则用 `/api/agent/config` 的默认模型） */
  model: { type: String, default: null },
  /** 撤销条状态 `{ canUndo, remainingMs }`，由宿主从 `useAgentUndo` 传入 */
  undoState: { type: Object, default: null },
})

const emit = defineEmits([
  'apply-diff',
  'reject-diff',
  'regenerate',
  'open-artifact',
  'undo',
  'open-diff',
  'clear-selection',
])

const ui = useUiStore()

const {
  messages,
  status,
  running,
  error: runError,
  proposal,
  runId,
  modelName,
  stopped,
  send,
  decide,
  stop,
  applyProposal,
  rejectProposal,
  markStale,
  markSuperseded,
  reset,
} = useAgentRun()

/** `/api/agent/config` 的降级形态：`todoChip` 为 null 表示没拿到 */
const config = ref({ todoChip: null, maxSteps: 0, model: null })
/** 配置文件是否已尝试加载（失败也算尝试过，面板不阻塞） */
const configReady = ref(false)
/** 输入框内容 */
const draftGoal = ref('')
/** 会话流容器（自动滚到底部） */
const streamEl = ref(null)
/** 输入框（chip 填词后聚焦） */
const inputEl = ref(null)

/** 模型：宿主指定优先，其次后端默认 */
const activeModel = computed(() => props.model || config.value.model || '')
const hasModel = computed(() => Boolean(activeModel.value))
const modelLabel = computed(() => (modelName.value || activeModel.value || '').trim())

/** chips：受「转待办」双开关控制（后端 config 优先，拿不到就用本地常量） */
const chips = computed(() => {
  const todoChip = config.value.todoChip
  return visibleChips(todoChip === null ? {} : { todoChip })
})

const STATUS_TEXT = {
  idle: '就绪',
  thinking: '思考中',
  streaming: '输出中',
  waiting: '等待确认',
  done: '已完成',
  error: '出错了',
}
const STATUS_TONE = {
  idle: 'ready',
  thinking: 'busy',
  streaming: 'busy',
  waiting: 'waiting',
  done: 'ready',
  error: 'error',
}

const statusLabel = computed(() => {
  if (stopped.value && status.value === 'done') return '已停止'
  return STATUS_TEXT[status.value] || '就绪'
})
const statusTone = computed(() => STATUS_TONE[status.value] || 'ready')

const canSend = computed(
  () => Boolean(draftGoal.value.trim()) && hasModel.value && !running.value && Boolean(props.docId),
)

const placeholder = computed(() => {
  if (!hasModel.value) return '先在设置里加一个模型，再回来让它动手'
  if (props.selection) return `针对选中的第 ${props.selection.blockIndex + 1} 段说点什么…`
  return '让它总结、改写、查资料，或者直接问文档里的问题…'
})

/** 最后一条用户输入（重试按钮要用） */
const lastGoalText = computed(() => {
  for (let index = messages.value.length - 1; index >= 0; index -= 1) {
    const item = messages.value[index]
    if (item.role === 'user' && item.text) return item.text
  }
  return ''
})

const undoVisible = computed(() => Boolean(props.undoState && props.undoState.canUndo))
const undoSeconds = computed(() => {
  const left = props.undoState ? Number(props.undoState.remainingMs) || 0 : 0
  return Math.max(1, Math.ceil(left / 1000))
})

onMounted(async () => {
  try {
    const data = await api('/api/agent/config')
    config.value = {
      todoChip: data && data.todo_chip !== undefined ? Boolean(data.todo_chip) : null,
      maxSteps: Math.max(0, Math.trunc(Number(data && data.max_steps) || 0)),
      model: data && data.model ? String(data.model) : null,
    }
  } catch {
    // 降级：面板照常可用，只是没有 chips 开关与默认模型信息
    config.value = { todoChip: null, maxSteps: 0, model: null }
  } finally {
    configReady.value = true
  }
})

/**
 * 滚到会话流底部。
 *
 * @returns {void}
 */
function scrollToEnd() {
  nextTick(() => {
    const element = streamEl.value
    if (element) element.scrollTop = element.scrollHeight
  })
}

watch(messages, scrollToEnd, { deep: true })
watch(() => props.docId, scrollToEnd)

// 新的提案 → 请宿主打开对比层（覆盖编辑区）
watch(proposal, (value) => {
  if (value) emit('open-diff', value)
})

// 正文版本变了 → 还挂着的提案标「已过期」（设计 §7.5）
watch(
  () => props.draftVersion,
  () => {
    const outdated = messages.value.some((message) =>
      message.cards.some(
        (card) =>
          card.type === 'diff' &&
          card.state === DIFF_STATE.PENDING &&
          (Number(card.proposal.base_draft_version) || 0) !== props.draftVersion,
      ),
    )
    if (outdated) markStale()
  },
)

/**
 * 卡片状态：`pending` 但 base 版本已落后 → 直接按 `stale` 渲染（兜底）。
 *
 * @param {object} card diff 卡
 * @returns {string} 5 态之一
 */
function cardState(card) {
  const base = Number(card.proposal && card.proposal.base_draft_version) || 0
  if (card.state === DIFF_STATE.PENDING && base !== props.draftVersion) return DIFF_STATE.STALE
  return card.state
}

/**
 * chip 点击：只把模板文本填进输入框，**不发送**。
 *
 * @param {string} text 模板文本
 * @returns {void}
 */
function onPickChip(text) {
  draftGoal.value = text
  nextTick(() => {
    const element = inputEl.value
    if (element && typeof element.focus === 'function') element.focus()
  })
}

/**
 * 展开 / 收起长气泡。
 *
 * @param {object} message 消息
 * @returns {void}
 */
function onToggle(message) {
  if (message) message.expanded = !message.expanded
}

/**
 * 产物卡点击 → 交给宿主跳对应工作区。
 *
 * @param {object} card 产物卡
 * @param {object} item 条目
 * @returns {void}
 */
function onArtifactOpen(card, item) {
  const id = item && item.id !== undefined && item.id !== null ? String(item.id) : ''
  emit('open-artifact', { kind: String(card.kind || 'note'), id })
}

/**
 * 通用卡点击（插槽未覆盖时的兜底路由）。
 *
 * @param {object} card 卡片
 * @returns {void}
 */
function onOpenCard(card) {
  if (!card) return
  if (card.type === 'artifact') onArtifactOpen(card, card.items && card.items[0])
  else if (card.type === 'diff') emit('open-diff', card.proposal)
}

/**
 * 打开设置里的模型页（无模型引导态）。
 *
 * @returns {void}
 */
function openSettings() {
  ui.openSettings('models')
}

/**
 * 发送一条消息（也可传入文本，供 chip 之外的「重试」使用）。
 *
 * @param {string} [text] 指定文本；省略则取输入框
 * @returns {Promise<void>}
 */
async function submit(text) {
  if (running.value) return
  const goal = String(typeof text === 'string' ? text : draftGoal.value).trim()
  if (!goal) return
  if (!props.docId) {
    ui.showToast('请先打开一篇文档')
    return
  }
  if (!String(props.content || '').trim()) {
    ui.showToast('文档还是空的，先写一点内容')
    return
  }
  if (!hasModel.value) {
    ui.showToast('还没有可用模型，先去设置里加一个')
    return
  }
  if (typeof text !== 'string') draftGoal.value = ''
  await send({
    goal,
    docId: props.docId,
    docTitle: props.docTitle,
    draftVersion: props.draftVersion,
    selection: props.selection,
    model: activeModel.value,
  })
}

/**
 * 确认应用（由宿主在对比层点「确认应用」后转发进来）。
 *
 * 顺序很重要：先乐观标卡 → 等 `/decision` 续跑结束 → 再通知宿主拉权威正文。
 * 反过来的话宿主会在写库完成前读到旧正文。
 *
 * @returns {Promise<void>}
 */
async function confirmApply() {
  const current = proposal.value
  if (running.value) {
    // 提案帧和 approval_required 帧几乎同时到，但流还没收完时打 /decision 会 409
    ui.showToast('还在收尾，稍等一下再确认')
    return
  }
  applyProposal()
  const ok = await decide(true)
  if (ok && current) emit('apply-diff', current)
}

/**
 * 拒绝提案（续跑让 agent 追问方向，不自动重试同一个改法，设计 §5.3）。
 *
 * @returns {Promise<void>}
 */
async function rejectApply() {
  const currentRun = runId.value
  if (running.value) {
    ui.showToast('还在收尾，稍等一下再操作')
    return
  }
  rejectProposal()
  if (currentRun) emit('reject-diff', currentRun)
  await decide(false)
}

/**
 * 基于当前正文重新生成：旧卡标「已被替换」，再发一次同样的目标。
 *
 * @returns {Promise<void>}
 */
async function regenerate() {
  const currentRun = runId.value
  const goal = lastGoalText.value
  markSuperseded()
  if (currentRun) emit('regenerate', currentRun)
  if (goal) await submit(goal)
}

/**
 * 重新打开某份提案的对比层。
 *
 * @param {object} target 提案
 * @returns {void}
 */
function reopen(target) {
  if (target) emit('open-diff', target)
}

defineExpose({ confirmApply, rejectApply, regenerate, submit })
</script>

<template>
  <section class="agent-panel">
    <header class="ap-head">
      <div class="ap-head-main">
        <span class="ap-kicker">AGENT CONSOLE</span>
        <h2 class="ap-title">AI 协作</h2>
      </div>
      <div class="ap-head-right">
        <span class="ap-status" :class="`is-${statusTone}`"><i></i>{{ statusLabel }}</span>
        <button
          type="button"
          class="ap-icon"
          title="清空会话"
          :disabled="running || !messages.length"
          @click="reset()"
        >
          <Eraser :size="14" />
        </button>
      </div>
    </header>

    <div ref="streamEl" class="ap-stream">
      <div v-if="!messages.length" class="ap-empty">
        <Sparkles :size="20" />
        <strong>{{ docId ? '问点什么，或者让它改一段' : '先打开一篇文档' }}</strong>
        <p>
          它会读正文、查笔记与知识库；改正文之前一定先给你看 diff，你确认了才写入。
        </p>
      </div>

      <AgentMessage
        v-for="message in messages"
        :key="message.id"
        :message="message"
        :expanded="message.expanded === true"
        @toggle="onToggle"
        @open-card="onOpenCard"
      >
        <template #card="{ card }">
          <ToolTrace v-if="card.type === 'trace'" :steps="card.steps" />
          <DiffCard
            v-else-if="card.type === 'diff'"
            :proposal="card.proposal"
            :state="cardState(card)"
            :base-draft-version="Number(card.proposal.base_draft_version) || 0"
            :current-draft-version="draftVersion"
            @reopen="reopen(card.proposal)"
            @regenerate="regenerate()"
          />
          <ArtifactCard
            v-else-if="card.type === 'artifact'"
            :kind="card.kind"
            :items="card.items"
            @open="onArtifactOpen(card, $event)"
          />
        </template>
      </AgentMessage>
    </div>

    <p v-if="runError" class="ap-error">
      <TriangleAlert :size="13" />
      <span class="ap-error-text">{{ runError.message }}</span>
      <button v-if="runError.retryable && lastGoalText" type="button" @click="submit(lastGoalText)">
        重试
      </button>
    </p>

    <footer class="ap-composer">
      <PromptChips :selection="selection" :chips="chips" @pick="onPickChip" />

      <div v-if="selection" class="ap-pin">
        <span class="ap-pin-text">
          第 {{ selection.blockIndex + 1 }} 段 · {{ selection.text.length }} 字
        </span>
        <span v-if="selection.updated" class="ap-pin-badge">已更新</span>
        <button
          type="button"
          class="ap-pin-clear"
          aria-label="清除选区"
          @click="emit('clear-selection')"
        >
          <X :size="11" />
        </button>
      </div>

      <p v-if="configReady && !hasModel" class="ap-notice">
        <Settings :size="13" />
        <span>还没有可用模型</span>
        <button type="button" @click="openSettings">去设置里加一个</button>
      </p>

      <div class="ap-input">
        <textarea
          ref="inputEl"
          v-model="draftGoal"
          class="ap-textarea"
          rows="3"
          maxlength="4000"
          :placeholder="placeholder"
          :disabled="!hasModel"
          @keydown.ctrl.enter.prevent="submit()"
          @keydown.meta.enter.prevent="submit()"
        ></textarea>
        <div class="ap-input-actions">
          <span class="ap-input-hint">{{ draftGoal.length }}/4000</span>
          <button v-if="running" type="button" class="ap-btn is-stop" @click="stop()">
            <Square :size="11" />
            停止
          </button>
          <button
            v-else
            type="button"
            class="ap-btn is-send"
            :disabled="!canSend"
            @click="submit()"
          >
            <Send :size="12" />
            发送
          </button>
        </div>
      </div>

      <div class="ap-foot">
        <span>Ctrl+Enter 发送</span>
        <span v-if="modelLabel" class="ap-foot-model">{{ modelLabel }}</span>
        <span v-if="config.maxSteps">最多 {{ config.maxSteps }} 步</span>
      </div>

      <div v-if="undoVisible" class="ap-undo">
        <span>已应用 AI 修改</span>
        <button type="button" @click="emit('undo')">撤销 · {{ undoSeconds }}s</button>
      </div>
    </footer>
  </section>
</template>

<style scoped>
.agent-panel {
  min-width: 0;
  min-height: 0;
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  border: 1px solid var(--border-soft);
  border-radius: var(--r-lg);
  background: var(--sidebar);
  box-shadow: var(--hi-edge), var(--elev-1);
}

/* ---- ① 头部状态条 ---- */
.ap-head {
  flex: none;
  min-height: 63px;
  padding: 13px 13px 11px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  border-bottom: 1px solid var(--border-soft);
}

.ap-head-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.ap-kicker {
  color: var(--faint);
  font: 10px/1.3 Consolas, "Courier New", monospace;
  letter-spacing: 0.13em;
  text-transform: uppercase;
}

.ap-title {
  margin: 3px 0 0;
  font-size: var(--fs-base);
  font-weight: 650;
  line-height: 1.2;
  color: var(--text);
}

.ap-head-right {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--sp-1);
}

.ap-status {
  display: flex;
  align-items: center;
  gap: 5px;
  font: 10px/1 Consolas, "Courier New", monospace;
  letter-spacing: 0.06em;
  color: var(--faint);
  white-space: nowrap;
}

.ap-status i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
}

.ap-status.is-ready {
  color: var(--accent);
}

.ap-status.is-busy {
  color: var(--warn);
}

.ap-status.is-busy i {
  animation: ap-pulse 0.9s infinite;
}

.ap-status.is-waiting {
  color: var(--info);
}

.ap-status.is-error {
  color: var(--danger);
}

.ap-icon {
  width: 26px;
  height: 26px;
  display: grid;
  place-items: center;
  border: 1px solid transparent;
  border-radius: var(--r-sm);
  color: var(--faint);
}

.ap-icon:hover:not(:disabled) {
  border-color: var(--border-soft);
  background: var(--surface);
  color: var(--text);
}

.ap-icon:disabled {
  opacity: 0.35;
}

/* ---- ② 会话流 ---- */
.ap-stream {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: var(--sp-3) 11px;
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  background: var(--bg);
}

.ap-empty {
  margin: auto;
  padding: var(--sp-4) var(--sp-2);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-2);
  text-align: center;
  color: var(--faint);
}

.ap-empty svg {
  color: color-mix(in srgb, var(--accent) 45%, transparent);
}

.ap-empty strong {
  font-size: var(--fs-xs);
  font-weight: 500;
  color: var(--muted);
}

.ap-empty p {
  margin: 0;
  max-width: 230px;
  font-size: 10px;
  line-height: 1.65;
}

.ap-error {
  flex: none;
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin: 0;
  padding: var(--sp-2) 11px;
  border-top: 1px solid color-mix(in srgb, var(--danger) 30%, transparent);
  background: var(--danger-soft);
  color: var(--text);
  font-size: var(--fs-2xs);
  line-height: 1.5;
}

.ap-error svg {
  flex: none;
  margin-top: 1px;
  color: var(--danger);
}

.ap-error-text {
  flex: 1;
  min-width: 0;
  word-break: break-word;
}

.ap-error button {
  flex: none;
  color: var(--danger);
  font-size: var(--fs-2xs);
  text-decoration: underline;
}

/* ---- ③ 输入区 ---- */
.ap-composer {
  flex: none;
  padding: var(--sp-2) 11px 0;
  border-top: 1px solid var(--border-soft);
  background: var(--panel);
}

.ap-pin {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  margin-bottom: var(--sp-1);
  padding: 3px var(--sp-2);
  border: 1px solid color-mix(in srgb, var(--accent) 30%, transparent);
  border-radius: var(--r-xs);
  background: var(--accent-soft);
  font-size: var(--fs-2xs);
  color: var(--text);
}

.ap-pin-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ap-pin-badge {
  flex: none;
  padding: 0 5px;
  border-radius: 999px;
  color: var(--accent);
  background: color-mix(in srgb, var(--accent) 22%, transparent);
}

.ap-pin-clear {
  flex: none;
  display: inline-flex;
  color: var(--muted);
}

.ap-pin-clear:hover {
  color: var(--danger);
}

.ap-notice {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  margin: 0 0 var(--sp-1);
  padding: var(--sp-1) var(--sp-2);
  border: 1px dashed var(--border);
  border-radius: var(--r-xs);
  font-size: var(--fs-2xs);
  color: var(--muted);
}

.ap-notice span {
  flex: 1;
}

.ap-notice button {
  color: var(--accent);
  font-size: var(--fs-2xs);
}

.ap-input {
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--bg);
  overflow: hidden;
}

.ap-input:focus-within {
  border-color: color-mix(in srgb, var(--accent) 40%, transparent);
}

.ap-textarea {
  width: 100%;
  min-height: 62px;
  max-height: 160px;
  resize: vertical;
  padding: var(--sp-2);
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--text);
  font-size: var(--fs-xs);
  line-height: 1.6;
}

.ap-textarea::placeholder {
  color: var(--faint);
}

.ap-textarea:disabled {
  color: var(--faint);
}

.ap-input-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  padding: 0 var(--sp-2) var(--sp-1);
}

.ap-input-hint {
  flex: 1;
  font: 10px/1 Consolas, "Courier New", monospace;
  color: var(--faint);
}

.ap-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: 26px;
  padding: 0 var(--sp-3);
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  font-size: var(--fs-2xs);
  color: var(--muted);
  background: var(--surface);
  transition: background var(--t-fast), color var(--t-fast), border-color var(--t-fast);
}

.ap-btn.is-send {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--accent);
}

.ap-btn.is-send:hover:not(:disabled) {
  background: color-mix(in srgb, var(--accent) 24%, transparent);
  color: var(--accent-hover);
}

.ap-btn.is-stop {
  border-color: color-mix(in srgb, var(--warn) 55%, transparent);
  background: var(--warn-soft);
  color: var(--warn);
}

.ap-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

/* ---- ④ 底部 ---- */
.ap-foot {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  height: 26px;
  font: 10px/1 Consolas, "Courier New", monospace;
  color: var(--faint);
}

.ap-foot span {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ap-foot-model {
  flex: 1;
  min-width: 0;
  text-align: right;
  text-transform: uppercase;
}

.ap-undo {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0 -11px;
  padding: var(--sp-1) 11px;
  border-top: 1px solid var(--border-soft);
  background: var(--success-soft);
  font-size: var(--fs-2xs);
  color: var(--text);
}

.ap-undo span {
  flex: 1;
}

.ap-undo button {
  color: var(--success);
  font-weight: 600;
}

.ap-undo button:hover {
  text-decoration: underline;
}

@keyframes ap-pulse {
  50% {
    opacity: 0.35;
  }
}

@media (max-width: 920px) {
  .ap-stream {
    padding: var(--sp-2);
  }

  .ap-composer {
    padding-left: var(--sp-2);
    padding-right: var(--sp-2);
  }

  .ap-undo {
    margin-left: calc(var(--sp-2) * -1);
    margin-right: calc(var(--sp-2) * -1);
    padding-left: var(--sp-2);
    padding-right: var(--sp-2);
  }
}
</style>
