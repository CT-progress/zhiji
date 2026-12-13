<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  ArrowLeft, BookOpenText, ChevronRight, CircleStop, CornerDownLeft, FileText,
  FileUp, FolderOpen, Hash, LibraryBig, LoaderCircle, MessageSquarePlus,
  PanelRightClose, PanelRightOpen, Pencil, Plus, Quote, Search, Send, Sparkles,
  Trash2, Upload, UserRound, X,
} from 'lucide-vue-next'
import { api, streamSSE } from '../lib/api.js'
import { renderMarkdown } from '../lib/markdown.js'
import AppSelect from '../components/AppSelect.vue'
import { useSplit } from '../lib/useSplit.js'
import { useUiStore } from '../stores/ui.js'

const ui = useUiStore()

const {
  style: splitStyle,
  startDrag: startSplitDrag,
  reset: resetSplit,
  nudge: nudgeSplit,
} = useSplit('knowledge', { left: 248, right: 320, minLeft: 190, maxLeft: 360, minRight: 260, maxRight: 480 })
const libraries = ref([])
const documents = ref([])
const imports = ref([])
const liveImports = ref([])
const stats = ref({ libraries: 0, documents: 0, chunks: 0, characters: 0 })
const selectedLibraryId = ref(null)
const selectedDocId = ref(null)
const selectedDocument = ref(null)
const loading = ref(true)
const documentsLoading = ref(false)
const readLoading = ref(false)
const importing = ref(false)
const reviewingImportId = ref(null)
const activeReviewImportId = ref(null)
const reviewTitleInput = ref(null)
const reviewDrafts = ref({})
const importLabel = ref('')
const dragActive = ref(false)
const fileInput = ref(null)
const readerScroll = ref(null)
const messageScroll = ref(null)
const mobilePane = ref('library')
const railCollapsed = ref(false)
const readProgress = ref(0)

const libraryFormOpen = ref(false)
const libraryDraft = ref({ name: '', color: 'accent' })
const librarySaving = ref(false)
const libraryDeleteArmed = ref(false)
const documentDeleteArmed = ref(false)
const renaming = ref(false)
const renameDraft = ref('')

const searchQuery = ref('')
const searchResults = ref([])
const searching = ref(false)
const searchSubmitted = ref(false)
const searchError = ref('')
const searchTags = ref('')
const searchSourceType = ref('')
const searchMimeType = ref('')
const searchAnalyzeIntent = ref(false)
const indexBuild = ref(null)
const indexTasks = ref([])
const indexTaskPanelOpen = ref(false)
const retryingIndexTaskId = ref(null)
const indexBuildBusy = ref(false)
const indexDialogOpen = ref(false)
const indexDialogLoading = ref(false)
const indexDialogError = ref('')
const indexDocuments = ref([])
const selectedIndexDocumentIds = ref([])
const indexDocumentFilter = ref('')
const retrievalInfo = ref('')
const vectorBuildsByDocument = ref({})
const highlightRange = ref(null)
const readerPage = ref(null)

const askDraft = ref('')
const askMessages = ref([])
const askBusy = ref(false)
const askError = ref('')
const askSessions = ref([])
const activeAskSessionId = ref(null)
const askHistoryOpen = ref(false)
const railMode = ref('search')
const askAcrossLibraries = ref(false)
const askHistoryScroll = ref(null)

let libraryDeleteTimer = null
let documentDeleteTimer = null
const vectorBuildPollTimers = new Map()
let indexTaskRefreshTimer = null

const allowedExtensions = new Set(['txt', 'md', 'markdown', 'csv', 'json', 'html', 'htm', 'pdf', 'docx', 'xlsx', 'pptx', 'rtf', 'odt'])
const libraryColors = ['accent', 'info', 'warn', 'danger']
const sourceTypeOptions = [
  { value: '', label: '全部来源类型' },
  { value: 'manual', label: '本地资料' },
  { value: 'note', label: '笔记' },
  { value: 'media', label: '视频解析' },
  { value: 'doc', label: '文档' },
]
const askSourceTypeOptions = sourceTypeOptions.map((option, index) =>
  index === 0 ? { ...option, label: '所有来源' } : option,
)
const mimeTypeOptions = [
  { value: '', label: '所有文件类型' },
  { value: 'application/pdf', label: 'PDF' },
  { value: 'text/markdown', label: 'Markdown' },
  { value: 'text/plain', label: '纯文本' },
]

const activeLibrary = computed(
  () => libraries.value.find((item) => item.id === selectedLibraryId.value) || null,
)
const filteredIndexDocuments = computed(() => {
  const query = indexDocumentFilter.value.trim().toLowerCase()
  if (!query) return indexDocuments.value
  return indexDocuments.value.filter((item) =>
    `${item.title} ${item.filename} ${item.library_name}`.toLowerCase().includes(query),
  )
})
const selectedIndexChunkCount = computed(() => indexDocuments.value
  .filter((item) => selectedIndexDocumentIds.value.includes(item.id))
  .reduce((sum, item) => sum + Math.max(0, item.chunk_count - item.vector_chunk_count), 0))
const activeReviewImport = computed(() => visibleImports.value.find((item) => item.id === activeReviewImportId.value) || null)
const activeDocument = computed(() => selectedDocument.value)
const activeDocumentIsMarkdown = computed(() =>
  ['md', 'markdown'].includes(extensionOf(activeDocument.value?.filename)),
)
const activeDocumentIsPdf = computed(() => extensionOf(activeDocument.value?.filename) === 'pdf')
const activePdfUrl = computed(() => {
  if (!activeDocument.value?.original_file_available || !readerPage.value) return ''
  return `/api/knowledge/documents/${encodeURIComponent(activeDocument.value.id)}/file#page=${readerPage.value}`
})
const activeDocumentIndex = computed(
  () => documents.value.findIndex((item) => item.id === selectedDocId.value),
)
const hasDocuments = computed(() => documents.value.length > 0)
const readerBlocks = computed(() => {
  const text = activeDocument.value?.text || ''
  if (!text) return []
  const blocks = []
  const maxBlock = 1800
  let start = 0
  while (start < text.length) {
    let end = Math.min(text.length, start + maxBlock)
    if (end < text.length) {
      const boundary = text.lastIndexOf('\n', end)
      if (boundary > start + maxBlock * 0.55) end = boundary + 1
    }
    blocks.push({
      index: blocks.length,
      start,
      end,
      text: text.slice(start, end),
    })
    start = end
  }
  return blocks
})
const highlightedChunk = computed(() => {
  if (!highlightRange.value) return null
  return highlightRange.value
})
const totalAskSources = computed(() =>
  askMessages.value.reduce((count, message) => count + (message.sources?.length || 0), 0),
)
const visibleImports = computed(() => [
  ...liveImports.value.filter((item) => item.libraryId === selectedLibraryId.value),
  ...imports.value.filter((item) => item.status !== 'indexed'),
])

function formatNumber(value) {
  return new Intl.NumberFormat('zh-CN').format(Number(value || 0))
}

function formatScore(value) {
  return Math.round(Number(value || 0) * 100) + '%'
}

function formatBytes(value) {
  const size = Number(value || 0)
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

function extensionOf(filename) {
  return String(filename || '').split('.').pop().toLowerCase()
}

function fileKind(filename) {
  const extension = extensionOf(filename)
  if (extension === 'html' || extension === 'htm') return 'HTML'
  if (extension === 'md' || extension === 'markdown') return 'MD'
  if (extension === 'json') return 'JSON'
  if (extension === 'csv') return 'CSV'
  if (extension === 'pdf') return 'PDF'
  if (extension === 'docx') return 'DOCX'
  if (extension === 'xlsx') return 'XLSX'
  if (extension === 'pptx') return 'PPTX'
  if (extension === 'rtf') return 'RTF'
  if (extension === 'odt') return 'ODT'
  return 'TXT'
}

function libraryColor(color) {
  return ['accent', 'info', 'warn', 'danger'].includes(color) ? color : 'accent'
}
function showError(error) {
  ui.showToast(error?.message || String(error || '操作失败'))
}

async function loadAll({ keepSelection = true } = {}) {
  loading.value = true
  try {
    const [libraryData, statsData] = await Promise.all([
      api('/api/knowledge/libraries'),
      api('/api/knowledge/stats'),
    ])
    libraries.value = libraryData.libraries || []
    stats.value = statsData.stats || stats.value
    const previous = keepSelection ? selectedLibraryId.value : null
    if (!libraries.value.some((item) => item.id === previous)) {
      selectedLibraryId.value = libraries.value[0]?.id || null
    }
    await loadDocuments({ preserveDocument: keepSelection })
    await loadImports()
  } catch (error) {
    showError(error)
  } finally {
    loading.value = false
  }
}

async function loadDocuments({ preserveDocument = true, selectFirst = true } = {}) {
  if (!selectedLibraryId.value) {
    documents.value = []
    selectedDocument.value = null
    selectedDocId.value = null
    return
  }
  documentsLoading.value = true
  try {
    const params = new URLSearchParams({ library_id: selectedLibraryId.value })
    const data = await api(`/api/knowledge/documents?${params}`)
    documents.value = data.documents || []
    for (const document of documents.value) {
      if (!document.index_build_id) continue
      vectorBuildsByDocument.value = {
        ...vectorBuildsByDocument.value,
        [document.id]: {
          id: document.index_build_id,
          status: document.index_build_status,
          completed: document.index_build_completed,
          total: document.index_build_total,
          error: document.index_build_error,
        },
      }
      if (['queued', 'running'].includes(document.index_build_status)) {
        void pollImportedVectorBuild(vectorBuildsByDocument.value[document.id], document.id)
      }
    }
    const stillExists = documents.value.some((item) => item.id === selectedDocId.value)
    if (!preserveDocument || !stillExists) {
      selectedDocId.value = documents.value[0]?.id || null
      selectedDocument.value = null
      if (selectedDocId.value && selectFirst) {
        await loadDocument(documents.value[0], { switchPane: false })
      }
    }
  } catch (error) {
    documents.value = []
    showError(error)
  } finally {
    documentsLoading.value = false
  }
}

async function loadImports() {
  if (!selectedLibraryId.value) {
    imports.value = []
    return
  }
  const data = await api(`/api/knowledge/libraries/${encodeURIComponent(selectedLibraryId.value)}/imports`)
  imports.value = data.imports || []
  reviewDrafts.value = Object.fromEntries(imports.value.map((item) => [item.id, {
    title: item.title,
    tags: (item.tags || []).join(', '),
  }]))
}

async function loadStats() {
  try {
    const data = await api('/api/knowledge/stats')
    stats.value = data.stats || stats.value
  } catch { /* 统计失败不阻断阅读 */ }
}

async function selectLibrary(library) {
  if (selectedLibraryId.value === library.id) return
  selectedLibraryId.value = library.id
  selectedDocId.value = null
  selectedDocument.value = null
  highlightRange.value = null
  searchResults.value = []
  searchSubmitted.value = false
  clearDeleteArms()
  await loadDocuments({ preserveDocument: false })
  await loadImports()
}

async function createLibrary() {
  const name = libraryDraft.value.name.trim()
  if (!name) {
    ui.showToast('先给资料库起一个名字')
    return
  }
  librarySaving.value = true
  try {
    const data = await api('/api/knowledge/libraries', {
      method: 'POST',
      body: JSON.stringify({
        name,
        description: '',
        color: libraryDraft.value.color,
      }),
    })
    libraries.value = [data.library, ...libraries.value]
    selectedLibraryId.value = data.library.id
    libraryDraft.value = { name: '', color: 'accent' }
    libraryFormOpen.value = false
    await loadDocuments({ preserveDocument: false })
    await loadStats()
    ui.showToast('资料库已建立')
  } catch (error) {
    showError(error)
  } finally {
    librarySaving.value = false
  }
}

function armLibraryDelete() {
  if (!activeLibrary.value) return
  if (libraryDeleteArmed.value) {
    deleteLibrary()
    return
  }
  libraryDeleteArmed.value = true
  if (libraryDeleteTimer) clearTimeout(libraryDeleteTimer)
  libraryDeleteTimer = setTimeout(() => { libraryDeleteArmed.value = false }, 2600)
}

async function deleteLibrary() {
  if (!activeLibrary.value) return
  try {
    await api(`/api/knowledge/libraries/${activeLibrary.value.id}`, { method: 'DELETE' })
    const deletedName = activeLibrary.value.name
    selectedLibraryId.value = null
    selectedDocId.value = null
    selectedDocument.value = null
    libraryDeleteArmed.value = false
    await loadAll({ keepSelection: false })
    ui.showToast(`已删除资料库「${deletedName}」`)
  } catch (error) {
    showError(error)
  }
}

async function loadDocument(item, { switchPane = true, range = null, page = null } = {}) {
  if (!item?.id) return
  readLoading.value = true
  readError.value = ''
  selectedDocId.value = item.id
  highlightRange.value = range
  readerPage.value = page
  if (switchPane) mobilePane.value = 'reader'
  try {
    const data = await api(`/api/knowledge/documents/${item.id}`)
    selectedDocument.value = data.document
    if (extensionOf(data.document.filename) === 'pdf' && data.document.original_file_available && !readerPage.value) {
      readerPage.value = 1
    }
    await nextTick()
    if (range) scrollToHighlight()
    else if (readerScroll.value) readerScroll.value.scrollTop = 0
  } catch (error) {
    selectedDocument.value = null
    readError.value = error.message || '资料读取失败'
  } finally {
    readLoading.value = false
  }
}

const readError = ref('')

function scrollToHighlight() {
  const target = readerScroll.value?.querySelector('.kb-block-hit')
  if (target) target.scrollIntoView({ block: 'center', behavior: 'smooth' })
}

const keywordStopChars = new Set('\u7684\u4e86\u662f\u5728\u4e0e\u548c\u53ca\u6216\u8bf7\u95ee\u4ec0\u4e48\u5982\u4f55\u54ea\u4e9b\u662f\u5426\u544a\u8bc9\u89e3\u91ca\u8bf4\u660e\u5206\u522b\u4e00\u4e0b\u5173\u4e8e'.split(''))

function queryHighlightTerms(query, matchedTerms = []) {
  const value = String(query || '').toLowerCase()
  const sourceTerms = matchedTerms
    .map((term) => String(term || '').toLowerCase())
    .filter((term) => term && !(/^[\u3400-\u9fff]+$/.test(term) && [...term].some((char) => keywordStopChars.has(char))))
  const terms = new Set([
    ...(value.match(/[a-z0-9][a-z0-9_.+-]*/g) || []),
    ...sourceTerms,
  ])
  for (const sequence of value.match(/[\u3400-\u9fff]+/g) || []) {
    for (let index = 0; index < sequence.length - 1; index += 1) {
      const pair = sequence.slice(index, index + 2)
      if (![...pair].some((char) => keywordStopChars.has(char))) terms.add(pair)
    }
  }
  return [...terms].sort((a, b) => b.length - a.length)
}

function highlightedTextParts(text, terms) {
  const value = String(text || '')
  const ranges = []
  for (const term of terms || []) {
    if (!term) continue
    const escaped = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    const pattern = new RegExp(escaped, 'giu')
    let match
    while ((match = pattern.exec(value))) {
      ranges.push({ start: match.index, end: match.index + match[0].length })
    }
  }
  ranges.sort((a, b) => a.start - b.start || b.end - a.end)
  const merged = []
  for (const range of ranges) {
    const previous = merged[merged.length - 1]
    if (previous && range.start <= previous.end) previous.end = Math.max(previous.end, range.end)
    else merged.push({ ...range })
  }
  const parts = []
  let cursor = 0
  for (const range of merged) {
    if (range.start > cursor) parts.push({ text: value.slice(cursor, range.start), hit: false })
    parts.push({ text: value.slice(range.start, range.end), hit: true })
    cursor = range.end
  }
  if (cursor < value.length) parts.push({ text: value.slice(cursor), hit: false })
  return parts.length ? parts : [{ text: value, hit: false }]
}

function startRename() {
  if (!activeDocument.value) return
  renameDraft.value = activeDocument.value.title
  renaming.value = true
}

async function saveRename() {
  if (!renaming.value || !activeDocument.value) return
  const title = renameDraft.value.trim()
  if (!title || title === activeDocument.value.title) {
    renaming.value = false
    return
  }
  try {
    const data = await api(`/api/knowledge/documents/${activeDocument.value.id}`, {
      method: 'PATCH',
      body: JSON.stringify({ title }),
    })
    selectedDocument.value = { ...selectedDocument.value, title: data.document.title }
    const index = documents.value.findIndex((item) => item.id === selectedDocument.value.id)
    if (index >= 0) documents.value[index] = { ...documents.value[index], title }
    renaming.value = false
    ui.showToast('标题已更新')
  } catch (error) {
    showError(error)
  }
}

function armDocumentDelete() {
  if (!activeDocument.value) return
  if (documentDeleteArmed.value) {
    deleteDocument()
    return
  }
  documentDeleteArmed.value = true
  if (documentDeleteTimer) clearTimeout(documentDeleteTimer)
  documentDeleteTimer = setTimeout(() => { documentDeleteArmed.value = false }, 2600)
}

function clearDeleteArms() {
  libraryDeleteArmed.value = false
  documentDeleteArmed.value = false
  if (libraryDeleteTimer) clearTimeout(libraryDeleteTimer)
  if (documentDeleteTimer) clearTimeout(documentDeleteTimer)
}

async function deleteDocument() {
  if (!activeDocument.value) return
  const deletedId = activeDocument.value.id
  try {
    await api(`/api/knowledge/documents/${deletedId}`, { method: 'DELETE' })
    documentDeleteArmed.value = false
    selectedDocId.value = null
    selectedDocument.value = null
    highlightRange.value = null
    await loadDocuments({ preserveDocument: false })
    await loadStats()
    ui.showToast('资料已删除')
  } catch (error) {
    showError(error)
  }
}
const searchInput = ref(null)
const askInput = ref(null)
const searchScope = ref('library')
let dragDepth = 0
let askAbortController = null

const displayBlocks = computed(() => {
  const range = highlightRange.value
  return readerBlocks.value.map((block) => {
    if (!range) return { ...block, before: block.text, hit: '', after: '' }
    const hitStart = Math.max(block.start, Number(range.start) || 0)
    const hitEnd = Math.min(block.end, Number(range.end) || 0)
    if (hitStart >= hitEnd) return { ...block, before: block.text, hit: '', after: '' }
    return {
      ...block,
      before: block.text.slice(0, hitStart - block.start),
      hit: block.text.slice(hitStart - block.start, hitEnd - block.start),
      after: block.text.slice(hitEnd - block.start),
    }
  })
})

function padIndex(value) {
  return String(value).padStart(2, '0')
}

function setMobilePane(pane) {
  mobilePane.value = pane
  if (pane === 'ask') railCollapsed.value = false
}

const ASK_HISTORY_KEY = 'zhiji.knowledge.ask.sessions.v1'

function persistAskSessions() {
  try {
    localStorage.setItem(ASK_HISTORY_KEY, JSON.stringify(askSessions.value))
  } catch (error) {
    ui.showToast('问答记录暂时无法保存')
  }
}

function saveActiveAskSession() {
  if (!activeAskSessionId.value) return
  const session = askSessions.value.find((item) => item.id === activeAskSessionId.value)
  if (!session) return
  session.messages = askMessages.value
  session.updatedAt = Date.now()
  persistAskSessions()
}

function startAskSession() {
  if (askBusy.value) return
  const session = {
    id: crypto.randomUUID(),
    title: '新对话',
    createdAt: Date.now(),
    updatedAt: Date.now(),
    libraryId: selectedLibraryId.value,
    acrossLibraries: askAcrossLibraries.value,
    messages: [],
  }
  askSessions.value.unshift(session)
  activeAskSessionId.value = session.id
  askMessages.value = session.messages
  askDraft.value = ''
  persistAskSessions()
  askHistoryOpen.value = false
  railMode.value = 'ask'
  setMobilePane('ask')
  focusAsk()
}

function openAskSession(session) {
  if (askBusy.value) return
  activeAskSessionId.value = session.id
  askMessages.value = session.messages || []
  askAcrossLibraries.value = Boolean(session.acrossLibraries)
  if (session.libraryId && libraries.value.some((item) => item.id === session.libraryId)) {
    selectedLibraryId.value = session.libraryId
    loadDocuments({ preserveDocument: false, selectFirst: false })
  }
  askHistoryOpen.value = false
  railMode.value = 'ask'
  setMobilePane('ask')
  scrollMessages()
}

function deleteAskSession(id) {
  askSessions.value = askSessions.value.filter((item) => item.id !== id)
  if (activeAskSessionId.value === id) {
    activeAskSessionId.value = null
    askMessages.value = []
  }
  persistAskSessions()
}

function setRailMode(mode) {
  railMode.value = mode
  railCollapsed.value = false
  setMobilePane('ask')
}

function toggleRail() {
  railCollapsed.value = !railCollapsed.value
}

function focusSearch() {
  railCollapsed.value = false
  setRailMode('search')
  setMobilePane('ask')
  nextTick(() => searchInput.value?.focus())
}

function focusAsk() {
  railCollapsed.value = false
  setRailMode('ask')
  setMobilePane('ask')
  nextTick(() => askInput.value?.focus())
}

function onReaderScroll() {
  const el = readerScroll.value
  if (!el) {
    readProgress.value = 0
    return
  }
  const max = Math.max(1, el.scrollHeight - el.clientHeight)
  readProgress.value = Math.min(100, Math.max(0, Math.round((el.scrollTop / max) * 100)))
}

function scrollMessages() {
  nextTick(() => {
    if (messageScroll.value) messageScroll.value.scrollTop = messageScroll.value.scrollHeight
  })
}

function openFilePicker() {
  if (!selectedLibraryId.value) {
    libraryFormOpen.value = true
    setMobilePane('library')
    ui.showToast('先建立一个资料库，再导入资料')
    return
  }
  fileInput.value?.click()
}

function onFileInput(event) {
  const files = Array.from(event.target.files || [])
  event.target.value = ''
  importFiles(files)
}

function onDragEnter(event) {
  event.preventDefault()
  dragDepth += 1
  dragActive.value = true
}

function onDragOver(event) {
  event.preventDefault()
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy'
}

function onDragLeave(event) {
  event.preventDefault()
  dragDepth = Math.max(0, dragDepth - 1)
  if (!dragDepth) dragActive.value = false
}

function onDrop(event) {
  event.preventDefault()
  dragDepth = 0
  dragActive.value = false
  importFiles(event.dataTransfer?.files)
}

async function importFiles(fileList) {
  if (importing.value) return
  if (!selectedLibraryId.value) {
    libraryFormOpen.value = true
    setMobilePane('library')
    return
  }
  const files = Array.from(fileList || [])
  const supported = files.filter((file) => allowedExtensions.has(extensionOf(file.name)))
  const skipped = files.length - supported.length
  if (!supported.length) return ui.showToast('没有可导入的支持格式文件')
  importing.value = true
  const failures = []
  try {
    for (let index = 0; index < supported.length; index += 1) {
      const file = supported[index]
      const localId = `local-${Date.now()}-${index}`
      const progressItem = {
        id: localId,
        filename: file.name,
        status: 'uploading',
        progress: 0,
        libraryId: selectedLibraryId.value,
        local: true,
      }
      liveImports.value = [progressItem, ...liveImports.value]
      importLabel.value = `上传中 ${index + 1}/${supported.length} · ${file.name}`
      await nextTick()
      try {
        const data = await new Promise((resolve, reject) => {
          const request = new XMLHttpRequest()
          request.open('POST', `/api/knowledge/libraries/${encodeURIComponent(progressItem.libraryId)}/imports?filename=${encodeURIComponent(file.name)}`)
          request.upload.addEventListener('progress', (event) => {
            if (event.lengthComputable) progressItem.progress = Math.round(event.loaded / event.total * 100)
          })
          request.upload.addEventListener('load', () => {
            progressItem.status = 'parsing'
            importLabel.value = `解析中 ${index + 1}/${supported.length} · ${file.name}`
          })
          request.addEventListener('load', () => {
            let payload = {}
            try { payload = JSON.parse(request.responseText || '{}') } catch { /* handled below */ }
            if (request.status < 200 || request.status >= 300) {
              const detail = payload.detail
              reject(new Error(typeof detail === 'string' ? detail : detail?.message || '上传或解析失败'))
            } else {
              resolve(payload)
            }
          })
          request.addEventListener('error', () => reject(new Error('网络错误，文件未能上传')))
          request.addEventListener('abort', () => reject(new Error('上传已中断')))
          request.send(file)
        })
        const item = data.import
        liveImports.value = liveImports.value.filter((entry) => entry.id !== localId)
        imports.value = [item, ...imports.value.filter((entry) => entry.id !== item.id)]
        reviewDrafts.value[item.id] = { title: item.title, tags: '' }
      } catch (error) {
        progressItem.status = 'failed'
        progressItem.error = error?.message || '上传或解析失败'
        failures.push(`${file.name}: ${error?.message || '上传失败'}`)
      }
    }
    await loadImports()
    if (failures.length) ui.showToast(failures[0])
    else ui.showToast(`已解析 ${supported.length} 份资料，请预览并确认入库${skipped ? `；跳过 ${skipped} 个不支持文件` : ''}`)
  } finally {
    importing.value = false
    importLabel.value = ''
  }
}

async function importFilesLegacy(fileList) {
  if (importing.value) return
  if (!selectedLibraryId.value) {
    libraryFormOpen.value = true
    setMobilePane('library')
    ui.showToast('先建立一个资料库，再导入资料')
    return
  }
  const files = Array.from(fileList || [])
  if (!files.length) return
  const supported = files.filter((file) => allowedExtensions.has(extensionOf(file.name)))
  const binaryExtensions = new Set(['pdf', 'docx', 'xlsx', 'pptx', 'rtf', 'odt'])
  if (!supported.length) {
    ui.showToast('当前支持 TXT、Markdown、CSV、JSON、HTML、PDF 与 Office 文档')
    return
  }
  const skipped = files.length - supported.length
  const failures = []
  let imported = 0
  let lastImportedId = null
  importing.value = true
  try {
    for (let index = 0; index < supported.length; index += 1) {
      const file = supported[index]
      importLabel.value = `正在解析 ${index + 1}/${supported.length} · ${file.name}`
      try {
      const extension = extensionOf(file.name)
      let data
      if (binaryExtensions.has(extension)) {
        const response = await fetch(
          `/api/knowledge/libraries/${encodeURIComponent(selectedLibraryId.value)}/files?filename=${encodeURIComponent(file.name)}`,
          { method: 'POST', body: file },
        )
        if (!response.ok) {
          const errData = await response.json().catch(() => ({}))
          const detail = errData.detail || errData.error || {}
          throw new Error(detail.message || detail.title || errData.detail || '导入失败')
        }
        data = await response.json()
      } else {
        const content = await file.text()
        if (!content.trim()) throw new Error('文件内容为空')
        data = await api(
          `/api/knowledge/libraries/${encodeURIComponent(selectedLibraryId.value)}/documents`,
          {
            method: 'POST',
            body: JSON.stringify({
              filename: file.name,
              title: file.name.replace(/\.[^.]+$/, ''),
              content,
              mime_type: file.type || null,
            }),
          },
        )
      }
        documents.value = [
          data.document,
          ...documents.value.filter((item) => item.id !== data.document.id),
        ]
        imported += 1
        lastImportedId = data.document.id
      } catch (error) {
        failures.push(`${file.name}：${error?.message || '导入失败'}`)
      }
    }
    if (imported) {
      await loadDocuments({ preserveDocument: false, selectFirst: false })
      const lastDocument = documents.value.find((item) => item.id === lastImportedId) || documents.value[0]
      if (lastDocument) await loadDocument(lastDocument)
      await loadStats()
    }
    if (failures.length) {
      ui.showToast(failures[0] + (failures.length > 1 ? `（另有 ${failures.length - 1} 个失败）` : ''))
    } else if (imported) {
      ui.showToast(`已导入 ${imported} 份资料并建立检索切片${skipped ? `，跳过 ${skipped} 个不支持文件` : ''}`)
    }
  } finally {
    importing.value = false
    importLabel.value = ''
  }
}

async function saveImportReview(item) {
  const draft = reviewDrafts.value[item.id] || {}
  const data = await api(`/api/knowledge/imports/${encodeURIComponent(item.id)}`, {
    method: 'PATCH',
    body: JSON.stringify({
      title: draft.title,
      tags: String(draft.tags || '').split(',').map((tag) => tag.trim()).filter(Boolean),
    }),
  })
  Object.assign(item, data.import)
}

async function confirmImport(item) {
  reviewingImportId.value = item.id
  try {
    await saveImportReview(item)
    const data = await api(`/api/knowledge/imports/${encodeURIComponent(item.id)}/confirm`, { method: 'POST' })
    item.status = 'indexed'
    item.document_id = data.document.id
    if (data.index_build?.id) {
      void pollImportedVectorBuild(data.index_build, data.document.id)
    }
    await loadDocuments({ preserveDocument: true })
    await loadStats()
    activeReviewImportId.value = null
    ui.showToast('资料已成功入库')
  } catch (error) {
    item.status = 'failed'
    item.error = error?.message || '确认入库失败'
    ui.showToast(error?.message || '确认入库失败')
  } finally {
    reviewingImportId.value = null
  }
}

async function pollImportedVectorBuild(initialBuild, documentId) {
  if (vectorBuildPollTimers.has(initialBuild.id)) return
  let build = initialBuild
  vectorBuildsByDocument.value = {
    ...vectorBuildsByDocument.value,
    [documentId]: build,
  }

  while (!['completed', 'failed'].includes(build.status)) {
    await new Promise((resolve) => {
      const timer = window.setTimeout(resolve, 10000)
      vectorBuildPollTimers.set(initialBuild.id, timer)
    })
    if (!vectorBuildPollTimers.has(initialBuild.id)) return

    try {
      build = await api(`/api/knowledge/index-builds/${encodeURIComponent(initialBuild.id)}`)
      vectorBuildsByDocument.value = {
        ...vectorBuildsByDocument.value,
        [documentId]: build,
      }
    } catch (error) {
      if (!vectorBuildPollTimers.has(initialBuild.id)) return
      continue
    }
    if (!vectorBuildPollTimers.has(initialBuild.id)) return
  }

  vectorBuildPollTimers.delete(initialBuild.id)
  await loadDocuments({ preserveDocument: true, selectFirst: false })
  await loadStats()
}

function openImportReview(item) {
  if (!reviewDrafts.value[item.id]) {
    reviewDrafts.value[item.id] = { title: item.title || item.filename, tags: (item.tags || []).join(', ') }
  }
  activeReviewImportId.value = item.id
  nextTick(() => reviewTitleInput.value?.focus())
}

function closeImportReview() {
  if (reviewingImportId.value === activeReviewImportId.value) return
  activeReviewImportId.value = null
}

async function cancelImport(item) {
  if (item.local) {
    liveImports.value = liveImports.value.filter((entry) => entry.id !== item.id)
    return
  }
  try {
    await api(`/api/knowledge/imports/${encodeURIComponent(item.id)}`, { method: 'DELETE' })
    imports.value = imports.value.filter((entry) => entry.id !== item.id)
  } catch (error) {
    ui.showToast(error?.message || '取消导入失败')
  }
}

async function submitSearch() {
  const query = searchQuery.value.trim()
  if (!query) {
    searchResults.value = []
    searchSubmitted.value = false
    return
  }
  searching.value = true
  searchError.value = ''
  searchSubmitted.value = true
  try {
    const params = new URLSearchParams({ q: query, limit: '50' })
    if (searchScope.value === 'library' && selectedLibraryId.value) {
      params.set('library_id', selectedLibraryId.value)
    }
    if (searchScope.value === 'document' && activeDocument.value?.id) {
      params.set('document_id', activeDocument.value.id)
    }
    if (searchTags.value.trim()) params.set('tags', searchTags.value.trim())
    if (searchSourceType.value) params.set('source_type', searchSourceType.value)
    if (searchMimeType.value) params.set('mime_type', searchMimeType.value)
    if (searchAnalyzeIntent.value) params.set('analyze_intent', 'true')
    const data = await api(`/api/knowledge/search?${params}`)
    retrievalInfo.value = data.retrieval?.vector_enabled
      ? `混合检索 · BM25 ${data.retrieval.bm25_candidates || 0} · 向量 ${data.retrieval.vector_candidates || 0}`
      : '当前仅使用 BM25；安装并加载 Qwen3-Embedding-4B 后可启用语义召回'
    if (data.intent?.status === 'applied') retrievalInfo.value += ' · 已应用意图筛选'
    if (data.intent?.status === 'fallback') retrievalInfo.value += ' · 意图分析失败，已按原条件检索'
    const bestByDocument = new Map()
    for (const result of data.results || []) {
      const current = bestByDocument.get(result.document.id)
      if (!current || result.score > current.score) bestByDocument.set(result.document.id, result)
    }
    searchResults.value = [...bestByDocument.values()].sort((a, b) => b.score - a.score).slice(0, 5)
  } catch (error) {
    searchResults.value = []
    searchError.value = error?.message || '检索失败'
    retrievalInfo.value = ''
  } finally {
    searching.value = false
  }
}

async function refreshIndexTasks() {
  try {
    const data = await api('/api/knowledge/index-builds')
    indexTasks.value = data.builds || []
  } catch { /* retry on the next refresh */ }
}

async function retryIndexTask(task) {
  if (retryingIndexTaskId.value) return
  retryingIndexTaskId.value = task.id
  try {
    await api(`/api/knowledge/index-builds/${encodeURIComponent(task.id)}/retry`, { method: 'POST' })
    await refreshIndexTasks()
  } catch (error) {
    ui.showToast(error?.message || '索引任务重试失败')
  } finally {
    retryingIndexTaskId.value = null
  }
}

async function refreshIndexDocuments() {
  const data = await api('/api/knowledge/documents')
  indexDocuments.value = data.documents || []
  if (selectedLibraryId.value) {
    documents.value = indexDocuments.value.filter((item) => item.library_id === selectedLibraryId.value)
  }
}

function isIndexableDocument(document) {
  return ['ready', 'indexed'].includes(document.status) && document.chunk_count > 0
}

async function openIndexBuildDialog() {
  if (indexBuildBusy.value) return
  indexDialogOpen.value = true
  indexDialogLoading.value = true
  indexDialogError.value = ''
  try {
    await refreshIndexDocuments()
    const failedBuild = indexDocuments.value.find(
      (item) => item.index_build_status === 'failed' && item.index_build_id,
    )
    selectedIndexDocumentIds.value = failedBuild
      ? indexDocuments.value
        .filter((item) => item.index_build_id === failedBuild.index_build_id)
        .map((item) => item.id)
      : indexDocuments.value
        .filter((item) => isIndexableDocument(item) && item.vector_chunk_count < item.chunk_count)
        .map((item) => item.id)
  } catch (error) {
    indexDialogError.value = error?.message || '读取资料索引状态失败'
  } finally {
    indexDialogLoading.value = false
  }
}

function toggleIndexDocument(documentId) {
  selectedIndexDocumentIds.value = selectedIndexDocumentIds.value.includes(documentId)
    ? selectedIndexDocumentIds.value.filter((item) => item !== documentId)
    : [...selectedIndexDocumentIds.value, documentId]
}

function selectVisibleIndexDocuments() {
  const visibleIds = filteredIndexDocuments.value
    .filter(isIndexableDocument)
    .filter((item) => item.vector_chunk_count < item.chunk_count)
    .map((item) => item.id)
  const selected = new Set(selectedIndexDocumentIds.value)
  visibleIds.forEach((id) => selected.add(id))
  selectedIndexDocumentIds.value = [...selected]
}

function selectAllIncompleteIndexDocuments() {
  selectedIndexDocumentIds.value = indexDocuments.value
    .filter(isIndexableDocument)
    .filter((item) => item.vector_chunk_count < item.chunk_count)
    .map((item) => item.id)
}

async function buildSelectedIndexes() {
  if (indexBuildBusy.value || !selectedIndexDocumentIds.value.length) return
  indexBuildBusy.value = true
  indexDialogError.value = ''
  try {
    const selectedDocuments = indexDocuments.value.filter((item) => selectedIndexDocumentIds.value.includes(item.id))
    const failedBuildIds = [...new Set(selectedDocuments
      .filter((item) => item.index_build_status === 'failed' && item.index_build_id)
      .map((item) => item.index_build_id))]
    const resumeBuildId = failedBuildIds.length === 1 && selectedDocuments.every(
      (item) => item.index_build_id === failedBuildIds[0] && item.index_build_status === 'failed',
    ) ? failedBuildIds[0] : null
    if (failedBuildIds.length && !resumeBuildId) {
      indexDialogError.value = '请先单独选择同一中断任务中的资料，以便从已完成进度继续。'
      return
    }
    const started = resumeBuildId
      ? await api(`/api/knowledge/index-builds/${encodeURIComponent(resumeBuildId)}/retry`, { method: 'POST' })
      : await api('/api/knowledge/index-builds', {
        method: 'POST',
        body: JSON.stringify({ document_ids: selectedIndexDocumentIds.value }),
      })
    indexBuild.value = started
    void refreshIndexTasks()
    for (const document of selectedDocuments) {
      vectorBuildsByDocument.value = {
        ...vectorBuildsByDocument.value,
        [document.id]: { ...started, completed: started.completed || 0, total: started.total || document.chunk_count },
      }
    }
    while (indexBuild.value && !['completed', 'failed'].includes(indexBuild.value.status)) {
      await new Promise((resolve) => setTimeout(resolve, 10000))
      const [build, docs] = await Promise.all([
        api(`/api/knowledge/index-builds/${encodeURIComponent(started.id)}`),
        api('/api/knowledge/documents'),
      ])
      indexBuild.value = build
      for (const document of selectedDocuments) {
        vectorBuildsByDocument.value = {
          ...vectorBuildsByDocument.value,
          [document.id]: build,
        }
      }
      indexDocuments.value = docs.documents || []
      if (selectedLibraryId.value) {
        documents.value = indexDocuments.value.filter((item) => item.library_id === selectedLibraryId.value)
      }
    }
    await refreshIndexDocuments()
    if (indexBuild.value.status === 'failed') {
      indexDialogError.value = indexBuild.value.error || '向量索引构建失败；未完成的资料可以重新勾选后再试'
    } else {
      selectedIndexDocumentIds.value = []
    }
  } catch (error) {
    indexDialogError.value = error?.message || '无法启动向量索引构建'
  } finally {
    indexBuildBusy.value = false
  }
}

async function retryVectorIndex() {
  if (indexBuildBusy.value || !indexBuild.value?.id) return
  indexBuildBusy.value = true
  searchError.value = ''
  try {
    const resumed = await api(`/api/knowledge/index-builds/${encodeURIComponent(indexBuild.value.id)}/retry`, {
      method: 'POST',
    })
    indexBuild.value = resumed
    while (indexBuild.value && !['completed', 'failed'].includes(indexBuild.value.status)) {
      await new Promise((resolve) => setTimeout(resolve, 10000))
      indexBuild.value = await api(`/api/knowledge/index-builds/${encodeURIComponent(resumed.id)}`)
    }
    if (indexBuild.value.status === 'failed') searchError.value = indexBuild.value.error || '向量索引重建失败'
  } catch (error) {
    searchError.value = error?.message || '无法恢复向量索引重建'
  } finally {
    indexBuildBusy.value = false
  }
}

async function setSearchScope(scope) {
  if (scope === 'document' && !activeDocument.value?.id) return
  searchScope.value = scope
  if (searchSubmitted.value) await submitSearch()
}

function toggleAskScope() {
  askAcrossLibraries.value = !askAcrossLibraries.value
  const session = askSessions.value.find((item) => item.id === activeAskSessionId.value)
  if (session) {
    session.acrossLibraries = askAcrossLibraries.value
    persistAskSessions()
  }
}

async function jumpToSource(source, { switchPane = true, query = '' } = {}) {
  if (!source?.document?.id || !source?.chunk) return
  const targetLibraryId = source.library?.id || selectedLibraryId.value
  if (targetLibraryId && targetLibraryId !== selectedLibraryId.value) {
    selectedLibraryId.value = targetLibraryId
    selectedDocId.value = null
    selectedDocument.value = null
    highlightRange.value = null
    await loadDocuments({ preserveDocument: false, selectFirst: false })
  }
  await loadDocument(
    { id: source.document.id },
    {
      switchPane,
      range: {
        start: Number(source.chunk.start_offset) || 0,
        end: Number(source.chunk.end_offset) || 0,
        keywords: queryHighlightTerms(query, source.matched_terms || []),
      },
      page: Number(source.chunk.page_numbers?.[0]) || null,
    },
  )
}

function askFromSearch() {
  if (!searchQuery.value.trim()) return
  askDraft.value = `请基于资料解释：${searchQuery.value.trim()}`
  setRailMode('ask')
  focusAsk()
}

function useSuggestion(text) {
  askDraft.value = text
  focusAsk()
}

function userRequestedMarkdown(index) {
  for (let i = index - 1; i >= 0; i -= 1) {
    const message = askMessages.value[i]
    if (message.role !== 'user') continue
    const question = String(message.content || '')
    if (/\bmarkdown\b|\bmd\b/i.test(question) && /(?:format|markdown|md)/i.test(question)) {
      return !/(?:without|don't use|do not use|no markdown)/i.test(question)
    }
    if (/(?:格式|语法)/.test(question) && /(?:markdown|md)/i.test(question)) {
      return !/(?:不要|无需|不用|不需要|别用|禁止)/.test(question)
    }
    return false
  }
  return false
}

function plainTextAnswer(content, index) {
  const value = String(content || '')
  if (userRequestedMarkdown(index)) return value
  return value
    .replace(/^\s*```[^\n]*\n?/gm, '')
    .replace(/^\s*#{1,6}\s+/gm, '')
    .replace(/^\s*>+\s?/gm, '')
    .replace(/^\s*(?:[-+*]|\d+[.)])\s+/gm, '')
    .replace(/^\s*(?:\|?\s*:?-{3,}:?\s*\|?\s*)+$/gm, '')
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '$1 ($2)')
    .replace(/\*\*(.*?)\*\*|__(.*?)__/gs, '$1$2')
    .replace(/\*(.*?)\*|_(.*?)_/gs, '$1$2')
    .replace(/~~(.*?)~~/gs, '$1')
    .replace(/`{1,3}/g, '')
    .replace(/^\s*\|\s*/gm, '')
    .replace(/\s*\|\s*/g, '；')
    .replace(/^\s*[-*_]{3,}\s*$/gm, '')
}

function citationParts(content) {
  const parts = []
  const pattern = /\[(\d+)\]/g
  const value = String(content || '')
  let lastIndex = 0
  let match = pattern.exec(value)
  while (match) {
    if (match.index > lastIndex) {
      parts.push({ type: 'text', text: value.slice(lastIndex, match.index) })
    }
    parts.push({ type: 'citation', number: Number(match[1]), index: Number(match[1]) - 1 })
    lastIndex = match.index + match[0].length
    match = pattern.exec(value)
  }
  if (lastIndex < value.length) parts.push({ type: 'text', text: value.slice(lastIndex) })
  return parts
}

async function openCitation(message, index) {
  const source = message.sources?.[index]
  if (!source) return
  const messageIndex = askMessages.value.indexOf(message)
  const userMessage = askMessages.value.slice(0, messageIndex).reverse().find((item) => item.role === 'user')
  if (userMessage) await jumpToSource(source, { query: userMessage.content })
}

const retrievalStageLabels = {
  intent: '意图与筛选条件',
  filter: '资料范围过滤',
  bm25: 'BM25 关键词召回',
  vector: '向量语义召回',
  fusion: 'RRF 排名融合',
}

function retrievalStageStatus(status) {
  return ({
    running: '处理中',
    complete: '完成',
    fallback: 'BM25 降级',
    skipped: '未启用',
  })[status] || status || ''
}

function retrievalStageDetail(progress) {
  if (progress.stage === 'filter' && progress.candidate_chunks != null) {
    return `${progress.candidate_chunks} 个候选切块`
  }
  if (progress.stage === 'bm25' && progress.candidates != null) {
    return `${progress.candidates} 条关键词候选`
  }
  if (progress.stage === 'vector' && progress.candidates != null) {
    return progress.candidates ? `${progress.candidates} 条语义候选` : '没有可用的向量候选'
  }
  if (progress.stage === 'fusion' && progress.candidates != null) {
    return `${progress.candidates} 条合并候选 · RRF (k=${progress.rrf_k || 60})`
  }
  if (progress.stage === 'intent') {
    if (progress.status === 'skipped') return '沿用手动筛选条件'
    const result = progress.result?.status
    if (result === 'applied') return '已应用识别到的筛选条件'
    if (result === 'low_confidence') return '置信度较低，沿用原筛选条件'
    if (result === 'fallback') return '分析失败，沿用原筛选条件'
    if (progress.status === 'running') return '正在分析筛选条件'
    return '使用当前筛选条件'
  }
  return ''
}

function applyRetrievalProgress(message, progress) {
  const steps = message.retrievalSteps || (message.retrievalSteps = [])
  const step = {
    ...progress,
    label: retrievalStageLabels[progress.stage] || progress.stage,
    detail: retrievalStageDetail(progress),
  }
  const index = steps.findIndex((item) => item.stage === progress.stage)
  if (index < 0) steps.push(step)
  else steps[index] = step
}

async function submitAsk() {
  const question = askDraft.value.trim()
  if (!question || askBusy.value) return
  if (!stats.value.documents) {
    ui.showToast('知识库还没有可检索的资料')
    return
  }
  if (!activeAskSessionId.value) {
    const session = {
      id: crypto.randomUUID(), title: question.slice(0, 48), createdAt: Date.now(),
      updatedAt: Date.now(), libraryId: selectedLibraryId.value,
      acrossLibraries: askAcrossLibraries.value, messages: [],
    }
    askSessions.value.unshift(session)
    activeAskSessionId.value = session.id
  }
  const session = askSessions.value.find((item) => item.id === activeAskSessionId.value)
  if (session && session.messages.length === 0) session.title = question.slice(0, 48)
  if (session) {
    session.libraryId = selectedLibraryId.value
    session.acrossLibraries = askAcrossLibraries.value
  }
  askDraft.value = ''
  askError.value = ''
  askMessages.value.push({ role: 'user', content: question })
  askMessages.value.push({
    role: 'assistant',
    content: '',
    sources: [],
    retrievalSteps: [],
    model: '',
    error: '',
  })
  const assistantIndex = askMessages.value.length - 1
  const assistant = askMessages.value[assistantIndex]
  saveActiveAskSession()
  askBusy.value = true
  scrollMessages()
  const controller = new AbortController()
  askAbortController = controller
  try {
    await streamSSE(
      '/api/knowledge/ask/stream',
      {
        question,
        library_id: askAcrossLibraries.value ? null : selectedLibraryId.value,
        top_k: 6,
        tags: searchTags.value.split(',').map((tag) => tag.trim()).filter(Boolean),
        source_type: searchSourceType.value || null,
        mime_type: searchMimeType.value || null,
        analyze_intent: searchAnalyzeIntent.value,
      },
      (event) => {
        if (event.progress) {
          applyRetrievalProgress(assistant, event.progress)
          saveActiveAskSession()
          scrollMessages()
        }
        if (event.meta) {
          assistant.sources = event.meta.sources || []
          assistant.model = event.meta.model || ''
          assistant.retrieval = event.meta.retrieval || null
          assistant.intent = event.meta.intent || null
          saveActiveAskSession()
          scrollMessages()
        }
        if (typeof event.delta === 'string') {
          assistant.content += event.delta
          saveActiveAskSession()
          scrollMessages()
        }
        if (event.error) {
          assistant.error = event.error.message || '回答生成失败'
          saveActiveAskSession()
        }
      },
      { signal: controller.signal },
    )
  } catch (error) {
    if (error?.name === 'AbortError') {
      if (!assistant.content) assistant.content = '已停止生成。'
    } else {
      assistant.error = error?.message || '问答失败'
      askError.value = assistant.error
    }
  } finally {
    askBusy.value = false
    askAbortController = null
    saveActiveAskSession()
    scrollMessages()
  }
}

function stopAsk() {
  askAbortController?.abort()
}

function retryLastAsk() {
  const lastUser = [...askMessages.value].reverse().find((message) => message.role === 'user')
  if (!lastUser) return
  askDraft.value = lastUser.content
  focusAsk()
}

function onKeydown(event) {
  if (event.key === 'Escape' && activeReviewImportId.value) {
    event.preventDefault()
    closeImportReview()
    return
  }
  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && askDraft.value.trim()) {
    event.preventDefault()
    submitAsk()
    return
  }
  if (event.altKey && ['1', '2', '3'].includes(event.key)) {
    event.preventDefault()
    setMobilePane({ '1': 'library', '2': 'reader', '3': 'ask' }[event.key])
    return
  }
  const tag = String(event.target?.tagName || '').toLowerCase()
  const editing = ['input', 'textarea', 'select'].includes(tag) || event.target?.isContentEditable
  if (!editing && event.key === '/') {
    event.preventDefault()
    focusSearch()
  }
}

onMounted(() => {
  try {
    const saved = JSON.parse(localStorage.getItem(ASK_HISTORY_KEY) || '[]')
    askSessions.value = Array.isArray(saved) ? saved : []
    const latest = askSessions.value[0]
    if (latest) {
      activeAskSessionId.value = latest.id
      askMessages.value = latest.messages || []
      askAcrossLibraries.value = Boolean(latest.acrossLibraries)
    }
  } catch (error) {
    askSessions.value = []
  }
  loadAll()
  void refreshIndexTasks()
  indexTaskRefreshTimer = window.setInterval(refreshIndexTasks, 10000)
  window.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  askAbortController?.abort()
  vectorBuildPollTimers.forEach((timer) => window.clearTimeout(timer))
  vectorBuildPollTimers.clear()
  if (indexTaskRefreshTimer) window.clearInterval(indexTaskRefreshTimer)
  clearDeleteArms()
  window.removeEventListener('keydown', onKeydown)
})</script>

<template>
  <div
    class="kb-ws"
    :data-pane="mobilePane"
    @dragenter="onDragEnter"
    @dragover="onDragOver"
    @dragleave="onDragLeave"
    @drop="onDrop"
  >
    <header class="kb-topbar">
      <button class="kb-back" type="button" aria-label="返回工作台" title="返回工作台" @click="ui.goHome">
        <ArrowLeft :size="18" />
      </button>
      <span class="kb-topbar-rule"></span>
      <div class="kb-title-group">
        <span class="kb-eyebrow"><Hash :size="11" /> INDEX / KNOWLEDGE</span>
        <div class="kb-topbar-title">
          <span class="kb-live-dot"></span>
          <h1>{{ activeLibrary?.name || '资料工作台' }}</h1>
          <span v-if="activeLibrary" class="kb-topbar-sub">{{ activeLibrary.description || '本地资料索引' }}</span>
        </div>
      </div>
      <div class="kb-topbar-metrics">
        <span><strong>{{ formatNumber(stats.documents) }}</strong> 资料</span>
        <span><strong>{{ formatNumber(stats.chunks) }}</strong> 切片</span>
        <span><strong>{{ formatNumber(stats.characters) }}</strong> 字符</span>
      </div>
      <button
        class="kb-icon-btn kb-rail-toggle"
        type="button"
        :aria-label="railCollapsed ? '展开检索轨道' : '收起检索轨道'"
        :title="railCollapsed ? '展开检索轨道' : '收起检索轨道'"
        @click="toggleRail"
      >
        <PanelRightOpen v-if="railCollapsed" :size="17" />
        <PanelRightClose v-else :size="17" />
      </button>
    </header>

    <nav class="kb-mobile-nav" aria-label="知识库页面切换">
      <button type="button" :class="{ active: mobilePane === 'library' }" @click="setMobilePane('library')">
        <LibraryBig :size="14" /><span>资料库</span><small>{{ libraries.length }}</small>
      </button>
      <button type="button" :class="{ active: mobilePane === 'reader' }" @click="setMobilePane('reader')">
        <BookOpenText :size="14" /><span>阅读</span><small>{{ activeDocument ? padIndex(activeDocumentIndex + 1) : '—' }}</small>
      </button>
      <button type="button" :class="{ active: mobilePane === 'ask' && railMode === 'search' }" @click="setRailMode('search')">
        <Search :size="14" /><span>检索</span><small>{{ searchResults.length }}</small>
      </button>
      <button type="button" :class="{ active: mobilePane === 'ask' && railMode === 'ask' }" @click="setRailMode('ask')">
        <Sparkles :size="14" /><span>问答</span><small>{{ totalAskSources }}</small>
      </button>
    </nav>

    <div class="kb-ws-body" :class="{ 'rail-collapsed': railCollapsed }" :style="splitStyle">
      <aside class="kb-library-pane">
        <div class="kb-pane-heading">
          <div>
            <span class="kb-section-code">01 / LIBRARIES</span>
            <h2>资料库</h2>
          </div>
          <button class="kb-icon-btn" type="button" aria-label="新建资料库" title="新建资料库" @click="libraryFormOpen = !libraryFormOpen">
            <X v-if="libraryFormOpen" :size="16" />
            <Plus v-else :size="16" />
          </button>
        </div>

        <form v-if="libraryFormOpen" class="kb-library-form" @submit.prevent="createLibrary">
          <label>
            <span>资料库名称</span>
            <input v-model="libraryDraft.name" maxlength="120" placeholder="例如：产品研究" autofocus />
          </label>
          <div class="kb-color-row" aria-label="资料库标记色">
            <button
              v-for="color in libraryColors"
              :key="color"
              class="kb-color-dot"
              :class="['color-' + color, { active: libraryDraft.color === color }]"
              type="button"
              :aria-label="color"
              @click="libraryDraft.color = color"
            ></button>
            <span>索引色</span>
          </div>
          <div class="kb-form-actions">
            <button type="button" @click="libraryFormOpen = false">取消</button>
            <button class="primary" type="submit" :disabled="librarySaving">
              <LoaderCircle v-if="librarySaving" class="spin" :size="13" />
              <Plus v-else :size="13" />
              {{ librarySaving ? '建立中' : '建立资料库' }}
            </button>
          </div>
        </form>

        <div class="kb-library-scroll">
          <div v-if="loading && !libraries.length" class="kb-inline-loading">
            <LoaderCircle class="spin" :size="16" /> 正在整理索引
          </div>
          <div v-else-if="!libraries.length" class="kb-library-empty">
            <FolderOpen :size="24" />
            <strong>还没有资料库</strong>
            <span>先划出一块主题空间。</span>
          </div>
          <button
            v-for="(library, index) in libraries"
            :key="library.id"
            class="kb-library-row"
            :class="['color-' + libraryColor(library.color), { active: library.id === selectedLibraryId }]"
            type="button"
            @click="selectLibrary(library)"
          >
            <span class="kb-library-index">{{ padIndex(index + 1) }}</span>
            <span class="kb-library-copy">
              <strong>{{ library.name }}</strong>
              <small>
                {{ library.document_count || 0 }} 份资料
                <span>·</span>
                {{ formatNumber(library.char_count) }} 字符
              </small>
            </span>
            <ChevronRight :size="14" class="kb-row-arrow" />
          </button>
        </div>

        <div class="kb-doc-heading">
          <div>
            <span class="kb-section-code">02 / DOCUMENTS</span>
            <h2>资料索引 <small>{{ documents.length }}</small></h2>
          </div>
          <button class="kb-icon-btn" type="button" aria-label="导入资料" title="导入资料" :disabled="importing" @click="openFilePicker">
            <LoaderCircle v-if="importing" class="spin" :size="15" />
            <FileUp v-else :size="15" />
          </button>
        </div>

        <section v-if="visibleImports.length" class="kb-import-queue" aria-label="资料导入状态">
          <article v-for="item in visibleImports" :key="item.id" class="kb-import-item">
            <header>
              <strong>{{ item.filename }}</strong>
              <span :class="'status-' + item.status">{{ ({ uploading: '上传中', parsing: '解析中', pending: '待确认', indexed: '已入库', failed: '失败' })[item.status] || item.status }}<template v-if="item.status === 'uploading' && item.progress"> · {{ item.progress }}%</template></span>
            </header>
            <p v-if="item.error" class="kb-import-error">{{ item.error }}</p>
            <div v-if="item.status === 'uploading'" class="kb-import-progress"><span :style="{ width: `${item.progress || 0}%` }"></span></div>
            <button v-if="item.status === 'pending' || (item.status === 'failed' && item.text)" type="button" class="kb-import-review-trigger" @click="openImportReview(item)">&#26597;&#30475;&#24182;&#30830;&#35748;</button>
            <button v-else-if="item.status !== 'indexed'" type="button" @click="cancelImport(item)">移除</button>
          </article>
        </section>

        <div class="kb-document-scroll">
          <div v-if="documentsLoading" class="kb-inline-loading compact"><LoaderCircle class="spin" :size="14" /> 读取资料</div>
          <div v-else-if="!selectedLibraryId" class="kb-muted-note">选择一个资料库开始阅读</div>
          <div v-else-if="!hasDocuments" class="kb-document-empty">
            <FileText :size="20" />
            <span>这里还没有资料</span>
            <button type="button" @click="openFilePicker"><Upload :size="12" />导入文件</button>
          </div>
          <button
            v-for="(document, index) in documents"
            :key="document.id"
            class="kb-doc-row"
            :class="{ active: document.id === selectedDocId }"
            type="button"
            @click="loadDocument(document)"
          >
            <span class="kb-doc-index">{{ padIndex(index + 1) }}</span>
            <span class="kb-doc-copy">
              <strong>{{ document.title }}</strong>
              <small>{{ fileKind(document.filename) }} · {{ formatBytes(document.size) }} · {{ document.chunk_count || 0 }} 切块</small>
              <span class="kb-doc-index-states">
                <span :class="'state-' + document.bm25_status">BM25 {{ document.bm25_chunk_count || 0 }}/{{ document.chunk_count || 0 }}</span>
                <span :class="'state-' + (vectorBuildsByDocument[document.id]?.status || document.index_build_status || document.vector_status)">
                  <template v-if="vectorBuildsByDocument[document.id]">
                    向量化 {{ vectorBuildsByDocument[document.id].completed || 0 }}/{{ vectorBuildsByDocument[document.id].total || 0 }}
                    <template v-if="vectorBuildsByDocument[document.id].status === 'queued'">排队中</template>
                    <template v-else-if="vectorBuildsByDocument[document.id].status === 'running'">构建中</template>
                    <template v-else-if="vectorBuildsByDocument[document.id].status === 'failed'">失败</template>
                    <template v-else>已完成</template>
                  </template>
                  <template v-else>
                    向量 {{ document.vector_chunk_count || 0 }}/{{ document.chunk_count || 0 }}
                    <template v-if="document.index_build_status === 'queued'">排队中</template>
                    <template v-else-if="document.index_build_status === 'running'">构建中</template>
                    <template v-else-if="document.index_build_status === 'failed'">失败</template>
                  </template>
                </span>
              </span>
            </span>
            <span class="kb-doc-state" :title="document.status">{{ document.status === 'ready' ? 'READY' : document.status }}</span>
          </button>
        </div>

        <footer class="kb-library-foot">
          <span>{{ stats.libraries }} LIBRARIES</span>
          <span>{{ formatNumber(stats.characters) }} CHARS</span>
        </footer>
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

      <main class="kb-reader-pane">

        <div v-if="readLoading" class="kb-reader-state"><LoaderCircle class="spin" :size="22" /><span>正在展开资料</span></div>
        <div v-else-if="readError" class="kb-reader-state error"><X :size="20" /><span>{{ readError }}</span><button type="button" @click="loadDocument({ id: selectedDocId })">重试</button></div>
        <div v-else-if="!activeDocument" class="kb-reader-state empty">
          <div class="kb-empty-glyph"><BookOpenText :size="28" /></div>
          <span class="kb-section-code">READING SURFACE</span>
          <h2>{{ selectedLibraryId ? '从左侧打开一份资料' : '建立你的第一块知识空间' }}</h2>
          <p>{{ selectedLibraryId ? '资料会被切成可检索片段，并在这里保持原文阅读。' : '资料库负责归档，检索轨道负责把问题送回原文。' }}</p>
          <button v-if="!selectedLibraryId" class="kb-primary-btn" type="button" @click="libraryFormOpen = true; setMobilePane('library')">
            <Plus :size="14" />新建资料库
          </button>
          <button v-else class="kb-secondary-btn" type="button" @click="openFilePicker"><Upload :size="14" />导入第一份资料</button>
        </div>

        <template v-else>
          <header class="kb-reader-head">
            <div class="kb-reader-filemark">
              <span>{{ fileKind(activeDocument.filename) }}</span>
              <i></i>
              <small>#{{ padIndex(activeDocumentIndex + 1) }}</small>
            </div>
            <div class="kb-reader-title-wrap">
              <input
                v-if="renaming"
                v-model="renameDraft"
                class="kb-rename-input"
                maxlength="240"
                @blur="saveRename"
                @keydown.enter.prevent="saveRename"
                @keydown.esc.prevent="renaming = false"
              />
              <h2 v-else @dblclick="startRename">{{ activeDocument.title }}</h2>
              <div class="kb-reader-meta">
                <span>{{ activeDocument.filename }}</span>
                <span>·</span>
                <span>{{ formatNumber(activeDocument.char_count) }} 字符</span>
                <span>·</span>
                <span>{{ activeDocument.chunk_count || 0 }} 个检索切片</span>
              </div>
            </div>
            <div class="kb-reader-actions">
              <button class="kb-icon-btn" type="button" aria-label="重命名资料" title="重命名" @click="startRename"><Pencil :size="15" /></button>
              <button class="kb-icon-btn danger" :class="{ armed: documentDeleteArmed }" type="button" aria-label="删除资料" :title="documentDeleteArmed ? '再次点击确认删除' : '删除资料'" @click="armDocumentDelete">
                <Trash2 :size="15" />
                <span v-if="documentDeleteArmed">确认</span>
              </button>
            </div>
          </header>

          <div ref="readerScroll" class="kb-reader-scroll" @scroll.passive="onReaderScroll">
              <article v-if="activeDocumentIsPdf && activeDocument.original_file_available" class="kb-paper kb-pdf-paper">
                <iframe :key="activePdfUrl" class="kb-pdf-frame" :src="activePdfUrl" :title="`${activeDocument.title} PDF 阅读器`"></iframe>
              </article>
              <article v-else class="kb-paper">
              <div class="kb-paper-rule">
                <span>{{ fileKind(activeDocument.filename) }}</span>
                <span>SOURCE / {{ activeDocument.id.slice(0, 8).toUpperCase() }}</span>
              </div>
              <div class="kb-paper-heading">
                <span class="kb-paper-number">{{ padIndex(activeDocumentIndex + 1) }}</span>
                <div>
                  <h1>{{ activeDocument.title }}</h1>
                  <p>正在读原文 · 命中片段会保留上下文与阅读位置</p>
                </div>
              </div>
              <div v-if="highlightedChunk" class="kb-located-banner">
                <Search :size="13" />
                <span>已定位检索片段</span>
                <small>字符 {{ highlightedChunk.start }}–{{ highlightedChunk.end }}</small>
                <button type="button" @click="highlightRange = null">收起标记</button>
              </div>

              <section v-for="block in displayBlocks" :key="block.index" class="kb-text-block" :class="{ located: block.hit }">
                <span class="kb-text-number">{{ padIndex(block.index + 1) }}</span>
                <pre v-if="block.hit"><span>{{ block.before }}</span><mark class="kb-block-hit"><template v-for="(part, partIndex) in highlightedTextParts(block.hit, highlightedChunk.keywords)" :key="partIndex"><mark v-if="part.hit" class="kb-keyword-hit">{{ part.text }}</mark><template v-else>{{ part.text }}</template></template></mark><span>{{ block.after }}</span></pre>
                <div v-else-if="activeDocumentIsMarkdown" class="kb-markdown-body md" v-html="renderMarkdown(block.text)"></div>
                <pre v-else>{{ block.text }}</pre>
              </section>
            </article>
          </div>

          <footer class="kb-reader-foot">
            <span>{{ readProgress }}% READ</span>
            <div class="kb-progress-track"><span :style="{ width: readProgress + '%' }"></span></div>
            <span>{{ padIndex(activeDocumentIndex + 1) }} / {{ padIndex(documents.length) }}</span>
          </footer>
        </template>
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

      <aside class="kb-rail" :class="{ collapsed: railCollapsed }">
        <div class="kb-rail-head">
          <div v-if="!railCollapsed" class="kb-rail-heading">
            <span class="kb-section-code">03 / RETRIEVAL</span>
            <div class="kb-rail-tabs" role="tablist" aria-label="知识库工具">
              <button type="button" role="tab" :aria-selected="railMode === 'search'" :class="{ active: railMode === 'search' }" @click="setRailMode('search')"><Search :size="13" />检索</button>
              <button type="button" role="tab" :aria-selected="railMode === 'ask'" :class="{ active: railMode === 'ask' }" @click="setRailMode('ask')"><Sparkles :size="13" />资料问答</button>
            </div>
          </div>
          <span v-else class="kb-rail-vertical">{{ railMode === 'search' ? 'SEARCH' : 'ASK' }}</span>
          <button class="kb-icon-btn" type="button" :aria-label="railCollapsed ? '展开' : '收起'" @click="toggleRail">
            <PanelRightOpen v-if="railCollapsed" :size="16" />
            <PanelRightClose v-else :size="16" />
          </button>
        </div>

        <div v-if="!railCollapsed" class="kb-rail-body">
          <div class="kb-rail-scroll">
            <section v-if="railMode === 'search'" class="kb-search-section">
              <div class="kb-rail-section-title">
                <span><Search :size="13" />全文检索</span>
              </div>
              <div class="kb-search-scope" role="group" aria-label="检索范围">
                <button type="button" :class="{ active: searchScope === 'library' }" :aria-pressed="searchScope === 'library'" :disabled="!selectedLibraryId" @click="setSearchScope('library')">当前资料库</button>
                <button type="button" :class="{ active: searchScope === 'all' }" :aria-pressed="searchScope === 'all'" @click="setSearchScope('all')">全部资料</button>
                <button type="button" :class="{ active: searchScope === 'document' }" :aria-pressed="searchScope === 'document'" :disabled="!activeDocument" :title="activeDocument ? `仅检索：${activeDocument.title}` : '请先打开一份资料'" @click="setSearchScope('document')">当前资料</button>
              </div>
              <form class="kb-search-form" @submit.prevent="submitSearch">
                <Search :size="14" />
                <input ref="searchInput" v-model="searchQuery" placeholder="在资料中找一个词" aria-label="全文检索">
                <button type="submit" :disabled="searching || !searchQuery.trim()" aria-label="开始检索">
                  <LoaderCircle v-if="searching" class="spin" :size="14" />
                  <CornerDownLeft v-else :size="14" />
                </button>
              </form>
              <div class="kb-search-filters">
                <input v-model="searchTags" aria-label="按标签过滤" placeholder="标签，逗号分隔">
                <AppSelect v-model="searchSourceType" :options="sourceTypeOptions" aria-label="按来源类型过滤" />
              </div>
              <div class="kb-mime-filter">
                <AppSelect v-model="searchMimeType" :options="mimeTypeOptions" aria-label="按文件类型过滤" />
              </div>
              <label class="kb-intent-toggle">
                <input v-model="searchAnalyzeIntent" type="checkbox">
                <span>按需分析问题中的筛选条件</span>
              </label>
              <div class="kb-index-build-row">
                <button class="kb-index-build-button" type="button" :disabled="indexBuildBusy" @click="openIndexBuildDialog">
                  <LoaderCircle v-if="indexBuildBusy" class="spin" :size="15" />
                  <span v-else>＋</span>
                  {{ indexBuildBusy ? `构建索引 ${indexBuild?.completed || 0}/${indexBuild?.total || 0}` : '构建索引' }}
                </button>
              </div>
              <div class="kb-search-meta">
                <span>{{ searchSubmitted ? `${searchResults.length} 份相关资料` : '按 / 聚焦检索' }}</span>
                <button v-if="searchQuery.trim()" type="button" @click="askFromSearch">转成问题 <ChevronRight :size="11" /></button>
              </div>
              <div v-if="retrievalInfo" class="kb-retrieval-info">{{ retrievalInfo }}</div>
              <div v-if="searchError" class="kb-inline-error">{{ searchError }}</div>
              <div v-else-if="searchSubmitted && !searchResults.length && !searching" class="kb-no-results">
                <span>没有命中片段</span>
                <small>试试更短的关键词，或切换到全部资料。</small>
              </div>
              <div v-else-if="searchResults.length" class="kb-search-results">
            <button v-for="(result, index) in searchResults" :key="result.chunk.id" class="kb-result-row" type="button" @click="jumpToSource(result, { query: searchQuery })">
                  <span class="kb-result-index">{{ padIndex(index + 1) }}</span>
                  <span class="kb-result-copy">
                    <span class="kb-result-title">{{ result.document.title }}<small>{{ formatScore(result.score) }}</small></span>
                    <span class="kb-result-snippet">{{ result.snippet }}</span>
                  <span class="kb-result-meta">{{ result.library.name }} · {{ fileKind(result.document.filename) }} · {{ result.chunk.page_numbers?.length ? `第 ${result.chunk.page_numbers.join('、')} 页` : `片段 ${result.chunk.ordinal + 1}` }}</span>
                  </span>
                  <Quote :size="13" class="kb-result-quote" />
                </button>
              </div>
              <div v-else-if="!searchSubmitted" class="kb-search-idle">
                <Search :size="19" />
                <strong>检索资料原文</strong>
                <span>{{ searchScope === 'document' ? (activeDocument?.title || '当前资料') : searchScope === 'all' ? '范围：全部资料' : `范围：${activeLibrary?.name || '当前资料库'}` }}</span>
              </div>
            </section>

            <section v-else class="kb-ask-section">
              <div class="kb-ask-toolbar">
                <div>
                  <span class="kb-section-code">KNOWLEDGE CHAT</span>
                  <strong>{{ askSessions.find((item) => item.id === activeAskSessionId)?.title || '新对话' }}</strong>
                </div>
                <div class="kb-ask-toolbar-actions">
                  <button class="kb-icon-btn" type="button" aria-label="新建对话" title="新建对话" :disabled="askBusy" @click="startAskSession"><MessageSquarePlus :size="15" /></button>
                  <button class="kb-icon-btn" type="button" aria-label="会话记录" title="会话记录" @click="askHistoryOpen = true"><PanelRightOpen :size="15" /></button>
                </div>
              </div>
              <div ref="messageScroll" class="kb-ask-stream">
                <div v-if="!askMessages.length" class="kb-ask-empty">
                  <div class="kb-ask-orbit"><span></span><Sparkles :size="18" /></div>
                  <strong>让答案落回资料</strong>
                  <p>答案会结合已入库资料生成，并附上可跳转的来源。</p>
                  <div class="kb-suggestions">
                    <button type="button" @click="useSuggestion('这份资料的核心结论是什么？')">核心结论</button>
                    <button type="button" @click="useSuggestion('把资料中的关键步骤整理成清单。')">整理步骤</button>
                    <button type="button" @click="useSuggestion('资料里有哪些值得继续追查的线索？')">追查线索</button>
                  </div>
                </div>

                <article v-for="(message, index) in askMessages" :key="index" class="kb-message" :class="message.role">
                  <template v-if="message.role === 'user'">
                    <div class="kb-message-avatar user" aria-label="用户"><UserRound :size="15" /></div>
                    <div class="kb-message-bubble user">{{ message.content }}</div>
                  </template>
                  <template v-else>
                    <div class="kb-message-avatar assistant" aria-label="资料助手"><Sparkles :size="15" /></div>
                    <div class="kb-message-bubble assistant">
                    <div class="kb-answer-head">
                      <span><Sparkles :size="13" />{{ message.model || '资料助手' }}</span>
                      <small v-if="message.sources.length">{{ message.sources.length }} 条来源</small>
                    </div>
                    <details v-if="message.retrievalSteps?.length" class="kb-retrieval-trace" :open="!message.content">
                      <summary>检索过程 <small>{{ message.retrieval?.vector_enabled ? 'BM25 + 向量' : 'BM25' }}</small></summary>
                      <div class="kb-retrieval-steps">
                        <div v-for="step in message.retrievalSteps" :key="step.stage" class="kb-retrieval-step" :class="step.status">
                          <span class="kb-retrieval-dot"></span>
                          <strong>{{ step.label }}</strong>
                          <small>{{ step.detail || retrievalStageStatus(step.status) }}</small>
                          <em>{{ retrievalStageStatus(step.status) }}</em>
                        </div>
                      </div>
                      <p v-if="message.retrievalSteps.some((step) => step.stage === 'fusion' && step.status === 'complete')" class="kb-retrieval-note">
                        BM25 与向量通道按排名等权累加，使用 RRF (k=60)。
                      </p>
                    </details>
                    <div v-if="message.content" class="kb-answer-copy">
                      <template v-for="(part, partIndex) in citationParts(plainTextAnswer(message.content, index))" :key="partIndex">
                        <button v-if="part.type === 'citation'" class="kb-citation" type="button" @click="openCitation(message, part.index)">[{{ part.number }}]</button>
                        <span v-else>{{ part.text }}</span>
                      </template>
                    </div>
                    <span v-else-if="askBusy && index === askMessages.length - 1" class="kb-thinking"><i></i><i></i><i></i> 正在检索与组织</span>
                    <div v-if="message.sources.length" class="kb-source-list">
                      <button v-for="(source, sourceIndex) in message.sources" :key="source.chunk.id" type="button" @click="openCitation(message, sourceIndex)">
                        <span>[{{ sourceIndex + 1 }}]</span>
                        <strong>{{ source.document.title }}</strong>
                        <small>{{ fileKind(source.document.filename) }} · {{ source.chunk.page_numbers?.length ? `第 ${source.chunk.page_numbers.join('、')} 页 · ` : `片段 ${source.chunk.ordinal + 1} · ` }}{{ source.snippet }}</small>
                        <em v-if="source.retrieval" class="kb-source-ranks">
                          {{ source.retrieval.bm25_rank ? `BM25 #${source.retrieval.bm25_rank}` : 'BM25 未命中' }} · {{ source.retrieval.vector_rank ? `向量 #${source.retrieval.vector_rank}` : '向量未命中' }}
                        </em>
                      </button>
                    </div>
                    <div v-if="message.error" class="kb-inline-error">
                      {{ message.error }}
                      <button type="button" @click="retryLastAsk">重新提问</button>
                    </div>
                    </div>
                  </template>
                </article>
              </div>

              <form class="kb-ask-composer" @submit.prevent="submitAsk">
                <div class="kb-ask-filters">
                  <input v-model="searchTags" aria-label="问答按标签过滤" placeholder="标签筛选">
                  <AppSelect v-model="searchSourceType" :options="askSourceTypeOptions" aria-label="问答按来源过滤" />
                </div>
                <textarea ref="askInput" v-model="askDraft" rows="2" maxlength="2000" placeholder="基于当前资料提问…" aria-label="基于资料提问"></textarea>
                <div class="kb-composer-foot">
                  <button class="kb-ask-scope" type="button" @click="toggleAskScope">{{ askAcrossLibraries ? '范围：全部资料' : `范围：${activeLibrary?.name || '当前资料库'}` }}</button>
                  <label class="kb-ask-filter-toggle" title="问答沿用上方标签与来源筛选">
                    <input v-model="searchAnalyzeIntent" type="checkbox"><span>意图筛选</span>
                  </label>
                  <span class="kb-composer-hint">Ctrl ↵</span>
                  <button v-if="askBusy" class="kb-stop-btn" type="button" aria-label="停止生成" @click="stopAsk"><CircleStop :size="15" /></button>
                  <button v-else class="kb-send-btn" type="submit" :disabled="!askDraft.trim() || !stats.documents" aria-label="发送问题"><Send :size="15" /></button>
                </div>
              </form>
            </section>
          </div>
        </div>
      </aside>
    </div>

    <Teleport to="body">
      <div v-if="askHistoryOpen" class="kb-history-overlay" @mousedown.self="askHistoryOpen = false">
        <aside class="kb-history-drawer" role="dialog" aria-modal="true" aria-labelledby="kb-history-title">
          <header>
            <div><span class="kb-section-code">SAVED CONVERSATIONS</span><h2 id="kb-history-title">问答记录</h2></div>
            <button class="kb-icon-btn" type="button" aria-label="关闭会话记录" @click="askHistoryOpen = false"><X :size="17" /></button>
          </header>
          <button class="kb-history-new" type="button" :disabled="askBusy" @click="startAskSession"><MessageSquarePlus :size="15" />新建对话</button>
          <div v-if="!askSessions.length" class="kb-history-empty">还没有保存的问答记录</div>
          <div v-else class="kb-history-list">
            <article v-for="session in askSessions" :key="session.id" class="kb-history-item" :class="{ active: activeAskSessionId === session.id }">
              <button class="kb-history-open" type="button" @click="openAskSession(session)">
                <strong>{{ session.title || '新对话' }}</strong>
                <small>{{ new Date(session.updatedAt).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) }} · {{ session.messages?.filter((message) => message.role === 'user').length || 0 }} 个问题</small>
              </button>
              <button class="kb-icon-btn danger" type="button" aria-label="删除会话" title="删除会话" :disabled="askBusy && activeAskSessionId === session.id" @click="deleteAskSession(session.id)"><Trash2 :size="14" /></button>
            </article>
          </div>
        </aside>
      </div>
    </Teleport>

    <input
      ref="fileInput"
      class="kb-file-input"
      type="file"
      multiple
      accept=".txt,.md,.markdown,.csv,.json,.html,.htm,.pdf,.docx,.xlsx,.pptx,.rtf,.odt,text/plain,text/markdown,text/csv,application/json,text/html,application/pdf"
      @change="onFileInput"
    >

    <div v-if="dragActive" class="kb-drop-layer" aria-live="polite">
      <div class="kb-drop-target">
        <FileUp :size="30" />
        <strong>把资料落到这里</strong>
        <span>TXT · Markdown · CSV · JSON · HTML</span>
        <small>导入后会立即切分并建立本地索引</small>
      </div>
    </div>

    <div v-if="importing" class="kb-import-status">
      <LoaderCircle class="spin" :size="14" />
      <span>{{ importLabel }}</span>
    </div>

    <Teleport to="body">
      <div v-if="indexTasks.length" class="kb-index-task-dock">
        <button class="kb-index-task-trigger" type="button" :aria-expanded="indexTaskPanelOpen" @click="indexTaskPanelOpen = true">
          <LoaderCircle v-if="indexTasks.some((task) => task.status === 'running')" class="spin" :size="15" />
          <BookOpenText v-else :size="15" />
          <span>{{ indexTasks.filter((task) => ['queued', 'running'].includes(task.status)).length }} 个索引任务</span>
          <ChevronRight :size="15" />
        </button>
        <div v-if="indexTaskPanelOpen" class="kb-index-task-overlay" @mousedown.self="indexTaskPanelOpen = false">
          <section class="kb-index-task-panel" role="dialog" aria-modal="true" aria-labelledby="kb-index-task-title">
            <header>
              <div><strong id="kb-index-task-title">索引构建进度</strong><span>{{ indexTasks.filter((task) => ['queued', 'running'].includes(task.status)).length }} 个进行中或排队任务</span></div>
              <button class="kb-icon-btn" type="button" aria-label="关闭索引进度" title="关闭" @click="indexTaskPanelOpen = false"><X :size="17" /></button>
            </header>
            <div class="kb-index-task-list">
              <article v-for="(task, taskIndex) in indexTasks" :key="task.id" class="kb-index-task-group">
                <div class="kb-index-task-heading">
                  <strong>{{ task.status === 'running' ? '正在处理' : task.status === 'queued' ? '等待处理' : '失败任务' }} · {{ taskIndex + 1 }}</strong>
                  <span :class="'state-' + task.status">{{ task.status === 'running' ? '构建中' : task.status === 'queued' ? '排队中' : '失败' }}</span>
                </div>
                <div v-for="document in task.documents || []" :key="document.id" class="kb-index-task-item">
                  <div class="kb-index-task-top">
                    <strong :title="document.title">{{ document.title }}</strong>
                    <span :class="'state-' + task.status">{{ task.status === 'running' ? '构建中' : task.status === 'queued' ? '排队中' : '失败' }}</span>
                  </div>
                  <div class="kb-index-task-progress"><i :style="{ width: (document.total ? Math.min(100, document.completed * 100 / document.total) : 0) + '%' }"></i></div>
                  <div class="kb-index-task-meta"><span>{{ document.completed }}/{{ document.total }} 个切块</span></div>
                </div>
                <small v-if="task.error" class="kb-index-error-text">{{ task.error }}</small>
                <div v-if="task.status === 'failed'" class="kb-index-task-meta kb-index-task-retry">
                  <span>已完成 {{ task.completed }}/{{ task.total }} 个切块</span>
                  <button type="button" :disabled="retryingIndexTaskId === task.id" @click="retryIndexTask(task)">{{ retryingIndexTaskId === task.id ? '提交中…' : '重试任务' }}</button>
                </div>
              </article>
            </div>
          </section>
        </div>
      </div>
      <div v-if="indexDialogOpen" class="kb-index-overlay" @mousedown.self="indexDialogOpen = false">
        <aside class="kb-index-dialog" role="dialog" aria-modal="true" aria-labelledby="kb-index-title">
          <header class="kb-index-head">
            <div>
              <h2 id="kb-index-title">构建向量索引</h2>
              <p>选择需要补建或重试的资料。BM25 在资料入库时自动建立；这里构建当前模型的向量索引。</p>
            </div>
            <button class="kb-icon-btn" type="button" aria-label="关闭"  @click="indexDialogOpen = false"><X :size="17" /></button>
          </header>
          <div class="kb-index-toolbar">
            <input v-model="indexDocumentFilter" type="search" aria-label="筛选资料" placeholder="按标题或资料库筛选" />
            <button type="button" @click="selectVisibleIndexDocuments">选择筛选结果</button>
            <button type="button" @click="selectAllIncompleteIndexDocuments">全选待构建</button>
            <button type="button" @click="selectedIndexDocumentIds = []">清空</button>
          </div>
          <div class="kb-index-columns" aria-hidden="true">
            <span>资料</span><span>切块</span><span>BM25</span><span>向量索引</span>
          </div>
          <div class="kb-index-list">
            <div v-if="indexDialogLoading" class="kb-inline-loading compact"><LoaderCircle class="spin" :size="14" />读取资料状态</div>
            <div v-else-if="!filteredIndexDocuments.length" class="kb-index-empty">没有符合筛选条件的资料</div>
            <label v-for="document in filteredIndexDocuments" :key="document.id" class="kb-index-document" :class="{ disabled: !isIndexableDocument(document) }">
              <input
                type="checkbox"
                :disabled="!isIndexableDocument(document) || indexBuildBusy"
                :checked="selectedIndexDocumentIds.includes(document.id)"
                @change="toggleIndexDocument(document.id)"
              />
              <span class="kb-index-document-name">
                <strong>{{ document.title }}</strong>
                <small>{{ document.library_name }} · {{ fileKind(document.filename) }}</small>
                <small v-if="document.index_build_error" class="kb-index-error-text">{{ document.index_build_error }}</small>
              </span>
              <span>{{ document.chunk_count || 0 }}</span>
              <span :class="'state-' + document.bm25_status">{{ document.bm25_status === 'ready' ? '已建' : '未完成' }} {{ document.bm25_chunk_count || 0 }}/{{ document.chunk_count || 0 }}</span>
              <span :class="'state-' + (document.index_build_status || document.vector_status)">
                <template v-if="document.index_build_status === 'queued'">排队中</template>
                <template v-else-if="document.index_build_status === 'running'">构建中</template>
                <template v-else-if="document.index_build_status === 'failed'">失败</template>
                <template v-else>{{ document.vector_status === 'ready' ? '已建' : '待构建' }}</template>
                {{ document.index_build_completed ?? document.vector_chunk_count ?? 0 }}/{{ document.index_build_total ?? document.chunk_count ?? 0 }}
              </span>
            </label>
          </div>
          <div v-if="indexDialogError" class="kb-index-error">{{ indexDialogError }}</div>
          <footer class="kb-index-actions">
            <span v-if="indexBuildBusy">向量切块 {{ indexBuild?.completed || 0 }}/{{ indexBuild?.total || 0 }}</span>
            <span v-else>已选 {{ selectedIndexDocumentIds.length }} 份资料 · {{ selectedIndexChunkCount }} 个待构建切块</span>
            <button type="button" @click="indexDialogOpen = false">关闭</button>
            <button type="button" class="primary" :disabled="indexBuildBusy || !selectedIndexDocumentIds.length" @click="buildSelectedIndexes">
              <LoaderCircle v-if="indexBuildBusy" class="spin" :size="14" />
              {{ indexBuildBusy ? '构建中' : '开始构建' }}
            </button>
          </footer>
        </aside>
      </div>
      <div v-if="activeReviewImport" class="kb-review-overlay" @mousedown.self="closeImportReview">
        <section class="kb-review-dialog" role="dialog" aria-modal="true" aria-labelledby="kb-review-title">
          <header class="kb-review-head">
            <div>
              <span class="kb-review-status">&#24453;&#30830;&#35748;&#20837;&#24211;</span>
              <h2 id="kb-review-title">&#30830;&#35748;&#36164;&#26009;&#20837;&#24211;</h2>
              <p>{{ activeReviewImport.filename }}</p>
            </div>
            <button class="kb-icon-btn" type="button" aria-label="&#20851;&#38381;" title="&#20851;&#38381;" @click="closeImportReview"><X :size="17" /></button>
          </header>
          <div class="kb-review-fields">
            <label>&#26631;&#39064;
              <input ref="reviewTitleInput" v-model="reviewDrafts[activeReviewImport.id].title" aria-label="&#36164;&#26009;&#26631;&#39064;" placeholder="&#36164;&#26009;&#26631;&#39064;" maxlength="240" />
            </label>
            <label>&#26631;&#31614;
              <input v-model="reviewDrafts[activeReviewImport.id].tags" aria-label="&#26631;&#31614;" placeholder="&#26631;&#31614;&#65292;&#29992;&#36887;&#21495;&#20998;&#38548;" />
            </label>
          </div>
          <div class="kb-review-preview-label"><strong>&#25991;&#26412;&#39044;&#35272;</strong><span>{{ formatNumber(activeReviewImport.text?.length || 0) }} &#23383;</span></div>
          <div class="kb-review-preview" v-html="renderMarkdown(activeReviewImport.text || '')"></div>
          <footer class="kb-review-actions">
            <button type="button" class="kb-review-cancel" :disabled="reviewingImportId === activeReviewImport.id" @click="cancelImport(activeReviewImport); closeImportReview()">&#21462;&#28040;&#23548;&#20837;</button>
            <span></span>
            <button type="button" class="kb-review-dismiss" :disabled="reviewingImportId === activeReviewImport.id" @click="closeImportReview">&#31245;&#21518;&#22788;&#29702;</button>
            <button type="button" class="kb-review-confirm" :disabled="reviewingImportId === activeReviewImport.id" @click="confirmImport(activeReviewImport)">
              <LoaderCircle v-if="reviewingImportId === activeReviewImport.id" class="spin" :size="14" />
              <span v-if="reviewingImportId === activeReviewImport.id">&#27491;&#22312;&#20837;&#24211;</span>
              <span v-else>&#30830;&#35748;&#20837;&#24211;</span>
            </button>
          </footer>
        </section>
      </div>
    </Teleport>
  </div>
</template>
