<script setup>
/**
 * DiffOverlay —— 覆盖在编辑区之上的对比层。
 *
 * 契约（设计 §7.2 / §7.3）：
 *   props : `open` / `blocks` / `stats` / `mode` / `stale`
 *   emits : `confirm` / `reject` / `regenerate` / `close`
 *
 * 三条硬约束：
 * 1. 根节点 `position:absolute; inset:0`，**调用方负责给容器加 `position:relative`**；
 *    关闭时由 `v-if` 卸载，编辑区回到正常编辑态，正文一字未动。
 * 2. `segments` 只做 `v-for` + `:class` 渲染，**禁止 `v-html`**（防注入）。
 * 3. `stale`（提案 base 版本 ≠ 当前 draft 版本）时禁用确认，按钮文案改为
 *    「重新生成后再确认」——比对逻辑在前端（后端不知道编辑器此刻状态，§7.5）。
 */
import { computed } from 'vue'
import { Check, RotateCcw, TriangleAlert, X } from 'lucide-vue-next'
import { MODE_LABEL, buildDiffRows, resolveDiffMode, summarizeStats } from '../../lib/diffRender.js'

const props = defineProps({
  /** 是否显示对比层 */
  open: { type: Boolean, default: false },
  /** 后端 `diff_proposal.blocks` */
  blocks: { type: Array, default: () => [] },
  /** 后端 `diff_proposal.stats` */
  stats: { type: Object, default: () => ({}) },
  /** 后端 `diff_proposal.mode`（`blocks` / `full`） */
  mode: { type: String, default: 'blocks' },
  /** 提案是否已过期（文档被改过） */
  stale: { type: Boolean, default: false },
})

const emit = defineEmits(['confirm', 'reject', 'regenerate', 'close'])

const resolvedMode = computed(() => resolveDiffMode(props.mode, props.stats))
const rows = computed(() => buildDiffRows(props.blocks, { mode: props.mode, stats: props.stats }).rows)
const summary = computed(() => summarizeStats(props.stats))
const modeLabel = computed(() => MODE_LABEL[resolvedMode.value] || MODE_LABEL.blocks)
const hasChanges = computed(() => rows.value.some((row) => row.type === 'changed'))
const confirmLabel = computed(() => (props.stale ? '重新生成后再确认' : '确认应用'))
const confirmTitle = computed(() =>
  props.stale ? '文档在提案之后被改动过，请先重新生成' : '把这份修改写入正文（可撤销）',
)

/**
 * 确认：过期提案直接拦截（按钮已 disabled，这里再兜一层，防键盘触发）。
 *
 * @returns {void}
 */
function onConfirm() {
  if (props.stale || !hasChanges.value) return
  emit('confirm')
}

/**
 * 拒绝：不做任何正文变更，由宿主续跑 run 让 agent 追问方向（§5.3）。
 *
 * @returns {void}
 */
function onReject() {
  emit('reject')
}

/**
 * 重新生成：让宿主基于当前正文再跑一次提案。
 *
 * @returns {void}
 */
function onRegenerate() {
  emit('regenerate')
}

/**
 * 关闭对比层：等价于「先不看」，提案仍在面板里，可再次打开。
 *
 * @returns {void}
 */
function onClose() {
  emit('close')
}
</script>

<template>
  <div v-if="open" class="diff-overlay" role="dialog" aria-modal="true" aria-label="Agent 修改预览">
    <header class="dfo-head">
      <div class="dfo-head-main">
        <span class="dfo-kicker">AGENT DIFF · {{ modeLabel }}</span>
        <h3 class="dfo-title">建议的修改</h3>
      </div>
      <div class="dfo-head-right">
        <span class="dfo-head-stat">
          <b class="is-add">+{{ summary.added }}</b>
          <i>/</i>
          <b class="is-del">−{{ summary.removed }}</b>
          <em>字</em>
        </span>
        <button type="button" class="dfo-icon-btn" aria-label="关闭对比层" @click="onClose">
          <X :size="15" />
        </button>
      </div>
    </header>

    <div class="dfo-body">
      <p v-if="stale" class="dfo-notice is-stale">
        <TriangleAlert :size="14" />
        <span>文档在这份提案之后被改动过，提案已过期。请重新生成，或先撤销你的改动。</span>
      </p>
      <p v-else-if="!hasChanges" class="dfo-notice">
        <span>没有检测到差异——正文与提案内容一致。</span>
      </p>

      <div v-for="row in rows" :key="row.key" class="dfo-row">
        <!-- 未变区折叠：只给行数，不渲染原文（后端 equal 块本来就不带正文） -->
        <div v-if="row.type === 'omitted'" class="dfo-omitted">
          <span class="dfo-omitted-line" aria-hidden="true"></span>
          <span class="dfo-omitted-text">{{ row.label }}</span>
          <small v-if="row.hint" class="dfo-omitted-hint">{{ row.hint }}</small>
          <span class="dfo-omitted-line" aria-hidden="true"></span>
        </div>

        <!-- 变更块：左旧右新双列，窄屏单列上下叠 -->
        <article v-else class="dfo-block" :class="`is-${row.tone}`">
          <div class="dfo-block-head">
            <span class="dfo-badge">{{ row.label }}</span>
            <span v-if="row.paragraph" class="dfo-para">{{ row.paragraph }}</span>
            <span class="dfo-lines">{{ row.lineLabel }}</span>
          </div>

          <div class="dfo-cols">
            <div class="dfo-col is-old">
              <span class="dfo-col-tag">原</span>
              <p v-if="row.oldText" class="dfo-text">{{ row.oldText }}</p>
              <p v-else class="dfo-text is-empty">（此处原为空）</p>
            </div>
            <div class="dfo-col is-new">
              <span class="dfo-col-tag">改后</span>
              <!-- segments 逐段渲染；changed 的片段加底色。绝不拼 HTML。 -->
              <p v-if="row.segments.length" class="dfo-text">
                <span
                  v-for="(seg, segIndex) in row.segments"
                  :key="segIndex"
                  :class="{ 'is-changed': seg.changed }"
                >{{ seg.text }}</span>
              </p>
              <p v-else-if="row.newText" class="dfo-text">{{ row.newText }}</p>
              <p v-else class="dfo-text is-empty">（整段删除）</p>
            </div>
          </div>
        </article>
      </div>
    </div>

    <footer class="dfo-foot">
      <div class="dfo-foot-stat">
        <span class="dfo-foot-delta">{{ summary.deltaLabel }}</span>
        <span class="dfo-foot-sep">·</span>
        <span>{{ summary.blockLabel }}</span>
        <span class="dfo-foot-sep">·</span>
        <span>{{ summary.oldLines }} 行 → {{ summary.newLines }} 行</span>
      </div>
      <div class="dfo-foot-actions">
        <button type="button" class="dfo-btn" @click="onReject">拒绝</button>
        <button type="button" class="dfo-btn" @click="onRegenerate">
          <RotateCcw :size="13" />
          重新生成
        </button>
        <button
          type="button"
          class="dfo-btn is-primary"
          :disabled="stale || !hasChanges"
          :title="confirmTitle"
          @click="onConfirm"
        >
          <Check :size="14" />
          {{ confirmLabel }}
        </button>
      </div>
    </footer>
  </div>
</template>

<style scoped>
.diff-overlay {
  position: absolute;
  inset: 0;
  z-index: 40;
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: var(--panel);
  border: 1px solid var(--line-strong);
  border-radius: var(--r-lg);
  box-shadow: var(--shadow), var(--hi-edge);
  overflow: hidden;
}

/* ---- 头部 ---- */
.dfo-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border-bottom: 1px solid var(--border-soft);
  background: var(--sidebar);
}

.dfo-head-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.dfo-kicker {
  font-size: var(--fs-2xs);
  letter-spacing: 0.12em;
  color: var(--faint);
  text-transform: uppercase;
}

.dfo-title {
  margin: 0;
  font-size: var(--fs-lg);
  font-weight: 600;
  color: var(--text);
}

.dfo-head-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}

.dfo-head-stat {
  display: inline-flex;
  align-items: baseline;
  gap: 3px;
  padding: 3px var(--sp-2);
  border: 1px solid var(--border-soft);
  border-radius: 999px;
  background: var(--input);
  font-size: var(--fs-xs);
  font-variant-numeric: tabular-nums;
}

.dfo-head-stat b {
  font-weight: 600;
}

.dfo-head-stat .is-add {
  color: var(--success);
}

.dfo-head-stat .is-del {
  color: var(--danger);
}

.dfo-head-stat i {
  color: var(--faint);
  font-style: normal;
}

.dfo-head-stat em {
  color: var(--faint);
  font-style: normal;
  font-size: var(--fs-2xs);
}

.dfo-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: var(--r-sm);
  color: var(--muted);
  border: 1px solid transparent;
  transition: background var(--t-fast), color var(--t-fast), border-color var(--t-fast);
}

.dfo-icon-btn:hover {
  background: var(--surface);
  border-color: var(--border-soft);
  color: var(--text);
}

/* ---- 正文滚动区 ---- */
.dfo-body {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: var(--sp-3);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  background:
    linear-gradient(180deg, rgba(255, 255, 255, 0.02), rgba(255, 255, 255, 0) 120px),
    var(--bg);
}

.dfo-notice {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-1);
  margin: 0 0 var(--sp-1);
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-soft);
  border-radius: var(--r-sm);
  background: var(--input);
  color: var(--muted);
  font-size: var(--fs-xs);
  line-height: 1.5;
}

.dfo-notice.is-stale {
  border-color: color-mix(in srgb, var(--danger) 40%, transparent);
  background: var(--danger-soft);
  color: var(--text);
}

/* ---- 未变区折叠 ---- */
.dfo-omitted {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 2px 0;
}

.dfo-omitted-line {
  flex: 1;
  height: 1px;
  background: repeating-linear-gradient(
    90deg,
    var(--border) 0 4px,
    transparent 4px 8px
  );
}

.dfo-omitted-text {
  flex: none;
  font-size: var(--fs-2xs);
  letter-spacing: 0.04em;
  color: var(--faint);
  padding: 2px var(--sp-2);
  border-radius: 999px;
  background: var(--surface);
  border: 1px solid var(--border-soft);
}

.dfo-omitted-hint {
  flex: none;
  font-size: var(--fs-2xs);
  color: var(--faint);
}

/* ---- 变更块 ---- */
.dfo-block {
  border: 1px solid var(--border-soft);
  border-radius: var(--r-md);
  background: var(--surface);
  overflow: hidden;
}

.dfo-block.is-replace {
  border-left: 2px solid var(--gold);
}

.dfo-block.is-insert {
  border-left: 2px solid var(--success);
}

.dfo-block.is-delete {
  border-left: 2px solid var(--danger);
}

.dfo-block-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 5px var(--sp-2);
  border-bottom: 1px solid var(--border-soft);
  background: var(--sidebar);
  font-size: var(--fs-2xs);
  color: var(--faint);
}

.dfo-badge {
  padding: 1px 6px;
  border-radius: var(--r-2xs);
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--text);
  background: var(--surface-2);
}

.is-insert .dfo-badge {
  color: var(--success);
  background: var(--success-soft);
}

.is-delete .dfo-badge {
  color: var(--danger);
  background: var(--danger-soft);
}

.is-replace .dfo-badge {
  color: var(--gold);
  background: var(--gold-soft);
}

.dfo-para {
  font-family: Consolas, "Courier New", monospace;
  color: var(--muted);
}

.dfo-lines {
  margin-left: auto;
  font-variant-numeric: tabular-nums;
}

.dfo-cols {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 1px;
  background: var(--border-soft);
}

.dfo-col {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 5px var(--sp-2) var(--sp-2);
  min-width: 0;
}

.dfo-col.is-old {
  background: color-mix(in srgb, var(--danger-soft) 55%, var(--surface));
}

.dfo-col.is-new {
  background: color-mix(in srgb, var(--success-soft) 55%, var(--surface));
}

.dfo-col-tag {
  font-size: 10px;
  line-height: 1.2;
  letter-spacing: 0.1em;
  color: var(--muted);
}

.dfo-text {
  margin: 0;
  font-size: var(--fs-sm);
  line-height: 1.75;
  color: var(--text);
  white-space: pre-wrap;
  word-break: break-word;
}

.dfo-col.is-old .dfo-text {
  color: color-mix(in srgb, var(--text) 72%, var(--danger));
  text-decoration: line-through;
  text-decoration-color: color-mix(in srgb, var(--danger) 55%, transparent);
}

.dfo-text.is-empty {
  color: var(--faint);
  text-decoration: none;
  font-style: italic;
}

.dfo-text .is-changed {
  border-radius: 2px;
  padding: 0 1px;
  background: color-mix(in srgb, var(--success) 32%, transparent);
  box-shadow: inset 0 -1px 0 color-mix(in srgb, var(--success) 80%, transparent);
}

/* ---- 底部固定条 ---- */
.dfo-foot {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border-top: 1px solid var(--border);
  background: var(--sidebar);
  box-shadow: var(--btn-hi);
}

.dfo-foot-stat {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: var(--fs-xs);
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
}

.dfo-foot-delta {
  color: var(--text);
  font-weight: 600;
}

.dfo-foot-sep {
  color: var(--faint);
}

.dfo-foot-actions {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  flex: none;
}

.dfo-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 var(--sp-3);
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--input);
  color: var(--muted);
  font-size: var(--fs-xs);
  transition: background var(--t-fast), color var(--t-fast), border-color var(--t-fast);
}

.dfo-btn:hover:not(:disabled) {
  background: var(--surface);
  border-color: var(--line-strong);
  color: var(--text);
}

.dfo-btn.is-primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #04140f;
  font-weight: 600;
}

.dfo-btn.is-primary:hover:not(:disabled) {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
  color: #04140f;
}

.dfo-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

/* ---- 窄屏：单列上下叠 ---- */
@media (max-width: 720px) {
  .dfo-cols {
    grid-template-columns: 1fr;
  }

  .dfo-foot {
    flex-wrap: wrap;
    gap: var(--sp-2);
  }

  .dfo-foot-actions {
    margin-left: 0;
    width: 100%;
  }

  .dfo-foot-actions .dfo-btn {
    flex: 1;
    justify-content: center;
  }
}
</style>
