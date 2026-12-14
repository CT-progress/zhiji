<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import {
  ArrowLeft, Check, Download, FileText, Library, LoaderCircle,
  NotebookPen, PenLine, Plus, RotateCcw, Save, Search,
  Layers, Play,
  Trash2, X,
} from 'lucide-vue-next'
import { api } from '../lib/api.js'
import AppSelect from '../components/AppSelect.vue'
import { useSplit } from '../lib/useSplit.js'
import { useUiStore } from '../stores/ui.js'
import AgentPanel from './docs/AgentPanel.vue'
import DiffOverlay from './docs/DiffOverlay.vue'
import { useAgentUndo } from './docs/useAgentUndo.js'
import { useDocSelection } from './docs/useDocSelection.js'

const ui = useUiStore()

const {
  style: splitStyle,
  startDrag: startSplitDrag,
  reset: resetSplit,
  nudge: nudgeSplit,
} = useSplit('docs', { left: 248, right: 320, minLeft: 190, maxLeft: 360, minRight: 260, maxRight: 480 })
const documents = ref([])
const sources = ref([])
const stats = ref({ documents: 0, characters: 0, updated_today: 0, sources: 0 })
const loading = ref(true)
const documentLoading = ref(false)
const selectedId = ref(null)
const activeDoc = ref(null)
const searchQuery = ref('')
const searchInput = ref(null)
const titleInput = ref(null)
const contentInput = ref(null)
const mobilePane = ref('library')
const dirty = ref(false)
const saving = ref(false)
const lastSavedAt = ref(null)
const deleteArmed = ref(false)
const replaceWholeArmed = ref(false)
const deleteArmedTimer = ref(null)
const replaceWholeTimer = ref(null)

const draft = reactive({ title: '', content: '', format: 'markdown' })
const selection = reactive({ start: 0, end: 0, text: '' })
const createOpen = ref(false)
const createType = ref('blank')
const createTitle = ref('')
const createSourceId = ref(null)
const createSearch = ref('')
const creating = ref(false)
const sourcesLoading = ref(false)
const sourcesLoaded = ref(false)
const exportFormat = ref('markdown')
const exportMenuOpen = ref(false)
const converting = ref(false)
const convertFormat = ref('html')
const batchOpen = ref(false)
const batchSelected = ref([])
const batchFormatOptions = [
  { value: 'markdown', label: 'Markdown', hint: '保留结构，便于再编辑' },
  { value: 'html', label: 'HTML', hint: '可直接在浏览器打开' },
  { value: 'text', label: '纯文本', hint: '去掉所有格式' },
]
const batchFormat = ref('html')
const batchSubmitting = ref(false)
const batchId = ref(null)
const batchTasks = ref([])
const batchSummary = ref(null)
const batchPolling = ref(null)
const batchError = ref('')

/**
 * 正文版本号（替代原 `editVersion`，设计 §7.5）。
 * 每次正文变更 +1（用户键入、粘贴、agent 应用都算），随 run 请求发给后端，
 * 并与 `diff_proposal.base_draft_version` 比对判断提案是否过期。
 */
const draftVersion = ref(0)
/** 单槽位撤销（设计 §7.4） */
const undo = useAgentUndo()
/** 钉住的选区（跨多轮存活，设计 §7.6） */
const {
  pin: pinSelectionAt,
  clear: clearPinnedSelection,
  reset: resetDocSelection,
  current: currentSelection,
  remap: remapSelectionOnApply,
} = useDocSelection()
/** 传给面板的选区：优先钉住的，其次瞬时选区兜底（「选完立刻发」的场景） */
const panelSelection = computed(() => currentSelection(draft.content, selection))
/** Agent 面板引用（对比层的确认 / 拒绝 / 重新生成要转发给它） */
const agentPanel = ref(null)
/** 对比层是否打开 */
const overlayOpen = ref(false)
/** 对比层正在展示的提案 */
const overlayProposal = ref(null)
/** 最近一次应用给正文的提案（`applyContent` 里重映射选区要用） */
let lastAppliedProposal = null

/** 撤销条要传给面板的状态 */
const undoState = computed(() => ({
  canUndo: undo.canUndo(selectedId.value),
  remainingMs: undo.remainingMs.value,
}))

let saveTimer = null
let savePromise = null
let loadVersion = 0

const filteredDocuments = computed(() => {
  const query = searchQuery.value.trim().toLowerCase()
  if (!query) return documents.value
  return documents.value.filter((entry) =>
    [entry.title, entry.excerpt, entry.source_type].some((value) =>
      String(value || '').toLowerCase().includes(query),
    ),
  )
})

const filteredSources = computed(() => {
  const query = createSearch.value.trim().toLowerCase()
  const pool = sources.value.filter((source) =>
    createType.value === 'blank' || source.type === createType.value,
  )
  if (!query) return pool
  return pool.filter((source) =>
    [source.title, source.excerpt, source.label].some((value) =>
      String(value || '').toLowerCase().includes(query),
    ),
  )
})

const selectedSummary = computed(
  () => documents.value.find((entry) => entry.id === selectedId.value) || null,
)
const selectedNumber = computed(() => {
  const index = documents.value.findIndex((entry) => entry.id === selectedId.value)
  return String(Math.max(1, index + 1)).padStart(2, '0')
})
const characterCount = computed(() => Array.from(draft.content || '').length)
const lineCount = computed(() => (draft.content ? draft.content.split('\n').length : 1))
const pageCount = computed(() => Math.max(1, Math.ceil(characterCount.value / 1200)))
const saveState = computed(() => {
  if (saving.value) return { text: '正在写入档案', cls: 'saving' }
  if (dirty.value) return { text: '有未保存修改', cls: 'dirty' }
  if (activeDoc.value) return { text: '已保存到本地', cls: 'saved' }
  return { text: '等待编辑', cls: 'idle' }
})
const activeSourceLabel = computed(() => {
  const sourceType = activeDoc.value?.source_type
  if (sourceType === 'note') return '取自笔记'
  if (sourceType === 'knowledge') return '取自知识库'
  return '独立文档'
})

function formatNumber(value) {
  return new Intl.NumberFormat('zh-CN').format(Number(value || 0))
}

function updatedLabel(value) {
  if (!value) return '尚未保存'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '刚刚更新'
  const now = new Date()
  if (date.toDateString() === now.toDateString()) {
    return `今天 ${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
  }
  return `${date.getMonth() + 1}月${date.getDate()}日 ${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

function docNumber(entry) {
  const index = documents.value.findIndex((item) => item.id === entry.id)
  return String(Math.max(1, index + 1)).padStart(2, '0')
}

function sourceMark(entry) {
  if (entry.source_type === 'note') return 'NOTE'
  if (entry.source_type === 'knowledge') return 'KB'
  return 'DRAFT'
}

function summaryFromDoc(doc) {
  const { content, ...summary } = doc
  return summary
}

function replaceSummary(doc) {
  const summary = summaryFromDoc(doc)
  const index = documents.value.findIndex((entry) => entry.id === doc.id)
  if (index >= 0) documents.value[index] = summary
  else documents.value.unshift(summary)
  documents.value.sort((a, b) =>
    String(b.updated_at || '').localeCompare(String(a.updated_at || '')),
  )
}

function applyDocument(doc) {
  activeDoc.value = doc
  selectedId.value = doc.id
  Object.assign(draft, {
    title: doc.title || '',
    content: doc.content || '',
    format: doc.format || 'markdown',
  })
  dirty.value = false
  lastSavedAt.value = doc.updated_at || null
  // 切文档：连「用户点过 ×」的意图一起复位，否则新文档里第一次选择会被吞掉
  resetDocSelection()
  selection.start = 0
  selection.end = 0
  selection.text = ''
  draftVersion.value += 1
  clearDeleteArm()
  clearReplaceWholeArm()
  nextTick(() => {
    resizeEditor()
    captureSelection()
  })
}

function resetEditor() {
  activeDoc.value = null
  selectedId.value = null
  Object.assign(draft, { title: '', content: '', format: 'markdown' })
  dirty.value = false
  lastSavedAt.value = null
  resetDocSelection()
}

async function refreshStats() {
  try {
    const data = await api('/api/docs/stats')
    stats.value = data.stats || stats.value
  } catch {
    // 首页与工作区均可独立工作，统计刷新失败不阻断编辑。
  }
}

async function loadAll() {
  loading.value = true
  try {
    const [listData, statsData] = await Promise.all([
      api('/api/docs'),
      api('/api/docs/stats'),
    ])
    documents.value = listData.documents || []
    stats.value = statsData.stats || stats.value
    const first = documents.value[0]
    if (first) await openDocument(first, { force: true, openMobile: false })
    mobilePane.value = 'library'
  } catch (error) {
    ui.showToast('载入文档失败：' + error.message)
  } finally {
    loading.value = false
  }
}

async function openDocument(entry, { force = false, openMobile = true } = {}) {
  if (!entry) return
  if (!force && selectedId.value === entry.id) {
    if (openMobile) mobilePane.value = 'editor'
    return
  }
  if (!(await flushSave())) return
  const token = ++loadVersion
  documentLoading.value = true
  try {
    const data = await api(`/api/docs/${encodeURIComponent(entry.id)}`)
    if (token !== loadVersion) return
    applyDocument(data.document)
    if (openMobile) mobilePane.value = 'editor'
  } catch (error) {
    ui.showToast('打开文档失败：' + error.message)
  } finally {
    if (token === loadVersion) documentLoading.value = false
  }
}

function queueSave() {
  if (saveTimer) clearTimeout(saveTimer)
  saveTimer = setTimeout(() => {
    saveTimer = null
    saveCurrent({ silent: true })
  }, 700)
}

function markDirty() {
  if (!selectedId.value) return
  dirty.value = true
  draftVersion.value += 1
  clearDeleteArm()
  queueSave()
}

async function saveCurrent({ silent = false, keepalive = false } = {}) {
  if (!selectedId.value || !dirty.value) return true
  if (savePromise) {
    await savePromise
    if (dirty.value) return saveCurrent({ silent, keepalive })
    return true
  }
  if (saveTimer) {
    clearTimeout(saveTimer)
    saveTimer = null
  }

  const docId = selectedId.value
  const version = draftVersion.value
  const payload = {
    title: draft.title.trim() || '无标题文档',
    content: draft.content,
    format: draft.format,
  }
  saving.value = true
  savePromise = (async () => {
    try {
      const data = await api(`/api/docs/${encodeURIComponent(docId)}`, {
        method: 'PUT',
        body: JSON.stringify(payload),
        keepalive,
      })
      replaceSummary(data.document)
      if (selectedId.value === docId) {
        activeDoc.value = data.document
        lastSavedAt.value = data.document.updated_at
        if (version === draftVersion.value) {
          dirty.value = false
          draft.title = data.document.title || ''
          if (!silent) ui.showToast('文档已保存')
        }
        refreshStats()
      }
      return true
    } catch (error) {
      ui.showToast('保存失败：' + error.message)
      return false
    } finally {
      saving.value = false
      savePromise = null
      if (dirty.value && selectedId.value === docId) queueSave()
    }
  })()
  return savePromise
}

async function flushSave() {
  if (saveTimer) {
    clearTimeout(saveTimer)
    saveTimer = null
  }
  if (savePromise) await savePromise
  for (let attempt = 0; attempt < 3 && dirty.value; attempt += 1) {
    await saveCurrent({ silent: true })
  }
  return !dirty.value
}
function resizeEditor() {
  const element = contentInput.value
  if (!element) return
  element.style.height = 'auto'
  element.style.height = `${Math.max(440, element.scrollHeight)}px`
}

function captureSelection() {
  const element = contentInput.value
  if (!element) return
  selection.start = element.selectionStart || 0
  selection.end = element.selectionEnd || 0
  selection.text = draft.content.slice(selection.start, selection.end)
}

/**
 * 编辑器 mouseup / keyup 时钉住选区（设计 §7.6）。
 *
 * 瞬时选区只在「选完立刻发」时有用——用户点进输入框后 textarea 的
 * `selectionStart` 就归零了，多轮对话必须靠 `pinned`。
 *
 * @returns {void}
 */
function pinCurrentSelection() {
  captureSelection()
  if (selection.end <= selection.start) return
  pinSelectionAt(selection.start, selection.end, draft.content, {
    draftVersion: draftVersion.value,
  })
}

/**
 * 彻底清除选区：钉住的那份 + 瞬时的那份 + 编辑器里的高亮。
 *
 * 只清 `pinned` 不够——textarea 里还留着高亮，下一次 blur/keyup 会把瞬时选区
 * 重新兜底上来，用户会觉得「点 × 没生效」。所以这里做三件事：
 *
 * 1. `clearPinnedSelection()` 把 `useDocSelection` 的 `dismissed` 置为 true
 *    （`current()` 从此不再回退瞬时选区，即使编辑器里文字仍是选中的）；
 * 2. 清空宿主持有的瞬时选区快照；
 * 3. 把 textarea 的原生选区折叠成光标，视觉上的高亮一并消失。
 *
 * @returns {void}
 */
function clearSelectionEverywhere() {
  clearPinnedSelection()
  selection.start = 0
  selection.end = 0
  selection.text = ''
  const element = contentInput.value
  if (element && typeof element.setSelectionRange === 'function') {
    const caret = Number(element.selectionEnd) || 0
    element.setSelectionRange(caret, caret)
  }
}

function focusEditor(position) {
  nextTick(() => {
    const element = contentInput.value
    if (!element) return
    element.focus()
    // 传 null / undefined 表示「只聚焦、不动光标」（例如撤销回滚后保持原位置）
    if (position !== null && position !== undefined) {
      const caret = Math.max(0, Math.min(Number(position) || 0, draft.content.length))
      element.setSelectionRange(caret, caret)
    }
    captureSelection()
    resizeEditor()
  })
}

/**
 * 覆盖正文。
 *
 * `fromAgent` 为 true 时走 Agent 应用的专用顺序（**顺序错了下一轮会带旧坐标**）：
 * 「记录撤销快照 → 覆盖正文 → 重映射选区 → `draftVersion` 自增」。
 *
 * @param {string} nextContent 新正文
 * @param {number|null} caret 光标位置
 * @param {{fromAgent?: boolean}} [options] 选项
 * @returns {void}
 */
function applyContent(nextContent, caret, { fromAgent = false } = {}) {
  const before = draft.content
  let nextCaret = caret
  if (fromAgent) {
    undo.capture({ docId: selectedId.value, before, after: nextContent })
    draft.content = nextContent
    const applied = lastAppliedProposal
    if (applied) {
      const remapped = remapSelectionOnApply(applied.blocks, before, nextContent, applied.mode)
      if (remapped) nextCaret = remapped.end
      else ui.showToast('文档已大幅改动，选区已清除')
    } else {
      clearPinnedSelection()
    }
    markDirty()
  } else {
    draft.content = nextContent
    markDirty()
  }
  nextTick(() => {
    resizeEditor()
    focusEditor(nextCaret)
  })
}

function clearDeleteArm() {
  if (deleteArmedTimer.value) clearTimeout(deleteArmedTimer.value)
  deleteArmedTimer.value = null
  deleteArmed.value = false
}

function clearReplaceWholeArm() {
  if (replaceWholeTimer.value) clearTimeout(replaceWholeTimer.value)
  if (batchPolling.value) clearInterval(batchPolling.value)
  replaceWholeTimer.value = null
  replaceWholeArmed.value = false
}

async function removeCurrentDocument() {
  if (!selectedId.value) return
  if (!deleteArmed.value) {
    deleteArmed.value = true
    deleteArmedTimer.value = setTimeout(clearDeleteArm, 3200)
    return
  }
  if (!(await flushSave())) return
  const docId = selectedId.value
  try {
    await api(`/api/docs/${encodeURIComponent(docId)}`, { method: 'DELETE' })
    documents.value = documents.value.filter((entry) => entry.id !== docId)
    clearDeleteArm()
    resetEditor()
    const next = documents.value[0]
    if (next) await openDocument(next, { force: true, openMobile: false })
    mobilePane.value = 'library'
    await refreshStats()
    ui.showToast('文档已删除')
  } catch (error) {
    ui.showToast('删除失败：' + error.message)
  }
}

async function exportCurrentDocument() {
  if (!selectedId.value) return
  if (!(await flushSave())) return
  const format = exportFormat.value || 'markdown'
  const anchor = window.document.createElement('a')
  anchor.href = `/api/docs/${encodeURIComponent(selectedId.value)}/export?target_format=${encodeURIComponent(format)}`
  anchor.download = ''
  window.document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  const label = { markdown: 'Markdown', text: '纯文本', html: 'HTML' }[format] || 'Markdown'
  ui.showToast(`已导出 ${label}`)
}

function toggleExportMenu() {
  exportMenuOpen.value = !exportMenuOpen.value
}

function chooseExportFormat(format) {
  exportFormat.value = format
  exportMenuOpen.value = false
  exportCurrentDocument()
}

async function convertCurrentDocument() {
  if (!selectedId.value) return
  if (!(await flushSave())) return
  converting.value = true
  try {
    const data = await api(`/api/docs/${encodeURIComponent(selectedId.value)}/convert`, {
      method: 'POST',
      body: JSON.stringify({ target_format: convertFormat.value }),
    })
    ui.showToast('转换任务已提交')
    if (data.batch_id) {
      batchId.value = data.batch_id
      batchOpen.value = true
      await pollBatch(data.batch_id)
    }
  } catch (err) {
    ui.showToast('转换失败：' + err.message)
  } finally {
    converting.value = false
  }
}

function toggleBatchSelection(docId) {
  const index = batchSelected.value.indexOf(docId)
  if (index >= 0) batchSelected.value.splice(index, 1)
  else batchSelected.value.push(docId)
}

async function submitBatch() {
  if (!batchSelected.value.length) {
    ui.showToast('请至少选择一篇文档')
    return
  }
  batchSubmitting.value = true
  batchError.value = ''
  try {
    const data = await api('/api/docs/batch', {
      method: 'POST',
      body: JSON.stringify({ doc_ids: batchSelected.value, action: 'convert', target_format: batchFormat.value }),
    })
    batchId.value = data.batch_id
    batchTasks.value = data.tasks || []
    batchSummary.value = data.summary || null
    ui.showToast(`已提交 ${(data.tasks || []).length} 篇文档的批处理`)
    await pollBatch(data.batch_id)
  } catch (err) {
    batchError.value = err.message
    ui.showToast('批处理提交失败：' + err.message)
  } finally {
    batchSubmitting.value = false
  }
}

async function pollBatch(id) {
  if (batchPolling.value) clearInterval(batchPolling.value)
  const tick = async () => {
    try {
      const data = await api(`/api/docs/batches/${encodeURIComponent(id)}`)
      batchTasks.value = data.tasks || []
      batchSummary.value = data.summary || null
      const running = batchSummary.value && (batchSummary.value.pending > 0 || batchSummary.value.running > 0)
      if (!running && batchSummary.value) {
        if (batchPolling.value) { clearInterval(batchPolling.value); batchPolling.value = null }
      }
    } catch {
      if (batchPolling.value) { clearInterval(batchPolling.value); batchPolling.value = null }
    }
  }
  batchPolling.value = setInterval(tick, 1500)
  tick()
}

async function retryBatch() {
  if (!batchId.value) return
  try {
    await api(`/api/docs/batches/${encodeURIComponent(batchId.value)}/run`, { method: 'POST' })
    ui.showToast('已重新调度失败任务')
    await pollBatch(batchId.value)
  } catch (err) {
    ui.showToast('重试失败：' + err.message)
  }
}

async function deleteBatchArtifacts() {
  if (!batchId.value) return
  try {
    const data = await api(`/api/docs/batches/${encodeURIComponent(batchId.value)}/artifacts`, { method: 'DELETE' })
    ui.showToast(`已删除 ${data.count || 0} 个转换产物`)
    await loadDocuments()
  } catch (err) {
    ui.showToast('删除产物失败：' + err.message)
  }
}

async function loadSources() {
  if (sourcesLoaded.value || sourcesLoading.value) return
  sourcesLoading.value = true
  try {
    const data = await api('/api/docs/sources')
    sources.value = data.sources || []
    sourcesLoaded.value = true
  } catch (error) {
    ui.showToast('载入素材失败：' + error.message)
  } finally {
    sourcesLoading.value = false
  }
}

async function openCreate(type = 'blank') {
  if (!(await flushSave())) return
  createType.value = type
  createTitle.value = ''
  createSourceId.value = null
  createSearch.value = ''
  createOpen.value = true
  if (type !== 'blank') loadSources()
}

function setCreateType(type) {
  createType.value = type
  createSourceId.value = null
  createSearch.value = ''
  if (type !== 'blank') loadSources()
}

function chooseSource(source) {
  createSourceId.value = source.id
  if (!createTitle.value.trim()) createTitle.value = source.title || ''
}

async function createDocument() {
  if (creating.value) return
  if (createType.value !== 'blank' && !createSourceId.value) {
    ui.showToast('请选择一份素材')
    return
  }
  creating.value = true
  try {
    const payload = {
      title: createTitle.value.trim() || undefined,
      format: 'markdown',
      source_type: createType.value,
      source_id: createType.value === 'blank' ? null : createSourceId.value,
    }
    const data = await api('/api/docs', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
    replaceSummary(data.document)
    selectedId.value = data.document.id
    applyDocument(data.document)
    createOpen.value = false
    mobilePane.value = 'editor'
    await refreshStats()
    await nextTick()
    titleInput.value?.focus()
    titleInput.value?.select()
    ui.showToast(createType.value === 'blank' ? '已新建空白文档' : '素材已进入写作台')
  } catch (error) {
    ui.showToast('新建失败：' + error.message)
  } finally {
    creating.value = false
  }
}

/**
 * 把 Agent 写回后的正文拉回来并落进编辑器。
 *
 * 为什么重新 `GET` 而不是本地套用 diff：`new_content` 可能上百 KB，塞进 SSE 会撑爆
 * 事件帧；`GET /api/docs/{id}` 是既有契约，也是唯一真相源（设计 §5.2）。
 *
 * @param {object} proposal 刚被确认的提案
 * @returns {Promise<void>}
 */
async function onAgentApplyDiff(proposal) {
  if (!selectedId.value) return
  const docId = selectedId.value
  try {
    const data = await api(`/api/docs/${encodeURIComponent(docId)}`)
    if (selectedId.value !== docId) return
    const doc = data.document || {}
    const nextContent = typeof doc.content === 'string' ? doc.content : ''
    if (nextContent === draft.content) {
      ui.showToast('没有检测到正文变化，修改可能没有写入')
      return
    }
    lastAppliedProposal = proposal || null
    applyContent(nextContent, null, { fromAgent: true })
    replaceSummary(doc)
    activeDoc.value = doc
    lastSavedAt.value = doc.updated_at || lastSavedAt.value
    dirty.value = false
    ui.showToast('已应用 AI 修改，10 秒内可撤销')
  } catch (error) {
    ui.showToast('读取正文失败：' + error.message)
  } finally {
    lastAppliedProposal = null
  }
}

/**
 * 撤销条：回到应用前的正文。
 *
 * 用户在中间手改过（`draft.content !== snapshot.after`）时二次确认，
 * 确认后**连手动修改一起丢弃**（设计 §7.4 / §13-4）。
 *
 * @returns {void}
 */
function onAgentUndo() {
  const snapshot = undo.peek()
  if (!snapshot) return
  if (draft.content !== snapshot.after) {
    const confirmed = window.confirm('正文已被手动修改，撤销会一并丢弃这些修改。确定撤销？')
    if (!confirmed) return
  }
  const taken = undo.take()
  if (!taken) return
  clearSelectionEverywhere()
  applyContent(taken.before, null)
  ui.showToast('已撤销 AI 修改')
}

/**
 * 打开覆盖编辑区的对比层。
 *
 * @param {object} proposal 提案
 * @returns {void}
 */
function openDiffOverlay(proposal) {
  if (!proposal) return
  overlayProposal.value = proposal
  overlayOpen.value = true
}

/**
 * 对比层：确认应用。真正的 `/decision` 请求在面板里发，写完再回传 `apply-diff`。
 *
 * @returns {Promise<void>}
 */
async function onOverlayConfirm() {
  overlayOpen.value = false
  if (agentPanel.value) await agentPanel.value.confirmApply()
}

/**
 * 对比层：拒绝。让 agent 追问方向，不自动重试同一个改法（设计 §5.3）。
 *
 * @returns {Promise<void>}
 */
async function onOverlayReject() {
  overlayOpen.value = false
  if (agentPanel.value) await agentPanel.value.rejectApply()
}

/**
 * 对比层：重新生成。
 *
 * @returns {Promise<void>}
 */
async function onOverlayRegenerate() {
  overlayOpen.value = false
  if (agentPanel.value) await agentPanel.value.regenerate()
}

/**
 * 对比层是否过期：提案的 base 版本 ≠ 当前正文版本（设计 §7.5）。
 * 比对只在前端做——后端不知道用户此刻的编辑器状态。
 */
const overlayStale = computed(() => {
  const proposal = overlayProposal.value
  if (!proposal) return false
  return (Number(proposal.base_draft_version) || 0) !== draftVersion.value
})

/**
 * 产物卡点击：M1 只提示不跳转，保持其它工作区零改动。
 *
 * @param {{kind: string, id: string}} payload 产物
 * @returns {void}
 */
function onAgentOpenArtifact(payload = {}) {
  const labels = { note: '笔记', todo: '待办', knowledge: '知识库资料' }
  const label = labels[payload.kind] || '产物'
  ui.showToast(payload.id ? `已生成${label}，可去对应工作区查看` : `已生成${label}`)
}

/**
 * 拒绝提案后的提示（agent 会追问方向，不自动重试，设计 §5.3）。
 *
 * @returns {void}
 */
function onAgentRejectDiff() {
  ui.showToast('已拒绝这次修改，可以告诉我换个方向')
}

/**
 * 重新生成提案后的提示。
 *
 * @returns {void}
 */
function onAgentRegenerate() {
  ui.showToast('已基于当前正文重新生成')
}

// 切文档：选区钉住、撤销槽位、对比层全部作废（设计 §7.4 / §7.6）
watch(selectedId, () => {
  clearPinnedSelection()
  undo.clear()
  overlayOpen.value = false
  overlayProposal.value = null
})

function isTypingTarget(target) {
  return target instanceof HTMLElement &&
    (target.matches('input, textarea, select') || target.isContentEditable)
}

function onKeydown(event) {
  if (createOpen.value && event.key === 'Escape') {
    event.preventDefault()
    event.stopImmediatePropagation()
    createOpen.value = false
    return
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    saveCurrent()
    return
  }
  // Ctrl+Enter 由 AgentPanel 自己处理（它知道输入框有没有内容），这里不再拦截
  if (event.altKey && ['1', '2', '3'].includes(event.key)) {
    event.preventDefault()
    mobilePane.value = ['library', 'editor', 'panel'][Number(event.key) - 1]
    return
  }
  if (event.key === '/' && !isTypingTarget(event.target)) {
    event.preventDefault()
    mobilePane.value = 'library'
    nextTick(() => searchInput.value?.focus())
  }
}

function onBeforeUnload() {
  if (dirty.value && selectedId.value) saveCurrent({ silent: true, keepalive: true })
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown, true)
  window.addEventListener('beforeunload', onBeforeUnload)
  loadAll()
})

onBeforeUnmount(() => {
  if (saveTimer) clearTimeout(saveTimer)
  if (deleteArmedTimer.value) clearTimeout(deleteArmedTimer.value)
  if (replaceWholeTimer.value) clearTimeout(replaceWholeTimer.value)
  window.removeEventListener('keydown', onKeydown, true)
  window.removeEventListener('beforeunload', onBeforeUnload)
  if (dirty.value && selectedId.value) saveCurrent({ silent: true, keepalive: true })
})
</script>
<template>
  <div class="docs-ws" :data-pane="mobilePane">
    <header class="docs-topbar">
      <button class="docs-back" type="button" aria-label="返回首页" @click="ui.goHome()">
        <ArrowLeft :size="17" />
      </button>
      <div class="docs-title-group">
        <span class="docs-eyebrow">WORKSPACE 04 / WRITING DESK</span>
        <h1>{{ activeDoc?.title || '文档助手' }}</h1>
      </div>
      <div class="docs-top-metrics" aria-label="文档统计">
        <span><b>{{ stats.documents }}</b> 文档</span>
        <span><b>{{ formatNumber(stats.characters) }}</b> 字符</span>
        <span><b>{{ stats.updated_today }}</b> 今日更新</span>
      </div>
      <div class="docs-top-actions">
        <span class="docs-save-state" :class="saveState.cls"><i></i>{{ saveState.text }}</span>
        <button class="docs-icon-btn" type="button" title="保存 (Ctrl+S)" :disabled="!activeDoc || saving" @click="saveCurrent()">
          <Save :size="16" />
        </button>
        <div class="docs-export-wrap">
          <button class="docs-icon-btn" type="button" title="导出文档" :disabled="!activeDoc" @click="toggleExportMenu">
            <Download :size="16" />
          </button>
          <div v-if="exportMenuOpen" class="docs-export-menu">
            <button type="button" @click="chooseExportFormat('markdown')">Markdown <small>.md</small></button>
            <button type="button" @click="chooseExportFormat('text')">纯文本 <small>.txt</small></button>
            <button type="button" @click="chooseExportFormat('html')">HTML <small>.html</small></button>
          </div>
        </div>
        <button class="docs-icon-btn" type="button" title="转换文档" :disabled="!activeDoc || converting" @click="convertCurrentDocument">
          <LoaderCircle v-if="converting" class="spin" :size="16" />
          <Layers v-else :size="16" />
        </button>
        <button class="docs-icon-btn" type="button" title="批量转换" @click="batchOpen = !batchOpen">
          <Play :size="16" />
        </button>
        <button class="docs-icon-btn danger" :class="{ armed: deleteArmed }" type="button" :disabled="!activeDoc" :title="deleteArmed ? '再次点击确认删除' : '删除文档'" @click="removeCurrentDocument">
          <Trash2 :size="16" />
          <span v-if="deleteArmed">再次确认</span>
        </button>
      </div>
    </header>

    <nav class="docs-mobile-nav" aria-label="文档工作区页面">
      <button type="button" :class="{ active: mobilePane === 'library' }" @click="mobilePane = 'library'">
        <span>01</span>文档 <small>{{ documents.length }}</small>
      </button>
      <button type="button" :class="{ active: mobilePane === 'editor' }" @click="mobilePane = 'editor'">
        <span>02</span>编辑
      </button>
      <button type="button" :class="{ active: mobilePane === 'panel' }" @click="mobilePane = 'panel'">
        <span>03</span>AI
      </button>
    </nav>

    <div class="docs-body" :style="splitStyle">
      <aside class="docs-register">
        <div class="docs-pane-head">
          <div>
            <span class="docs-kicker">DOCUMENT REGISTER</span>
            <h2>写作目录</h2>
          </div>
          <button class="docs-new-btn" type="button" title="新建文档" @click="openCreate('blank')">
            <Plus :size="16" />
          </button>
        </div>

        <label class="docs-search">
          <Search :size="14" />
          <input ref="searchInput" v-model="searchQuery" type="search" maxlength="120" placeholder="搜索标题或正文摘要" aria-label="搜索文档">
          <kbd>/</kbd>
        </label>

        <div class="docs-register-list">
          <div v-if="loading" class="docs-list-state"><LoaderCircle class="spin" :size="16" />正在打开档案柜</div>
          <button
            v-for="entry in filteredDocuments"
            :key="entry.id"
            class="docs-entry"
            :class="{ active: selectedId === entry.id }"
            type="button"
            @click="openDocument(entry)"
          >
            <span class="docs-entry-number">{{ docNumber(entry) }}</span>
            <span class="docs-entry-body">
              <span class="docs-entry-line">
                <strong>{{ entry.title || '无标题文档' }}</strong>
                <small>{{ sourceMark(entry) }}</small>
              </span>
              <span class="docs-entry-excerpt">{{ entry.excerpt || '空白文档，等待第一句话。' }}</span>
              <span class="docs-entry-meta">
                <span>{{ formatNumber(entry.characters) }} 字</span>
                <span>{{ updatedLabel(entry.updated_at) }}</span>
              </span>
            </span>
          </button>
          <div v-if="!loading && !filteredDocuments.length" class="docs-list-empty">
            <FileText :size="22" />
            <strong>{{ searchQuery ? '没有匹配的文档' : '档案柜还是空的' }}</strong>
            <span>{{ searchQuery ? '换一个关键词，或清空搜索。' : '从空白页或既有素材开始。' }}</span>
            <button v-if="!searchQuery" type="button" @click="openCreate('blank')">建立第一篇文档</button>
          </div>
        </div>

        <div class="docs-register-foot">
          <div class="docs-register-rule"><span>ARCHIVE STATUS</span><i></i></div>
          <dl>
            <div><dt>文档</dt><dd>{{ stats.documents }}</dd></div>
            <div><dt>取材</dt><dd>{{ stats.sources }}</dd></div>
            <div><dt>字符</dt><dd>{{ formatNumber(stats.characters) }}</dd></div>
            <div><dt>今日</dt><dd>{{ stats.updated_today }}</dd></div>
          </dl>
          <div class="docs-source-shortcuts">
            <button type="button" @click="openCreate('note')"><NotebookPen :size="13" />从笔记取材</button>
            <button type="button" @click="openCreate('knowledge')"><Library :size="13" />从知识库取材</button>
          </div>
        </div>
      </aside>

      <aside v-if="batchOpen" class="docs-batch-panel">
        <div class="docs-batch-head">
          <div><span class="docs-kicker">BATCH CONVERT</span><h3>批量转换</h3></div>
          <button class="docs-icon-btn" type="button" @click="batchOpen = false"><X :size="15" /></button>
        </div>
        <div class="docs-batch-controls">
          <label>
            <span>目标格式</span>
            <AppSelect v-model="batchFormat" :options="batchFormatOptions" aria-label="输出格式" />
          </label>
          <div class="docs-batch-select-all">
            <label><input type="checkbox" :checked="batchSelected.length === documents.length && documents.length > 0" @change="batchSelected = batchSelected.length === documents.length ? [] : documents.map((d) => d.id)" /> 全选</label>
            <span>{{ batchSelected.length }}/{{ documents.length }}</span>
          </div>
        </div>
        <div class="docs-batch-list">
          <label v-for="entry in documents" :key="entry.id" class="docs-batch-item">
            <input type="checkbox" :checked="batchSelected.includes(entry.id)" @change="toggleBatchSelection(entry.id)" />
            <span class="docs-batch-title">{{ entry.title || '无标题文档' }}</span>
            <small>{{ formatNumber(entry.characters) }} 字</small>
          </label>
        </div>
        <div v-if="batchError" class="docs-inline-error">{{ batchError }}</div>
        <div v-if="batchSummary" class="docs-batch-summary">
          <span>成功 {{ batchSummary.succeeded }}</span><span>失败 {{ batchSummary.failed }}</span>
          <span>进行中 {{ batchSummary.running }}</span><span>进度 {{ Math.round((batchSummary.progress || 0) * 100) }}%</span>
        </div>
        <div v-if="batchTasks.length" class="docs-batch-tasks">
          <div v-for="task in batchTasks" :key="task.id" class="docs-batch-task">
            <span :class="'docs-task-' + task.status"></span>
            <span>{{ task.status }}</span>
            <small>{{ task.progress ? Math.round(task.progress * 100) + '%' : '' }}</small>
            <small v-if="task.error">{{ task.error }}</small>
          </div>
        </div>
        <div class="docs-batch-actions">
          <button type="button" class="primary" :disabled="batchSubmitting || !batchSelected.length" @click="submitBatch">
            <LoaderCircle v-if="batchSubmitting" class="spin" :size="13" />
            <Play v-else :size="13" />
            {{ batchSubmitting ? '提交中' : '开始转换' }}
          </button>
          <button v-if="batchId" type="button" @click="retryBatch"><RotateCcw :size="13" />重试失败</button>
          <button v-if="batchId" type="button" class="danger" @click="deleteBatchArtifacts"><Trash2 :size="13" />删除产物</button>
        </div>
      </aside>

      <button
        class="split-grip"
        type="button"
        aria-label="拖动调整左栏宽度"
        @pointerdown="startSplitDrag('left', $event)"
        @dblclick="resetSplit()"
        @keydown.left.prevent="nudgeSplit('left', -16)"
        @keydown.right.prevent="nudgeSplit('left', 16)"
      ><span></span></button>

      <main class="docs-editor-pane">
        <div v-if="documentLoading" class="docs-editor-loading">
          <LoaderCircle class="spin" :size="20" />
          <span>正在铺开稿纸</span>
        </div>

        <div v-else-if="activeDoc" class="docs-editor-shell">
          <div class="docs-editor-caption">
            <div>
              <span class="docs-kicker">DRAFT {{ selectedNumber }} / {{ activeSourceLabel }}</span>
              <span class="docs-format-pill">{{ draft.format === 'markdown' ? 'MARKDOWN' : 'PLAIN TEXT' }}</span>
            </div>
            <div class="docs-editor-caption-meta">
              <span>PAGE {{ String(pageCount).padStart(2, '0') }}</span>
              <span>{{ lineCount }} 行</span>
              <span>{{ formatNumber(characterCount) }} 字符</span>
            </div>
          </div>

          <div class="docs-paper-scroll">
            <article class="docs-paper">
              <span class="docs-paper-cut" aria-hidden="true"></span>
              <header class="docs-paper-head">
                <span>ZHIJI / WRITING ARCHIVE</span>
                <span>{{ updatedLabel(lastSavedAt) }}</span>
              </header>

              <input
                ref="titleInput"
                v-model="draft.title"
                class="docs-paper-title"
                type="text"
                maxlength="240"
                placeholder="无标题文档"
                aria-label="文档标题"
                @input="markDirty"
              >

              <div class="docs-paper-meta">
                <span>{{ sourceMark(activeDoc) }} · {{ activeSourceLabel }}</span>
                <span>{{ new Date().getFullYear() }} / LOCAL DRAFT</span>
              </div>

              <textarea
                ref="contentInput"
                v-model="draft.content"
                class="docs-paper-content"
                placeholder="从这里开始写。可以让左侧素材先落下来，也可以直接写下第一句话……"
                spellcheck="false"
                aria-label="文档正文"
                @input="markDirty(); resizeEditor()"
                @select="captureSelection"
                @keyup="pinCurrentSelection"
                @mouseup="pinCurrentSelection"
                @blur="captureSelection"
              ></textarea>

              <footer class="docs-paper-foot">
                <span>ZHIJI WORKBENCH · DOCUMENT {{ selectedNumber }}</span>
                <span>{{ String(pageCount).padStart(2, '0') }}</span>
              </footer>
            </article>
          </div>

          <footer class="docs-editor-status">
            <span class="docs-status-left"><i :class="saveState.cls"></i>{{ saveState.text }}</span>
            <span class="docs-status-spacer"></span>
            <span>Ctrl+S 保存</span>
            <span>Ctrl+Enter 发起 AI</span>
            <span>{{ updatedLabel(lastSavedAt) }}</span>
          </footer>
        </div>

        <div v-else class="docs-editor-empty">
          <div class="docs-empty-sheet" aria-hidden="true">
            <span>01</span>
            <PenLine :size="28" />
            <i></i><i></i><i></i>
          </div>
          <span class="docs-kicker">NO DRAFT SELECTED</span>
          <h2>先铺开一张写作台</h2>
          <p>空白文档适合从零起草；笔记和知识库素材会带着原文直接进入稿纸。</p>
          <div class="docs-empty-actions">
            <button type="button" class="primary" @click="openCreate('blank')"><Plus :size="15" />空白文档</button>
            <button type="button" @click="openCreate('note')"><NotebookPen :size="15" />从笔记取材</button>
            <button type="button" @click="openCreate('knowledge')"><Library :size="15" />从知识库取材</button>
          </div>
        </div>

        <!-- Agent 对比层：position:absolute 覆盖整个编辑区，关闭即卸载，正文一字未动 -->
        <DiffOverlay
          :open="overlayOpen"
          :blocks="overlayProposal ? overlayProposal.blocks : []"
          :stats="overlayProposal ? overlayProposal.stats : {}"
          :mode="overlayProposal ? overlayProposal.mode : 'blocks'"
          :stale="overlayStale"
          @confirm="onOverlayConfirm"
          @reject="onOverlayReject"
          @regenerate="onOverlayRegenerate"
          @close="overlayOpen = false"
        />
      </main>

      <button
        class="split-grip"
        type="button"
        aria-label="拖动调整右栏宽度"
        @pointerdown="startSplitDrag('right', $event)"
        @dblclick="resetSplit()"
        @keydown.left.prevent="nudgeSplit('right', 16)"
        @keydown.right.prevent="nudgeSplit('right', -16)"
      ><span></span></button>

      <AgentPanel
        ref="agentPanel"
        :doc-id="selectedId"
        :doc-title="draft.title"
        :content="draft.content"
        :draft-version="draftVersion"
        :selection="panelSelection"
        :undo-state="undoState"
        @open-diff="openDiffOverlay"
        @clear-selection="clearSelectionEverywhere"
        @apply-diff="onAgentApplyDiff"
        @reject-diff="onAgentRejectDiff"
        @regenerate="onAgentRegenerate"
        @open-artifact="onAgentOpenArtifact"
        @undo="onAgentUndo"
      />
    </div>

    <div v-if="createOpen" class="docs-modal-layer" @click.self="createOpen = false">
      <section class="docs-modal" role="dialog" aria-modal="true" aria-labelledby="docs-create-title">
        <header class="docs-modal-head">
          <div>
            <span class="docs-kicker">NEW WRITING TASK</span>
            <h2 id="docs-create-title">选择写作起点</h2>
          </div>
          <button type="button" aria-label="关闭" @click="createOpen = false"><X :size="17" /></button>
        </header>

        <div class="docs-create-types">
          <button type="button" :class="{ active: createType === 'blank' }" @click="setCreateType('blank')">
            <FileText :size="18" /><strong>空白文档</strong><small>从第一句话开始</small>
          </button>
          <button type="button" :class="{ active: createType === 'note' }" @click="setCreateType('note')">
            <NotebookPen :size="18" /><strong>取自笔记</strong><small>带着已有想法起草</small>
          </button>
          <button type="button" :class="{ active: createType === 'knowledge' }" @click="setCreateType('knowledge')">
            <Library :size="18" /><strong>取自知识库</strong><small>把资料铺进稿纸</small>
          </button>
        </div>

        <label class="docs-create-title">
          <span>文档标题 <small>留空会沿用素材标题</small></span>
          <input v-model="createTitle" type="text" maxlength="240" placeholder="给它一个暂定名字">
        </label>

        <template v-if="createType !== 'blank'">
          <label class="docs-source-search">
            <Search :size="14" />
            <input v-model="createSearch" type="search" maxlength="120" :placeholder="createType === 'note' ? '搜索笔记' : '搜索知识库资料'">
          </label>

          <div class="docs-source-list">
            <button
              v-for="source in filteredSources"
              :key="source.type + source.id"
              type="button"
              :class="{ active: createSourceId === source.id }"
              @click="chooseSource(source)"
            >
              <span class="docs-source-type">{{ source.type === 'note' ? 'NOTE' : 'KB' }}</span>
              <span class="docs-source-copy">
                <strong>{{ source.title || '无标题素材' }}</strong>
                <small>{{ source.excerpt || '空素材' }}</small>
              </span>
              <span class="docs-source-check"><Check v-if="createSourceId === source.id" :size="13" /></span>
            </button>
            <div v-if="sourcesLoading" class="docs-source-state"><LoaderCircle class="spin" :size="15" />正在读取素材索引</div>
            <div v-else-if="!filteredSources.length" class="docs-source-state">
              没有可用{{ createType === 'note' ? '笔记' : '知识库资料' }}，先去对应工作区建立素材。
            </div>
          </div>
        </template>

        <footer class="docs-modal-foot">
          <span>{{ createType === 'blank' ? '将建立一份独立 Markdown 文档' : '原文会复制到新文档，不影响素材本身' }}</span>
          <button type="button" @click="createOpen = false">取消</button>
          <button type="button" class="primary" :disabled="creating || (createType !== 'blank' && !createSourceId)" @click="createDocument">
            <LoaderCircle v-if="creating" class="spin" :size="14" />
            <Plus v-else :size="14" />{{ creating ? '正在建立' : '铺开稿纸' }}
          </button>
        </footer>
      </section>
    </div>
  </div>
</template>
<style scoped>
.docs-ws {
  --docs-ink: #292721;
  --docs-paper: #e8e1d4;
  --docs-paper-deep: #d8cebd;
  --docs-rule: rgba(62, 55, 43, 0.12);
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background:
    radial-gradient(circle at 72% 18%, rgba(91, 141, 239, 0.045), transparent 28%),
    var(--panel);
}

.docs-topbar {
  flex: none;
  height: 58px;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 16px;
  border-bottom: 1px solid var(--border-soft);
  background: rgba(18, 19, 19, 0.96);
  position: relative;
  z-index: 4;
}
.docs-back {
  width: 32px;
  height: 32px;
  flex: none;
  display: grid;
  place-items: center;
  border: 1px solid var(--border);
  border-radius: 5px;
  color: var(--muted);
  transition: border-color var(--t-fast), color var(--t-fast), background var(--t-fast);
}
.docs-back:hover { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); }
.docs-title-group { min-width: 0; display: flex; flex-direction: column; justify-content: center; }
.docs-eyebrow,
.docs-kicker {
  color: var(--faint);
  font: 10px/1.3 Consolas, "Courier New", monospace;
  letter-spacing: 0.13em;
  text-transform: uppercase;
}
.docs-title-group h1 {
  margin: 2px 0 0;
  max-width: 360px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  line-height: 1.2;
  font-weight: 650;
  color: var(--text);
}
.docs-top-metrics {
  display: flex;
  align-items: center;
  gap: 18px;
  margin-left: 18px;
  padding-left: 18px;
  border-left: 1px solid var(--border-soft);
  color: var(--faint);
  font-size: 10px;
}
.docs-top-metrics span { display: flex; align-items: baseline; gap: 4px; white-space: nowrap; }
.docs-top-metrics b { color: var(--muted); font: 11px/1 Consolas, "Courier New", monospace; font-weight: 500; }
.docs-top-actions { margin-left: auto; display: flex; align-items: center; gap: 6px; }
.docs-save-state {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-right: 6px;
  color: var(--faint);
  font-size: 10px;
  white-space: nowrap;
}
.docs-save-state i { width: 5px; height: 5px; border-radius: 50%; background: var(--faint); }
.docs-save-state.saved i { background: var(--accent); }
.docs-save-state.saving i { background: var(--warn); animation: docs-pulse 1s infinite; }
.docs-save-state.dirty i { background: var(--warn); }
.docs-icon-btn {
  min-width: 32px;
  height: 32px;
  padding: 0 8px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  border: 1px solid var(--border);
  border-radius: 5px;
  color: var(--muted);
  background: transparent;
  font-size: 10px;
  transition: background var(--t-fast), color var(--t-fast), border-color var(--t-fast);
}
.docs-icon-btn:hover:not(:disabled) { background: var(--surface); color: var(--text); border-color: var(--border); }
.docs-icon-btn:disabled { opacity: 0.35; cursor: default; }
.docs-icon-btn.danger:hover:not(:disabled),
.docs-icon-btn.danger.armed { border-color: rgba(239, 68, 68, 0.6); color: var(--danger); background: rgba(239, 68, 68, 0.09); }
.docs-mobile-nav { display: none; }

.docs-body {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: var(--split-l, 248px) 10px minmax(0, 1fr) 10px var(--split-r, 320px);
  gap: 0;
  padding: 10px 12px calc(var(--dock-h) + 12px);
  overflow: hidden;
}

.docs-register,
.docs-editor-pane {
  min-width: 0;
  min-height: 0;
  border: 1px solid var(--border-soft);
  background: var(--panel);
  overflow: hidden;
}
.docs-register { display: flex; flex-direction: column; border-radius: var(--r-lg); box-shadow: var(--hi-edge), var(--elev-1); }
.docs-pane-head {
  flex: none;
  min-height: 63px;
  padding: 13px 13px 11px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  border-bottom: 1px solid var(--border-soft);
}
.docs-pane-head h2 { margin: 3px 0 0; font-size: 14px; font-weight: 650; line-height: 1.2; }
.docs-new-btn {
  width: 36px;
  height: 36px;
  display: grid;
  place-items: center;
  border: 1px solid var(--border);
  border-radius: 5px;
  color: var(--accent);
  background: var(--accent-soft);
  transition: background var(--t-fast), border-color var(--t-fast);
}
.docs-new-btn:hover { background: rgba(55, 179, 148, 0.22); border-color: var(--accent); }
.docs-search,
.docs-source-search {
  flex: none;
  margin: 10px;
  height: 34px;
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 0 9px;
  border: 1px solid var(--border-soft);
  border-radius: 4px;
  background: var(--bg);
  color: var(--faint);
}
.docs-search:focus-within,
.docs-source-search:focus-within { border-color: rgba(55, 179, 148, 0.35); color: var(--accent); }
.docs-search input,
.docs-source-search input { flex: 1; min-width: 0; border: 0; outline: 0; background: transparent; font-size: 11px; color: var(--text); }
.docs-search input::placeholder,
.docs-source-search input::placeholder { color: var(--faint); }
.docs-search kbd {
  padding: 1px 4px;
  border: 1px solid var(--border);
  border-radius: 3px;
  color: var(--faint);
  font: 10px/1.2 Consolas, "Courier New", monospace;
}
.docs-register-list { flex: 1; min-height: 0; overflow: auto; padding: 0 6px 8px; }
.docs-entry {
  width: 100%;
  display: grid;
  grid-template-columns: 28px minmax(0, 1fr);
  gap: 6px;
  padding: 11px 7px 11px 5px;
  text-align: left;
  border-left: 2px solid transparent;
  border-bottom: 1px solid var(--border-soft);
  color: var(--muted);
  transition: background var(--t-fast), border-color var(--t-fast), color var(--t-fast);
}
.docs-entry:hover { background: var(--bg); color: var(--text); }
.docs-entry.active { border-left-color: var(--accent); background: linear-gradient(90deg, rgba(55, 179, 148, 0.1), transparent 78%); color: var(--text); }
.docs-entry-number { padding-top: 1px; color: var(--faint); font: 10px/1.4 Consolas, "Courier New", monospace; }
.docs-entry.active .docs-entry-number { color: var(--accent); }
.docs-entry-body { min-width: 0; display: flex; flex-direction: column; gap: 4px; }
.docs-entry-line { display: flex; align-items: center; gap: 6px; min-width: 0; }
.docs-entry-line strong { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; font-weight: 600; }
.docs-entry-line small { color: var(--faint); font: 10px/1 Consolas, "Courier New", monospace; letter-spacing: 0.08em; }
.docs-entry.active .docs-entry-line small { color: var(--info); }
.docs-entry-excerpt { display: -webkit-box; overflow: hidden; -webkit-line-clamp: 2; -webkit-box-orient: vertical; color: var(--faint); font-size: 10px; line-height: 1.5; }
.docs-entry-meta { display: flex; justify-content: space-between; gap: 5px; color: var(--faint); font: 10px/1.3 Consolas, "Courier New", monospace; }
.docs-list-state,
.docs-source-state {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  padding: 28px 10px;
  color: var(--faint);
  font-size: 10px;
  text-align: center;
}
.docs-list-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 7px;
  padding: 44px 12px;
  color: var(--faint);
  text-align: center;
}
.docs-list-empty strong { color: var(--muted); font-size: 12px; }
.docs-list-empty span { max-width: 150px; font-size: 10px; line-height: 1.55; }
.docs-list-empty button { margin-top: 4px; color: var(--accent); font-size: 11px; }
.docs-register-foot { flex: none; padding: 10px; border-top: 1px solid var(--border-soft); background: var(--sidebar); }
.docs-register-rule { display: flex; align-items: center; gap: 7px; margin-bottom: 8px; color: var(--faint); font: 10px/1 Consolas, "Courier New", monospace; letter-spacing: 0.1em; }
.docs-register-rule i { flex: 1; height: 1px; background: var(--border-soft); }
.docs-register-foot dl { display: grid; grid-template-columns: repeat(4, 1fr); gap: 4px; margin: 0 0 9px; }
.docs-register-foot dl div { padding: 5px 4px; border: 1px solid var(--border-soft); border-radius: 3px; text-align: center; }
.docs-register-foot dt { color: var(--faint); font-size: 10px; }
.docs-register-foot dd { margin: 2px 0 0; color: var(--muted); font: 10px/1.2 Consolas, "Courier New", monospace; }
.docs-source-shortcuts { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; }
.docs-source-shortcuts button { display: flex; align-items: center; justify-content: center; gap: 4px; min-height: 34px; border: 1px solid var(--border-soft); border-radius: 3px; color: var(--faint); font-size: 11px; }
.docs-source-shortcuts button:hover { color: var(--accent); border-color: rgba(55, 179, 148, 0.35); background: var(--accent-soft); }

.docs-editor-pane { position: relative; display: flex; flex-direction: column; background: var(--bg); border-radius: var(--r-lg); box-shadow: var(--hi-edge), var(--elev-1); }
.docs-editor-loading { flex: 1; display: flex; align-items: center; justify-content: center; gap: 9px; color: var(--faint); font-size: 11px; }
.docs-editor-shell { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.docs-editor-caption {
  flex: none;
  height: 42px;
  padding: 0 15px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  border-bottom: 1px solid var(--border-soft);
  background: var(--panel);
}
.docs-editor-caption > div { display: flex; align-items: center; gap: 8px; min-width: 0; }
.docs-format-pill { padding: 2px 5px; border: 1px solid var(--border); border-radius: 3px; color: var(--faint); font: 10px/1.2 Consolas, "Courier New", monospace; letter-spacing: 0.07em; }
.docs-editor-caption-meta { color: var(--faint); font: 10px/1 Consolas, "Courier New", monospace; white-space: nowrap; }
.docs-editor-caption-meta span + span { padding-left: 8px; border-left: 1px solid var(--border-soft); }
.docs-paper-scroll { flex: 1; min-height: 0; overflow: auto; padding: 14px; background: radial-gradient(circle at 50% 0, rgba(232, 225, 212, 0.06), transparent 45%), var(--bg); }
.docs-paper {
  position: relative;
  width: min(820px, 100%);
  min-height: calc(100% - 2px);
  margin: 0 auto;
  padding: 32px 54px 28px 66px;
  color: var(--docs-ink);
  background-color: var(--docs-paper);
  background-image:
    linear-gradient(90deg, transparent 0, transparent 43px, rgba(168, 77, 65, 0.16) 43px, rgba(168, 77, 65, 0.16) 44px, transparent 44px),
    repeating-linear-gradient(0deg, rgba(74, 64, 47, 0.045) 0, rgba(74, 64, 47, 0.045) 1px, transparent 1px, transparent 30px);
  box-shadow: 0 18px 45px rgba(0, 0, 0, 0.3), inset 0 0 0 1px rgba(80, 68, 47, 0.15);
  clip-path: polygon(0 0, calc(100% - 18px) 0, 100% 18px, 100% 100%, 0 100%);
  display: flex;
  flex-direction: column;
}
.docs-paper::before {
  content: "";
  position: absolute;
  inset: 0;
  pointer-events: none;
  background:
    radial-gradient(circle at 15% 22%, rgba(111, 91, 57, 0.04), transparent 30%),
    radial-gradient(circle at 84% 75%, rgba(111, 91, 57, 0.045), transparent 35%);
}
.docs-paper-cut {
  position: absolute;
  top: 0;
  right: 0;
  width: 18px;
  height: 18px;
  background: linear-gradient(225deg, var(--bg) 50%, rgba(102, 88, 63, 0.28) 51%);
}
.docs-paper-head {
  position: relative;
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 8px;
  border-bottom: 1px solid rgba(72, 63, 49, 0.22);
  color: rgba(63, 56, 43, 0.53);
  font: 10px/1.3 Consolas, "Courier New", monospace;
  letter-spacing: 0.1em;
}
.docs-paper-title {
  position: relative;
  width: 100%;
  margin: 24px 0 8px;
  padding: 0;
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--docs-ink);
  font: 600 30px/1.35 "Iowan Old Style", "Source Han Serif SC", "Noto Serif SC", "Songti SC", serif;
  letter-spacing: 0.01em;
}
.docs-paper-title::placeholder { color: rgba(55, 49, 39, 0.32); }
.docs-paper-meta { position: relative; display: flex; justify-content: space-between; gap: 12px; padding-bottom: 13px; border-bottom: 1px solid rgba(72, 63, 49, 0.16); color: rgba(63, 56, 43, 0.48); font: 10px/1.3 Consolas, "Courier New", monospace; letter-spacing: 0.04em; }
.docs-paper-content {
  position: relative;
  width: 100%;
  min-height: 440px;
  flex: 1;
  margin: 20px 0 0;
  padding: 0;
  border: 0;
  outline: 0;
  resize: none;
  overflow: hidden;
  background: transparent;
  color: #343129;
  font: 15px/2.05 "Iowan Old Style", "Source Han Serif SC", "Noto Serif SC", "Songti SC", serif;
  caret-color: var(--accent);
  field-sizing: content;
}
.docs-paper-content::placeholder { color: rgba(58, 52, 42, 0.36); }
.docs-paper-content::selection { background: rgba(55, 179, 148, 0.2); }
.docs-paper-foot { position: relative; margin-top: 22px; padding-top: 8px; border-top: 1px solid rgba(72, 63, 49, 0.18); display: flex; justify-content: space-between; color: rgba(63, 56, 43, 0.45); font: 10px/1.2 Consolas, "Courier New", monospace; letter-spacing: 0.09em; }
.docs-editor-status {
  flex: none;
  height: 30px;
  display: flex;
  align-items: center;
  gap: 13px;
  padding: 0 12px;
  border-top: 1px solid var(--border-soft);
  background: var(--sidebar);
  color: var(--faint);
  font: 10px/1 Consolas, "Courier New", monospace;
}
.docs-status-left { display: flex; align-items: center; gap: 5px; }
.docs-status-left i { width: 5px; height: 5px; border-radius: 50%; background: var(--faint); }
.docs-status-left i.saved { background: var(--accent); }
.docs-status-left i.dirty,
.docs-status-left i.saving { background: var(--warn); }
.docs-status-spacer { flex: 1; }
.docs-editor-empty { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 28px; text-align: center; }
.docs-empty-sheet {
  width: 150px;
  height: 184px;
  margin-bottom: 24px;
  padding: 18px;
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  color: rgba(48, 43, 34, 0.6);
  background: var(--docs-paper);
  box-shadow: 9px 10px 0 var(--surface), 10px 11px 0 var(--border-soft);
  transform: rotate(-2.5deg);
}
.docs-empty-sheet > span { align-self: flex-start; margin-bottom: 30px; color: rgba(48, 43, 34, 0.35); font: 10px/1 Consolas, "Courier New", monospace; }
.docs-empty-sheet i { width: 100%; height: 1px; margin-top: 13px; background: rgba(48, 43, 34, 0.13); }
.docs-editor-empty h2 { margin: 8px 0 6px; font-size: 18px; font-weight: 600; }
.docs-editor-empty p { max-width: 400px; margin: 0; color: var(--faint); font-size: 11px; line-height: 1.7; }
.docs-empty-actions { display: flex; flex-wrap: wrap; justify-content: center; gap: 6px; margin-top: 20px; }
.docs-empty-actions button {
  min-height: 33px;
  padding: 0 11px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: 1px solid var(--border);
  border-radius: 4px;
  color: var(--muted);
  font-size: 10px;
}
.docs-empty-actions button:hover { border-color: var(--accent); color: var(--accent); }
.docs-empty-actions button.primary { border-color: var(--accent); background: var(--accent-soft); color: var(--accent); }

.docs-modal-layer {
  position: fixed;
  inset: 0;
  z-index: 90;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: rgba(5, 6, 6, 0.82);
  backdrop-filter: blur(5px);
}
.docs-modal {
  width: min(660px, 100%);
  max-height: min(780px, 92vh);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--panel);
  box-shadow: 0 28px 80px rgba(0, 0, 0, 0.58);
}
.docs-modal-head { flex: none; padding: 16px 17px 13px; display: flex; align-items: flex-start; justify-content: space-between; border-bottom: 1px solid var(--border-soft); }
.docs-modal-head h2 { margin: 4px 0 0; font-size: 16px; font-weight: 600; }
.docs-modal-head > button { width: 32px; height: 32px; display: grid; place-items: center; border: 1px solid var(--border-soft); border-radius: 4px; color: var(--faint); }
.docs-modal-head > button:hover { color: var(--text); background: var(--surface); }
.docs-create-types { flex: none; display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; padding: 13px 17px 8px; }
.docs-create-types button {
  min-width: 0;
  min-height: 82px;
  display: grid;
  grid-template-columns: 22px minmax(0, 1fr);
  grid-template-rows: auto auto;
  align-content: center;
  column-gap: 6px;
  padding: 11px;
  border: 1px solid var(--border-soft);
  border-radius: 4px;
  text-align: left;
  color: var(--faint);
}
.docs-create-types button:hover { border-color: var(--border); background: var(--surface); }
.docs-create-types button.active { border-color: var(--accent); background: var(--accent-soft); color: var(--accent); }
.docs-create-types svg { grid-row: 1 / 3; align-self: center; }
.docs-create-types strong { color: var(--muted); font-size: 11px; font-weight: 600; }
.docs-create-types button.active strong { color: var(--text); }
.docs-create-types small { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 10px; }
.docs-create-title { flex: none; display: flex; flex-direction: column; gap: 5px; padding: 6px 17px 7px; }
.docs-create-title > span { display: flex; justify-content: space-between; color: var(--muted); font-size: 10px; }
.docs-create-title small { color: var(--faint); font-size: 10px; }
.docs-create-title input { height: 36px; padding: 0 10px; border: 1px solid var(--border); border-radius: 4px; outline: 0; background: var(--bg); font-size: 12px; }
.docs-create-title input:focus { border-color: rgba(55, 179, 148, 0.35); }
.docs-source-search { margin: 3px 17px 7px; flex: none; }
.docs-source-list { flex: 1; min-height: 100px; overflow: auto; margin: 0 17px; border: 1px solid var(--border-soft); border-radius: 4px; background: var(--sidebar); }
.docs-source-list > button { width: 100%; display: grid; grid-template-columns: 37px minmax(0, 1fr) 20px; gap: 8px; align-items: center; padding: 10px; text-align: left; border-bottom: 1px solid var(--border-soft); }
.docs-source-list > button:last-of-type { border-bottom: 0; }
.docs-source-list > button:hover { background: var(--bg); }
.docs-source-list > button.active { background: rgba(55, 179, 148, 0.08); }
.docs-source-type { color: var(--faint); font: 10px/1 Consolas, "Courier New", monospace; letter-spacing: 0.06em; }
.docs-source-list > button.active .docs-source-type { color: var(--accent); }
.docs-source-copy { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
.docs-source-copy strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 11px; font-weight: 500; }
.docs-source-copy small { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--faint); font-size: 10px; }
.docs-source-check { color: var(--accent); }
.docs-source-state { min-height: 100px; }
.docs-modal-foot { flex: none; display: flex; align-items: center; gap: 7px; padding: 13px 17px; border-top: 1px solid var(--border-soft); }
.docs-modal-foot > span { flex: 1; color: var(--faint); font-size: 10px; }
.docs-modal-foot > button { min-height: 36px; padding: 0 12px; display: inline-flex; align-items: center; gap: 5px; border: 1px solid var(--border); border-radius: 4px; color: var(--muted); font-size: 11px; }
.docs-modal-foot > button:hover { color: var(--text); background: var(--surface); }
.docs-modal-foot > button.primary { border-color: var(--accent); background: var(--accent-soft); color: var(--accent); }
.docs-modal-foot > button:disabled { opacity: 0.4; cursor: default; }

.spin { animation: docs-spin 0.9s linear infinite; }
@keyframes docs-spin { to { transform: rotate(360deg); } }
@keyframes docs-pulse { 50% { opacity: 0.35; } }
@media (max-width: 1240px) and (min-width: 921px) {
  .docs-body { grid-template-columns: var(--split-l, 224px) 10px minmax(0, 1fr) 10px var(--split-r, 288px); padding-left: 8px; padding-right: 8px; }
  .docs-top-metrics { display: none; }
  .docs-paper { padding: 28px 36px 24px 54px; }
  .docs-paper-title { font-size: 27px; }
  .docs-editor-caption-meta span:nth-child(2) { display: none; }
}

@media (max-width: 920px) {
  .docs-topbar { height: 50px; padding: 0 9px; gap: 8px; }
  .docs-back { width: 28px; height: 28px; }
  .docs-title-group { flex: 1; }
  .docs-title-group h1 { max-width: 48vw; font-size: 13px; }
  .docs-eyebrow { font-size: 10px; letter-spacing: 0.09em; }
  .docs-top-metrics { display: none; }
  .docs-save-state { display: none; }
  .docs-top-actions { gap: 3px; }
  .docs-icon-btn { min-width: 28px; width: 28px; height: 28px; padding: 0; }
  .docs-icon-btn.danger span { display: none; }
  .docs-mobile-nav {
    flex: none;
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 3px;
    padding: 5px 8px 0;
    border-bottom: 1px solid var(--border-soft);
    background: var(--panel);
  }
  .docs-mobile-nav button {
    height: 33px;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    border: 1px solid transparent;
    border-radius: 4px;
    color: var(--faint);
    font-size: 10px;
  }
  .docs-mobile-nav button span { font: 10px/1 Consolas, "Courier New", monospace; }
  .docs-mobile-nav button small { color: var(--faint); font: 10px/1 Consolas, "Courier New", monospace; }
  .docs-mobile-nav button.active { border-color: var(--border); background: var(--surface); color: var(--text); }
  .docs-body { display: block; padding: 7px 7px calc(var(--dock-h) + 8px); overflow: hidden; }
  .docs-register,
  .docs-editor-pane,
  .agent-panel { display: none; height: 100%; border-radius: 5px; }
  .docs-ws[data-pane="library"] .docs-register,
  .docs-ws[data-pane="editor"] .docs-editor-pane,
  .docs-ws[data-pane="panel"] .agent-panel { display: flex; }
  /* AgentPanel 自带 scoped 样式，靠提高选择器权重压过它自己的 display:flex */
  .docs-ws .docs-body .agent-panel { display: none; }
  .docs-ws[data-pane="panel"] .docs-body .agent-panel { display: flex; }
  .docs-register-list { padding-bottom: 8px; }
  .docs-editor-caption { height: 37px; padding: 0 9px; }
  .docs-editor-caption-meta span:nth-child(2) { display: none; }
  .docs-paper-scroll { padding: 8px; }
  .docs-paper { padding: 27px 22px 24px 39px; }
  .docs-paper::before { background: radial-gradient(circle at 15% 22%, rgba(111, 91, 57, 0.04), transparent 30%); }
  .docs-paper-title { margin-top: 19px; font-size: 24px; }
  .docs-paper-content { min-height: 420px; font-size: 14px; line-height: 1.95; }
  .docs-paper-meta { font-size: 10px; }
  .docs-paper-meta span:first-child { max-width: 54%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .docs-editor-status { gap: 8px; height: 28px; padding: 0 8px; }
  .docs-editor-status span:nth-of-type(2) { display: none; }
  .docs-create-types { padding-left: 12px; padding-right: 12px; }
  .docs-create-title,
  .docs-modal-head,
  .docs-modal-foot { padding-left: 12px; padding-right: 12px; }
  .docs-source-search { margin-left: 12px; margin-right: 12px; }
  .docs-source-list { margin-left: 12px; margin-right: 12px; }
}

@media (max-width: 560px) {
  .docs-title-group h1 { max-width: 38vw; }
  .docs-icon-btn:nth-of-type(1) { display: none; }
  .docs-paper { padding: 24px 15px 22px 31px; }
  .docs-paper-title { font-size: 22px; }
  .docs-paper-head { font-size: 10px; }
  .docs-paper-head span:last-child { display: none; }
  .docs-paper-content { min-height: 390px; font-size: 13px; }
  .docs-editor-caption .docs-kicker { max-width: 57vw; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .docs-editor-caption-meta span:first-child { display: none; }
  .docs-editor-empty { padding: 18px; }
  .docs-empty-sheet { width: 122px; height: 151px; margin-bottom: 18px; }
  .docs-empty-actions { display: grid; width: 100%; max-width: 250px; grid-template-columns: 1fr; }
  .docs-empty-actions button { justify-content: center; }
  .docs-modal-layer { padding: 8px; }
  .docs-modal { max-height: 95vh; }
  .docs-modal-head { padding-top: 12px; padding-bottom: 10px; }
  .docs-create-types { grid-template-columns: 1fr; gap: 4px; padding-top: 9px; }
  .docs-create-types button { min-height: 51px; grid-template-columns: 22px minmax(0, 1fr) auto; grid-template-rows: auto; padding: 8px 10px; }
  .docs-create-types button small { grid-column: 3; }
  .docs-create-types svg { grid-row: auto; }
  .docs-modal-foot > span { display: none; }
  .docs-modal-foot { justify-content: flex-end; }
  .docs-source-list { min-height: 80px; }
}
</style>