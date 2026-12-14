<script setup>
// 临时预览页：仅用于 T12/T13 的人工/截图验收，验收后整目录删除。
import { ref } from 'vue'
import DiffOverlay from '../DiffOverlay.vue'
import PromptChips from '../PromptChips.vue'
import AgentMessage from '../AgentMessage.vue'
import ToolTrace from '../ToolTrace.vue'
import ArtifactCard from '../ArtifactCard.vue'
import { visibleChips } from '../agentChips.js'
import diffMock from './diffMock.json'
import diffMockFull from './diffMockFull.json'

const blocks = ref(diffMock.blocks)
const stats = ref(diffMock.stats)
const mode = ref(diffMock.mode)

const staleOpen = ref(true)
const fullOpen = ref(true)

const pickedCount = ref(0)
const sentCount = ref(0)
const draftText = ref('')
const lastOpen = ref('（尚未点击）')

const selection = ref({
  start: 120,
  end: 181,
  text: '我们预计在第三季度把获客成本压到 40 元以下。',
  blockIndex: 1,
  blockCount: 6,
  pinnedDraftVersion: 17,
})

const chipsWithTodo = visibleChips({ todoChip: true })

function onPick(text) {
  pickedCount.value += 1
  draftText.value = text
}

function onSend() {
  if (!draftText.value.trim()) return
  sentCount.value += 1
}

const steps = [
  {
    call_id: 'call_1',
    name: 'read_document',
    args_preview: '{"mode":"range","block_start":1,"block_end":1}',
    ok: true,
    summary: '第 2 段 61 字：我们预计在第三季度…',
    latency_ms: 18,
  },
  {
    call_id: 'call_2',
    name: 'search_knowledge',
    args_preview: '{"query":"获客成本 内容投放"}',
    ok: true,
    summary: '命中 3 条切片：Q2 复盘 / 内容排期 / 渠道预算',
    data: { hits: [{}, {}, {}] },
    latency_ms: 42,
  },
  {
    call_id: 'call_3',
    name: 'update_document',
    args_preview: '{"mode":"range","range":{"start":1240,"end":1386}}',
    ok: false,
    summary: 'range 与 block_index 不一致，请重新读取段落',
    error: 'range mismatch: block_index=1 expects 1180-1241, got 1240-1386',
    latency_ms: 9,
  },
  {
    call_id: 'call_4',
    name: 'read_note',
    args_preview: '{"note_id":"n_77"}',
    ok: true,
    summary: '读笔记《Q2 获客复盘》1200 字',
    latency_ms: 6,
  },
  {
    call_id: 'call_5',
    name: 'create_todo',
    args_preview: '{"items":[{"title":"内容产能补到每周 8 篇"}]}',
    ok: true,
    summary: '创建 2 条待办',
    data: { count: 2 },
    latency_ms: 31,
  },
]

const artifactItems = [
  { id: 'note_1', title: 'Q3 获客方案（压缩版）', hint: '笔记 · 620 字 · 刚创建' },
  { id: 'note_2', title: '内容产能风险备忘', hint: '笔记 · 340 字' },
]

const todoItems = [
  { id: 'todo_1', title: '内容团队 7 月前补到 6 人', hint: '截止 2026-07-01' },
  { id: 'todo_2', title: '每周长文产能提到 8 篇', hint: '截止 2026-07-15' },
]

const messages = ref([
  { id: 'm1', role: 'user', text: '开头那段太啰嗦了，帮我压一压', cards: [] },
  {
    id: 'm2',
    role: 'agent',
    text: '我把第 2 段和第 4 段各压了一版：删掉重复修饰、把「主要通过…三条路径实现」改成短句，事实和数字都没动。其余 4 段保持原样。',
    cards: [
      { kind: 'tool', call_id: 'trace_1', steps },
      { kind: 'artifact', call_id: 'art_1', artifactKind: 'note', items: artifactItems },
    ],
  },
  {
    id: 'm3',
    role: 'agent',
    text: '顺带把结论拆成了待办，你看下这两条是不是你要的动作。'.repeat(12),
    cards: [{ kind: 'artifact', call_id: 'art_2', artifactKind: 'todo', items: todoItems }],
  },
])

const expanded = ref({})

function toggleExpanded(message) {
  expanded.value = { ...expanded.value, [message.id]: !expanded.value[message.id] }
}

function onOpenCard(card) {
  lastOpen.value = `open-card → ${card.kind} · ${card.call_id}`
}

function onOpenArtifact(item) {
  lastOpen.value = `ArtifactCard open → ${item.id} · ${item.title}`
}
</script>

<template>
  <div class="pv">
    <header class="pv-head">
      <h1>T12 / T13 组件预览（临时页，验收后删除）</h1>
      <p>diff 数据由后端 <code>build_diff()</code> 真实产出；mock 仅用于喂 props。</p>
    </header>

    <div class="pv-grid">
      <section class="pv-col">
        <h2>1 · DiffOverlay（差异视图，真实 mock：+{{ stats.added_chars }} / −{{ stats.removed_chars }} 字）</h2>
        <div class="pv-stage" id="stage-blocks">
          <div class="pv-fake-editor">
            <p>获客方案（Q3 草稿）</p>
            <p>我们预计在第三季度把获客成本压到 40 元以下……</p>
            <p>渠道结构上，内容投放占比从 35% 提到 50%……</p>
          </div>
          <DiffOverlay
            :open="true"
            :blocks="blocks"
            :stats="stats"
            :mode="mode"
            :stale="false"
            @confirm="lastOpen = 'confirm'"
            @reject="lastOpen = 'reject'"
            @regenerate="lastOpen = 'regenerate'"
            @close="lastOpen = 'close'"
          />
        </div>

        <h2>2 · DiffOverlay（stale：确认禁用 + 文案变更）</h2>
        <div class="pv-stage" id="stage-stale">
          <DiffOverlay
            :open="staleOpen"
            :blocks="blocks"
            :stats="stats"
            :mode="mode"
            :stale="true"
            @confirm="lastOpen = 'confirm'"
            @reject="lastOpen = 'reject'"
            @regenerate="lastOpen = 'regenerate'"
            @close="staleOpen = false"
          />
        </div>

        <h2>3 · DiffOverlay（全文视图：changed_blocks = {{ diffMockFull.stats.changed_blocks }} &gt; 8）</h2>
        <div class="pv-stage is-tall" id="stage-full">
          <DiffOverlay
            :open="fullOpen"
            :blocks="diffMockFull.blocks"
            :stats="diffMockFull.stats"
            :mode="diffMockFull.mode"
            :stale="false"
            @close="fullOpen = false"
          />
        </div>
      </section>

      <section class="pv-col is-panel">
        <h2>4 · 会话流（AgentMessage + 插槽卡片）</h2>
        <div class="pv-panel" id="stage-thread">
          <AgentMessage
            v-for="message in messages"
            :key="message.id"
            :message="message"
            :expanded="Boolean(expanded[message.id])"
            @toggle="toggleExpanded"
            @open-card="onOpenCard"
          >
            <template #card="{ card }">
              <ToolTrace v-if="card.kind === 'tool'" :steps="card.steps" />
              <ArtifactCard
                v-else-if="card.kind === 'artifact'"
                :kind="card.artifactKind"
                :items="card.items"
                @open="onOpenArtifact"
              />
            </template>
          </AgentMessage>
        </div>

        <h2>5 · 折叠态轨迹条（defaultOpen = false）</h2>
        <div class="pv-panel" id="stage-trace-collapsed">
          <ToolTrace :steps="steps" :default-open="false" />
        </div>

        <h2>6 · PromptChips（有选区 · 含第 5 个 chip）</h2>
        <div class="pv-panel" id="stage-chips">
          <PromptChips :selection="selection" :chips="chipsWithTodo" @pick="onPick" />
          <PromptChips :selection="null" @pick="onPick" />
          <textarea v-model="draftText" class="pv-textarea" rows="5" placeholder="点 chip 只填入这里"></textarea>
          <div class="pv-counts">
            <span id="pick-count">pick 次数：{{ pickedCount }}</span>
            <span id="send-count">send 次数：{{ sentCount }}</span>
            <button type="button" class="pv-send" @click="onSend">发送</button>
          </div>
        </div>

        <h2>7 · ArtifactCard（三种 kind）</h2>
        <div class="pv-panel" id="stage-artifacts">
          <ArtifactCard kind="note" :items="artifactItems" @open="onOpenArtifact" />
          <ArtifactCard kind="todo" :items="todoItems" @open="onOpenArtifact" />
          <ArtifactCard kind="knowledge_doc" :items="[{ id: 'k1', title: '获客方法论 v2', hint: '资料库 · 42 切片' }]" @open="onOpenArtifact" />
        </div>

        <p class="pv-last" id="last-open">最近一次事件：{{ lastOpen }}</p>
      </section>
    </div>
  </div>
</template>

<style scoped>
.pv {
  min-height: 100vh;
  padding: 20px 24px 60px;
  background: var(--bg);
  color: var(--text);
}

.pv-head h1 {
  margin: 0 0 4px;
  font-size: var(--fs-xl);
}

.pv-head p {
  margin: 0 0 18px;
  color: var(--muted);
  font-size: var(--fs-xs);
}

.pv-grid {
  display: grid;
  grid-template-columns: minmax(520px, 1.25fr) 380px;
  gap: 24px;
  align-items: start;
}

.pv-col h2 {
  margin: 18px 0 8px;
  font-size: var(--fs-xs);
  font-weight: 600;
  letter-spacing: 0.06em;
  color: var(--faint);
  text-transform: uppercase;
}

.pv-col h2:first-child {
  margin-top: 0;
}

.pv-stage {
  position: relative;
  height: 430px;
  border: 1px solid var(--border-soft);
  border-radius: var(--r-lg);
  overflow: hidden;
  background: var(--bg);
}

.pv-stage.is-tall {
  height: 560px;
}

.pv-fake-editor {
  padding: 18px 20px;
  color: var(--faint);
  font-size: var(--fs-sm);
  line-height: 2;
}

.pv-fake-editor p {
  margin: 0 0 10px;
}

.pv-panel {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px;
  border: 1px solid var(--border-soft);
  border-radius: var(--r-lg);
  background: var(--panel);
}

.pv-textarea {
  width: 100%;
  resize: vertical;
  padding: 8px;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--input);
  color: var(--text);
  font-size: var(--fs-xs);
  line-height: 1.6;
}

.pv-counts {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: var(--fs-2xs);
  color: var(--muted);
}

.pv-send {
  margin-left: auto;
  height: 24px;
  padding: 0 12px;
  border-radius: var(--r-sm);
  background: var(--accent);
  color: #04140f;
  font-size: var(--fs-2xs);
  font-weight: 600;
}

.pv-last {
  margin: 12px 0 0;
  font-size: var(--fs-2xs);
  color: var(--accent);
}
</style>
