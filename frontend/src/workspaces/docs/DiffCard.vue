<script setup>
/**
 * DiffCard —— 会话流里的 diff 摘要卡（设计 §7.2 / §7.5）。
 *
 * 契约：
 *   props : `proposal`（后端 `diff_proposal` 载荷）、`state`（5 态）、
 *           `baseDraftVersion`、`currentDraftVersion`
 *   emits : `reopen`（重新打开对比层）、`regenerate`（重新生成）
 *
 * 五态：`pending` 待确认 / `applied` 已应用 / `rejected` 已拒绝 /
 * `stale` 已过期 / `superseded` 已被替换。
 *
 * 两个硬约束：
 * 1. 摘要一律走 `summarizeStats()`，**不在组件里拼字符串**——「改 N 段 ·
 *    +38 / −52 字」的口径与 `DiffOverlay` 底部条必须完全一致；
 * 2. `stale` 时「打开对比层」按钮文案改为「重新生成后再确认」且禁用
 *    （设计 §7.5：过期提案不允许确认，只能重新生成或先撤销手改）。
 */
import { computed } from 'vue'
import { FileDiff, RotateCcw } from 'lucide-vue-next'
import { summarizeStats } from '../../lib/diffRender.js'

/** 5 态 → 徽标文案与色调（色调决定 CSS 类名） */
const STATE_META = Object.freeze({
  pending: { label: '待确认', tone: 'pending' },
  applied: { label: '已应用', tone: 'applied' },
  rejected: { label: '已拒绝', tone: 'rejected' },
  stale: { label: '已过期', tone: 'stale' },
  superseded: { label: '已被替换', tone: 'muted' },
})

const props = defineProps({
  /** 后端 `diff_proposal` 载荷 `{ blocks, stats, mode, base_draft_version, ... }` */
  proposal: { type: Object, default: () => ({}) },
  /** 卡片状态：pending / applied / rejected / stale / superseded */
  state: { type: String, default: 'pending' },
  /** 提案生成时的正文版本 */
  baseDraftVersion: { type: Number, default: 0 },
  /** 编辑器当前正文版本 */
  currentDraftVersion: { type: Number, default: 0 },
})

const emit = defineEmits(['reopen', 'regenerate'])

const stats = computed(() => summarizeStats(props.proposal ? props.proposal.stats : {}))
const meta = computed(() => STATE_META[props.state] || STATE_META.pending)
const isStale = computed(() => props.state === 'stale')
const canReopen = computed(
  () => props.state === 'pending' || props.state === 'applied' || props.state === 'rejected',
)
const reopenLabel = computed(() => (isStale.value ? '重新生成后再确认' : '打开对比层'))
const versionLabel = computed(() => {
  const base = Number(props.baseDraftVersion) || 0
  const current = Number(props.currentDraftVersion) || 0
  return base === current ? `基于 v${base}` : `基于 v${base} · 当前 v${current}`
})
const reopenTitle = computed(() => {
  if (isStale.value) return '正文已改动，这份提案不能再确认'
  return '在编辑区打开对比层（正文不会变）'
})

/**
 * 重新打开对比层。
 *
 * @returns {void}
 */
function onReopen() {
  if (!canReopen.value) return
  emit('reopen')
}

/**
 * 基于当前正文重新生成一份提案。
 *
 * @returns {void}
 */
function onRegenerate() {
  emit('regenerate')
}
</script>

<template>
  <section class="diff-card" :class="`is-${meta.tone}`">
    <header class="dc-head">
      <span class="dc-icon" aria-hidden="true"><FileDiff :size="13" /></span>
      <h4 class="dc-title">建议的修改</h4>
      <span class="dc-badge">{{ meta.label }}</span>
    </header>

    <div class="dc-body">
      <p class="dc-summary">
        <span class="dc-block">{{ stats.blockLabel }}</span>
        <span class="dc-sep">·</span>
        <span class="dc-delta">{{ stats.deltaLabel }}</span>
      </p>
      <p class="dc-version">{{ versionLabel }}</p>
    </div>

    <footer class="dc-foot">
      <button
        type="button"
        class="dc-btn is-primary"
        :disabled="!canReopen"
        :title="reopenTitle"
        @click="onReopen"
      >
        {{ reopenLabel }}
      </button>
      <button type="button" class="dc-btn" title="基于当前正文重新生成" @click="onRegenerate">
        <RotateCcw :size="12" />
        重新生成
      </button>
    </footer>
  </section>
</template>

<style scoped>
.diff-card {
  border: 1px solid var(--border-soft);
  border-radius: var(--r-sm);
  background: var(--input);
  overflow: hidden;
}

.diff-card.is-pending {
  border-color: color-mix(in srgb, var(--accent) 34%, var(--border-soft));
}

.diff-card.is-stale {
  border-color: color-mix(in srgb, var(--danger) 38%, var(--border-soft));
}

.dc-head {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px var(--sp-2);
  border-bottom: 1px solid var(--border-soft);
  background: var(--surface);
}

.dc-icon {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border-radius: var(--r-2xs);
  color: var(--accent);
  background: var(--accent-soft);
}

.is-stale .dc-icon {
  color: var(--danger);
  background: var(--danger-soft);
}

.dc-title {
  margin: 0;
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--text);
}

.dc-badge {
  margin-left: auto;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: var(--fs-2xs);
  color: var(--muted);
  background: var(--surface-2);
}

.is-pending .dc-badge {
  color: var(--accent);
  background: var(--accent-soft);
}

.is-applied .dc-badge {
  color: var(--success);
  background: var(--success-soft);
}

.is-rejected .dc-badge {
  color: var(--muted);
  background: var(--surface-2);
}

.is-stale .dc-badge {
  color: var(--danger);
  background: var(--danger-soft);
}

.dc-body {
  padding: var(--sp-2);
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.dc-summary {
  display: flex;
  align-items: baseline;
  gap: 4px;
  margin: 0;
  font-size: var(--fs-xs);
  color: var(--text);
  font-variant-numeric: tabular-nums;
}

.dc-block {
  font-weight: 600;
}

.dc-sep {
  color: var(--faint);
}

.dc-delta {
  color: var(--muted);
}

.dc-version {
  margin: 0;
  font: 10px/1.3 Consolas, "Courier New", monospace;
  color: var(--faint);
  letter-spacing: 0.02em;
}

.dc-foot {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  padding: 0 var(--sp-2) var(--sp-2);
}

.dc-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: 26px;
  padding: 0 var(--sp-2);
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  background: var(--surface);
  color: var(--muted);
  font-size: var(--fs-2xs);
  transition: background var(--t-fast), color var(--t-fast), border-color var(--t-fast);
}

.dc-btn:hover:not(:disabled) {
  border-color: var(--line-strong);
  color: var(--text);
}

.dc-btn.is-primary {
  flex: 1;
  border-color: color-mix(in srgb, var(--accent) 45%, transparent);
  background: var(--accent-soft);
  color: var(--accent);
}

.dc-btn.is-primary:hover:not(:disabled) {
  background: color-mix(in srgb, var(--accent) 22%, transparent);
  color: var(--accent-hover);
}

.dc-btn:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}
</style>
