<script setup>
/**
 * ArtifactCard —— agent 产出的产物卡（笔记 / 待办 / 资料）。
 *
 * 契约（设计 §7.2）：
 *   props : `kind`（`note` / `todo` / `knowledge`）、`items[]`
 *   emits : `open(item)` —— 由宿主决定跳到哪个工作区
 *
 * `kind` 兼容后端 `artifact` 事件的两种写法：`knowledge` 与 `knowledge_doc`
 * （见 `src/zhiji/agent/events.py` 的 `ArtifactKind`）。未知 kind 降级成笔记卡。
 * `items[]` 元素形如 `{ id, title, hint }`。
 */
import { computed } from 'vue'
import { Check, ChevronRight, Library, NotebookPen } from 'lucide-vue-next'

/** kind → 图标 / 标题 / 计数单位 */
const KIND_META = {
  note: {
    icon: NotebookPen,
    title: '新建笔记',
    unit: '篇',
    tone: 'note',
  },
  todo: {
    icon: Check,
    title: '新建待办',
    unit: '条',
    tone: 'todo',
  },
  knowledge: {
    icon: Library,
    title: '导入知识库',
    unit: '份',
    tone: 'knowledge',
  },
}

const props = defineProps({
  /** 产物类型：note / todo / knowledge（兼容 knowledge_doc） */
  kind: { type: String, default: 'note' },
  /** 产物条目 `[{ id, title, hint }]` */
  items: { type: Array, default: () => [] },
})

const emit = defineEmits(['open'])

const normalizedKind = computed(() => {
  const raw = String(props.kind || 'note')
  if (raw === 'knowledge_doc') return 'knowledge'
  return KIND_META[raw] ? raw : 'note'
})

const meta = computed(() => KIND_META[normalizedKind.value])
const icon = computed(() => meta.value.icon)

const rows = computed(() =>
  (Array.isArray(props.items) ? props.items : [])
    .filter((item) => item !== null && item !== undefined)
    .map((item, index) => {
      const source = typeof item === 'object' ? item : { title: String(item) }
      return {
        key: String(source.id || `item-${index}`),
        raw: source,
        title: String(source.title || source.name || source.text || `条目 ${index + 1}`),
        hint: String(source.hint || source.subtitle || source.summary || ''),
      }
    }),
)

/**
 * 点击条目：把原始 item 交给宿主（跳转需要 id，不能只传 title）。
 *
 * @param {object} row 渲染行
 * @returns {void}
 */
function onOpen(row) {
  emit('open', row.raw)
}
</script>

<template>
  <section class="artifact-card" :class="`is-${meta.tone}`">
    <header class="ac-head">
      <span class="ac-icon" aria-hidden="true"><component :is="icon" :size="13" /></span>
      <h4 class="ac-title">{{ meta.title }}</h4>
      <span class="ac-count">{{ rows.length }} {{ meta.unit }}</span>
    </header>

    <ul v-if="rows.length" class="ac-list">
      <li v-for="row in rows" :key="row.key">
        <button type="button" class="ac-item" @click="onOpen(row)">
          <span class="ac-item-main">
            <strong class="ac-item-title">{{ row.title }}</strong>
            <small v-if="row.hint" class="ac-item-hint">{{ row.hint }}</small>
          </span>
          <ChevronRight :size="12" class="ac-item-arrow" />
        </button>
      </li>
    </ul>
    <p v-else class="ac-empty">还没有条目</p>
  </section>
</template>

<style scoped>
.artifact-card {
  border: 1px solid var(--border-soft);
  border-radius: var(--r-sm);
  background: var(--input);
  overflow: hidden;
}

.ac-head {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px var(--sp-2);
  border-bottom: 1px solid var(--border-soft);
  background: var(--surface);
}

.ac-icon {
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

.is-todo .ac-icon {
  color: var(--gold);
  background: var(--gold-soft);
}

.is-knowledge .ac-icon {
  color: var(--info);
  background: var(--info-soft);
}

.ac-title {
  margin: 0;
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--text);
}

.ac-count {
  margin-left: auto;
  font-size: var(--fs-2xs);
  color: var(--faint);
  font-variant-numeric: tabular-nums;
}

.ac-list {
  list-style: none;
  margin: 0;
  padding: var(--sp-1) 0;
}

.ac-item {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  width: 100%;
  padding: 5px var(--sp-2);
  color: var(--text);
  text-align: left;
  transition: background var(--t-fast);
}

.ac-item:hover {
  background: var(--surface);
}

.ac-item-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.ac-item-title {
  font-size: var(--fs-xs);
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ac-item-hint {
  font-size: var(--fs-2xs);
  color: var(--faint);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ac-item-arrow {
  flex: none;
  color: var(--faint);
}

.ac-item:hover .ac-item-arrow {
  color: var(--accent);
}

.ac-empty {
  margin: 0;
  padding: var(--sp-2);
  font-size: var(--fs-2xs);
  color: var(--faint);
}
</style>
