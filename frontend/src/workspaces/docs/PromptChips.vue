<script setup>
/**
 * PromptChips —— 面板底部的 5 个快捷指令 chips。
 *
 * 契约（设计 §7.2）：
 *   props : `selection`（钉住的选区快照，可为 null）、`chips`（可选，默认按开关取 5 个）
 *   emits : `pick(text)` —— **只把模板文本填进输入框，绝不发送**
 *
 * 第 5 个「转待办」受 `agentChips.js` 的 `TODO_CHIP_ENABLED` / 调用方传入的
 * `chips` 双重控制；关掉时不渲染，也不留空位。
 */
import { computed } from 'vue'
import { ArrowRight, ListTodo, MessageSquareText, PenLine, Sparkles } from 'lucide-vue-next'
import { buildChipText, findChip, hasSelection, visibleChips } from './agentChips.js'

const props = defineProps({
  /** 钉住的选区快照 `{ start, end, text, blockIndex, ... }`，无选区为 null */
  selection: { type: Object, default: null },
  /** 自定义 chip 列表（模板对象或 id 字符串）；不传则用 visibleChips() */
  chips: { type: Array, default: null },
})

const emit = defineEmits(['pick'])

/** chip id → 图标组件；未知 id 退化为 Sparkles，绝不因图标缺失渲染失败 */
const ICONS = {
  summarize: Sparkles,
  polish: PenLine,
  continue: ArrowRight,
  ask: MessageSquareText,
  todo: ListTodo,
}

const list = computed(() => {
  const source = Array.isArray(props.chips) && props.chips.length ? props.chips : visibleChips()
  return source
    .map((entry) => (typeof entry === 'string' ? findChip(entry) : entry))
    .filter((chip) => Boolean(chip && chip.id))
})

const selectionActive = computed(() => hasSelection(props.selection))

/**
 * 图标解析。
 *
 * @param {object} chip chip 模板
 * @returns {object} lucide 组件
 */
function iconFor(chip) {
  return ICONS[chip.id] || Sparkles
}

/**
 * 点击 chip：生成模板文本并 emit `pick`。
 * 这里**不做**任何发送动作，也不清空选区——用户可以先改词再发。
 *
 * @param {object} chip chip 模板
 * @returns {void}
 */
function onPick(chip) {
  const text = buildChipText(chip, props.selection)
  if (!text) return
  emit('pick', text)
}
</script>

<template>
  <div class="prompt-chips">
    <div class="pc-row">
      <button
        v-for="chip in list"
        :key="chip.id"
        type="button"
        class="pc-chip"
        :class="{ 'is-armed': selectionActive && chip.needsSelection }"
        :title="chip.hint"
        :data-chip="chip.id"
        @click="onPick(chip)"
      >
        <component :is="iconFor(chip)" :size="13" />
        <span class="pc-label">{{ chip.label }}</span>
        <i v-if="selectionActive && chip.needsSelection" class="pc-dot" aria-hidden="true"></i>
      </button>
    </div>
    <p class="pc-hint">
      <span v-if="selectionActive" class="pc-pin">已钉住选区</span>
      <span>点一下只填入输入框，不会自动发送</span>
    </p>
  </div>
</template>

<style scoped>
.prompt-chips {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  padding: 0 0 var(--sp-2);
}

.pc-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-1);
}

.pc-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 var(--sp-2);
  border: 1px solid var(--border-soft);
  border-radius: 999px;
  background: var(--input);
  color: var(--muted);
  font-size: var(--fs-xs);
  line-height: 1;
  transition: border-color var(--t-fast), background var(--t-fast), color var(--t-fast);
}

.pc-chip:hover {
  border-color: var(--line-strong);
  background: var(--surface);
  color: var(--text);
}

.pc-chip:active {
  transform: translateY(0.5px);
}

.pc-chip.is-armed {
  border-color: color-mix(in srgb, var(--accent) 45%, transparent);
  color: var(--text);
}

.pc-label {
  white-space: nowrap;
}

.pc-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--accent);
  flex: none;
}

.pc-hint {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  margin: 0;
  font-size: var(--fs-2xs);
  color: var(--faint);
  letter-spacing: 0.01em;
}

.pc-pin {
  color: var(--accent);
  padding: 1px 5px;
  border-radius: var(--r-2xs);
  background: var(--accent-soft);
}
</style>
