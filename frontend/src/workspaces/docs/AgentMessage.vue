<script setup>
/**
 * AgentMessage —— 会话流里的单条气泡。
 *
 * 契约（设计 §7.2）：
 *   props : `message`（`{ role, text, cards[] }`）、`expanded`
 *   emits : `toggle`（展开/收起长文本）、`open-card`（点卡片）
 *
 * 布局：user 靠右（accent 底），agent 靠左（panel 底 + 头像点）。
 * `cards[]` 不写死渲染，走 `card` 具名插槽交给宿主决定（DiffCard / ToolTrace /
 * ArtifactCard 都由 AgentPanel 插进来），插槽不填时降级成可点的通用卡。
 */
import { computed } from 'vue'
import { ChevronDown, ChevronRight, Sparkles } from 'lucide-vue-next'

/** 超过该字符数才出现「展开全文」，避免短消息挂一个多余按钮 */
const CLAMP_LIMIT = 220

const props = defineProps({
  /** 单条消息 `{ role: 'user'|'agent', text: string, cards?: Array }` */
  message: { type: Object, default: () => ({}) },
  /** 是否已展开长文本（由宿主受控） */
  expanded: { type: Boolean, default: false },
})

const emit = defineEmits(['toggle', 'open-card'])

const role = computed(() => (props.message && props.message.role === 'user' ? 'user' : 'agent'))
const isUser = computed(() => role.value === 'user')
const text = computed(() => {
  const raw = props.message ? props.message.text : ''
  return typeof raw === 'string' ? raw : String(raw ?? '')
})
const cards = computed(() => {
  const raw = props.message ? props.message.cards : null
  return Array.isArray(raw) ? raw.filter((card) => Boolean(card)) : []
})
const canCollapse = computed(() => text.value.length > CLAMP_LIMIT)
const clamped = computed(() => canCollapse.value && !props.expanded)
const visibleText = computed(() => {
  if (!clamped.value) return text.value
  return `${text.value.slice(0, CLAMP_LIMIT)}…`
})

/**
 * 卡片稳定 key：优先业务 id，其次标题，最后下标。
 *
 * @param {object} card 卡片数据
 * @param {number} index 下标
 * @returns {string} key
 */
function cardKey(card, index) {
  const id = card && (card.id || card.call_id || card.title)
  return id ? String(id) : `card-${index}`
}

/**
 * 展开/收起长文本。
 *
 * @returns {void}
 */
function onToggle() {
  emit('toggle', props.message)
}

/**
 * 打开卡片（宿主决定跳哪个工作区或展开哪个 diff）。
 *
 * @param {object} card 卡片数据
 * @returns {void}
 */
function onOpenCard(card) {
  emit('open-card', card)
}
</script>

<template>
  <article class="agent-message" :class="isUser ? 'is-user' : 'is-agent'">
    <span v-if="!isUser" class="am-avatar" aria-hidden="true"><Sparkles :size="12" /></span>

    <div class="am-main">
      <div class="am-bubble">
        <p class="am-text" :class="{ 'is-clamped': clamped }">{{ visibleText }}</p>
        <button v-if="canCollapse" type="button" class="am-toggle" @click="onToggle">
          <span>{{ expanded ? '收起' : '展开全文' }}</span>
          <ChevronDown v-if="expanded" :size="12" />
          <ChevronRight v-else :size="12" />
        </button>
      </div>

      <div v-if="cards.length" class="am-cards">
        <template v-for="(card, index) in cards" :key="cardKey(card, index)">
          <slot name="card" :card="card" :index="index" :open="() => onOpenCard(card)">
            <button type="button" class="am-card-fallback" @click="onOpenCard(card)">
              <span class="am-card-kind">{{ card.kind || card.type || 'CARD' }}</span>
              <strong class="am-card-title">{{ card.title || card.text || '查看详情' }}</strong>
              <ChevronRight :size="12" />
            </button>
          </slot>
        </template>
      </div>
    </div>
  </article>
</template>

<style scoped>
.agent-message {
  display: flex;
  gap: var(--sp-2);
  align-items: flex-start;
  width: 100%;
}

.agent-message.is-user {
  flex-direction: row-reverse;
}

.am-avatar {
  flex: none;
  width: 20px;
  height: 20px;
  margin-top: 2px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--accent);
  background: var(--accent-soft);
  border: 1px solid color-mix(in srgb, var(--accent) 32%, transparent);
}

.am-main {
  min-width: 0;
  max-width: 92%;
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}

.is-user .am-main {
  align-items: flex-end;
}

.am-bubble {
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--r-md);
  border: 1px solid var(--border-soft);
  background: var(--panel);
  box-shadow: var(--hi-edge);
}

.is-user .am-bubble {
  background: var(--accent-soft);
  border-color: color-mix(in srgb, var(--accent) 30%, transparent);
  border-bottom-right-radius: var(--r-2xs);
}

.is-agent .am-bubble {
  border-bottom-left-radius: var(--r-2xs);
}

.am-text {
  margin: 0;
  font-size: var(--fs-sm);
  line-height: 1.72;
  color: var(--text);
  white-space: pre-wrap;
  word-break: break-word;
}

.am-text.is-clamped {
  color: color-mix(in srgb, var(--text) 88%, var(--muted));
}

.am-toggle {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  margin-top: var(--sp-1);
  padding: 0;
  font-size: var(--fs-2xs);
  color: var(--accent);
}

.am-toggle:hover {
  color: var(--accent-hover);
}

.am-cards {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  width: 100%;
}

.am-card-fallback {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  width: 100%;
  padding: var(--sp-2);
  border: 1px solid var(--border-soft);
  border-radius: var(--r-sm);
  background: var(--input);
  color: var(--text);
  font-size: var(--fs-xs);
  text-align: left;
}

.am-card-fallback:hover {
  border-color: var(--line-strong);
  background: var(--surface);
}

.am-card-kind {
  flex: none;
  padding: 1px 5px;
  border-radius: var(--r-2xs);
  font-size: var(--fs-2xs);
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--muted);
  background: var(--surface-2);
}

.am-card-title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}
</style>
