<script setup>
/**
 * ToolTrace —— 工具轨迹条。
 *
 * 契约（设计 §7.2 / §13-3）：
 *   props : `steps[]`、`defaultOpen`（**无 emits**）
 *
 * 折叠态：一行摘要「读了文档 · 检索知识库 3 条」；
 * 展开态：逐行明细（工具名 / 参数预览 / 结果摘要 / 耗时）。
 * 默认只展开前 3 步，其余折成「… 还有 N 步」（§13-3），避免长轨迹把输入区挤出视口。
 * 失败行整行标红（`--danger`）且**可单独展开**看 `error`。
 *
 * `steps[]` 元素字段取自后端 `tool_call` / `tool_result` 事件
 * （`src/zhiji/agent/events.py`）：`call_id` / `name` / `args_preview` /
 * `ok` / `summary` / `data` / `latency_ms` / `error`。宿主 `useAgentRun` 会把
 * 同一 `call_id` 的 call 与 result 合并成一步；未合并时按 `status` 兜底。
 */
import { computed, reactive, ref } from 'vue'
import { Check, ChevronDown, ChevronRight, CircleAlert, LoaderCircle, TriangleAlert } from 'lucide-vue-next'

/** 展开态下默认展示的步数（设计 §13-3） */
const FOLD_LIMIT = 3

/** 工具名 → 中文动作短语（摘要行用） */
const TOOL_LABELS = Object.freeze({
  read_document: '读了文档',
  update_document: '修改文档',
  search_knowledge: '检索知识库',
  list_notes: '列出笔记',
  read_note: '读笔记',
  create_note: '建笔记',
  create_todo: '建待办',
  import_note_to_knowledge: '导入知识库',
})

const props = defineProps({
  /** 工具步骤数组 */
  steps: { type: Array, default: () => [] },
  /** 初始是否展开（默认展开，见 §13-3） */
  defaultOpen: { type: Boolean, default: true },
})

const open = ref(props.defaultOpen)
const showAll = ref(false)
/** 失败行的错误详情展开状态：key → boolean */
const detailOpen = reactive({})

/**
 * 从 `data` 里推断「条数」（检索命中数 / 产物条数），推不出返回 0。
 *
 * @param {object | null} data 工具结果 data
 * @returns {number} 条数
 */
function countHint(data) {
  if (!data || typeof data !== 'object') return 0
  const arrays = ['hits', 'items', 'results', 'chunks', 'todos']
  for (const field of arrays) {
    if (Array.isArray(data[field])) return data[field].length
  }
  for (const field of ['count', 'total', 'hit_count']) {
    const num = Number(data[field])
    if (Number.isFinite(num)) return Math.trunc(num)
  }
  return 0
}

/**
 * 归一化一步工具调用。
 *
 * @param {object} step 原始步骤
 * @param {number} index 下标
 * @returns {object} 渲染用步骤
 */
function normalizeStep(step, index) {
  const source = step && typeof step === 'object' ? step : {}
  const name = String(source.name || '')
  const explicitStatus = source.status
  const status =
    explicitStatus === 'failed' || explicitStatus === 'ok' || explicitStatus === 'running'
      ? explicitStatus
      : source.ok === false
        ? 'failed'
        : source.ok === true
          ? 'ok'
          : 'running'
  const latency = Number(source.latency_ms)
  return {
    key: String(source.call_id || source.id || `step-${index}`),
    name,
    label: TOOL_LABELS[name] || name || '工具调用',
    argsPreview: typeof source.args_preview === 'string' ? source.args_preview : '',
    summary: typeof source.summary === 'string' ? source.summary : '',
    error: source.error ? String(source.error) : '',
    latencyMs: Number.isFinite(latency) ? Math.trunc(latency) : 0,
    count: countHint(source.data),
    status,
    failed: status === 'failed',
  }
}

const rows = computed(() => (Array.isArray(props.steps) ? props.steps : []).map(normalizeStep))

/** 折叠态摘要：按出现顺序合并同名动作，带条数的补「N 条」 */
const summaryText = computed(() => {
  if (!rows.value.length) return '暂无工具调用'
  const order = []
  const counts = new Map()
  for (const row of rows.value) {
    if (!counts.has(row.label)) {
      counts.set(row.label, row.count)
      order.push(row.label)
    } else if (row.count > counts.get(row.label)) {
      counts.set(row.label, row.count)
    }
  }
  const parts = order.map((label) => {
    const count = counts.get(label)
    return count > 0 ? `${label} ${count} 条` : label
  })
  const failed = rows.value.filter((row) => row.failed).length
  if (failed > 0) parts.push(`${failed} 步失败`)
  return parts.join(' · ')
})

const failedCount = computed(() => rows.value.filter((row) => row.failed).length)
const totalLatency = computed(() => rows.value.reduce((sum, row) => sum + row.latencyMs, 0))
const hiddenCount = computed(() => Math.max(0, rows.value.length - FOLD_LIMIT))
const visibleRows = computed(() => (showAll.value ? rows.value : rows.value.slice(0, FOLD_LIMIT)))

/**
 * 展开/折叠整条轨迹。
 *
 * @returns {void}
 */
function toggle() {
  open.value = !open.value
}

/**
 * 展开/折叠某一步的错误详情（仅失败行可展开）。
 *
 * @param {object} row 渲染用步骤
 * @returns {void}
 */
function toggleDetail(row) {
  if (!row.failed) return
  detailOpen[row.key] = !detailOpen[row.key]
}
</script>

<template>
  <section class="tool-trace" :class="{ 'is-open': open, 'has-failed': failedCount > 0 }">
    <button type="button" class="tt-head" :aria-expanded="open" @click="toggle">
      <span class="tt-dot" :class="{ 'is-failed': failedCount > 0 }" aria-hidden="true"></span>
      <span class="tt-summary">{{ summaryText }}</span>
      <span class="tt-meta">
        <span v-if="totalLatency" class="tt-total">{{ totalLatency }} ms</span>
        <ChevronDown v-if="open" :size="13" />
        <ChevronRight v-else :size="13" />
      </span>
    </button>

    <div v-if="open" class="tt-rows">
      <div
        v-for="row in visibleRows"
        :key="row.key"
        class="tt-row"
        :class="{ 'is-failed': row.failed, 'is-running': row.status === 'running' }"
      >
        <button
          type="button"
          class="tt-row-main"
          :disabled="!row.failed"
          :aria-expanded="row.failed ? Boolean(detailOpen[row.key]) : undefined"
          @click="toggleDetail(row)"
        >
          <span class="tt-status" aria-hidden="true">
            <Check v-if="row.status === 'ok'" :size="11" />
            <CircleAlert v-else-if="row.failed" :size="11" />
            <LoaderCircle v-else :size="11" />
          </span>
          <span class="tt-name">{{ row.label }}</span>
          <code v-if="row.argsPreview" class="tt-args">{{ row.argsPreview }}</code>
          <span v-if="row.latencyMs" class="tt-latency">{{ row.latencyMs }}ms</span>
          <ChevronDown
            v-if="row.failed"
            :size="12"
            class="tt-caret"
            :class="{ 'is-rotated': detailOpen[row.key] }"
          />
        </button>

        <p v-if="row.summary" class="tt-row-summary" :class="{ 'is-error-text': row.failed }">
          {{ row.summary }}
        </p>

        <div v-if="row.failed && detailOpen[row.key]" class="tt-error">
          <TriangleAlert :size="12" />
          <span>{{ row.error || row.summary || '工具执行失败（后端未给出错误详情）' }}</span>
        </div>
      </div>

      <button v-if="hiddenCount > 0 && !showAll" type="button" class="tt-more" @click="showAll = true">
        … 还有 {{ hiddenCount }} 步
      </button>
    </div>
  </section>
</template>

<style scoped>
.tool-trace {
  border: 1px solid var(--border-soft);
  border-radius: var(--r-sm);
  background: var(--input);
  overflow: hidden;
}

.tool-trace.has-failed {
  border-color: color-mix(in srgb, var(--danger) 32%, var(--border-soft));
}

.tt-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  width: 100%;
  padding: 5px var(--sp-2);
  font-size: var(--fs-2xs);
  color: var(--muted);
  text-align: left;
}

.tt-head:hover {
  background: var(--surface);
  color: var(--text);
}

.tt-dot {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent);
}

.tt-dot.is-failed {
  background: var(--danger);
}

.tt-summary {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  letter-spacing: 0.01em;
}

.tt-meta {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--faint);
  font-variant-numeric: tabular-nums;
}

.tt-rows {
  border-top: 1px solid var(--border-soft);
  padding: var(--sp-1) var(--sp-2) var(--sp-2);
  display: flex;
  flex-direction: column;
  gap: 2px;
  background: var(--bg);
}

.tt-row {
  border-radius: var(--r-2xs);
  padding: 2px 0;
}

.tt-row.is-failed {
  background: var(--danger-soft);
  box-shadow: inset 2px 0 0 var(--danger);
  padding-left: var(--sp-1);
}

.tt-row-main {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 2px var(--sp-1);
  font-size: var(--fs-2xs);
  color: var(--text);
  text-align: left;
  cursor: default;
}

.tt-row-main:not(:disabled) {
  cursor: pointer;
}

.tt-status {
  flex: none;
  display: inline-flex;
  color: var(--accent);
}

.tt-row.is-failed .tt-status {
  color: var(--danger);
}

.tt-row.is-running .tt-status {
  color: var(--gold);
}

.tt-name {
  flex: none;
  font-weight: 500;
}

.tt-row.is-failed .tt-name {
  color: var(--danger);
}

.tt-args {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: Consolas, "Courier New", monospace;
  font-size: 10px;
  color: var(--faint);
}

.tt-latency {
  flex: none;
  color: var(--faint);
  font-variant-numeric: tabular-nums;
}

.tt-caret {
  flex: none;
  color: var(--danger);
  transition: transform var(--t-fast);
}

.tt-caret.is-rotated {
  transform: rotate(180deg);
}

.tt-row-summary {
  margin: 0;
  padding: 0 var(--sp-1) 2px 21px;
  font-size: var(--fs-2xs);
  line-height: 1.5;
  color: var(--faint);
}

.tt-row-summary.is-error-text {
  color: color-mix(in srgb, var(--danger) 82%, var(--text));
}

.tt-error {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin: 2px 0 2px 21px;
  padding: var(--sp-1) var(--sp-2);
  border-radius: var(--r-2xs);
  background: color-mix(in srgb, var(--danger) 16%, transparent);
  color: color-mix(in srgb, var(--danger) 70%, var(--text));
  font-size: var(--fs-2xs);
  line-height: 1.55;
  word-break: break-word;
}

.tt-more {
  align-self: flex-start;
  margin-top: 2px;
  padding: 2px var(--sp-1);
  font-size: var(--fs-2xs);
  color: var(--muted);
}

.tt-more:hover {
  color: var(--accent);
}
</style>
