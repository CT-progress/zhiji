/**
 * Agent 面板的 chips 模板、SSE 事件名常量、以及「转待办」双开关。
 *
 * 设计依据 `docs/DESIGN_DOCS_AGENT.md` §6 / §7.2 / §13-1：
 * - 事件名与后端 `src/zhiji/agent/events.py` 的 `EventType` **逐字对应**，
 *   这里是前端侧唯一来源，组件里禁止裸写事件名字符串；
 * - chips 共 5 个，第 5 个「转待办」受双开关控制：后端 `GET /api/agent/config`
 *   返回 `todo_chip`，前端还有本文件的 `TODO_CHIP_ENABLED` 兜底（默认关闭）；
 * - 模板要能把「钉住的选区」文本拼进去（T15 传入 `useDocSelection.pinned`，
 *   本批次先用参数占位，传 null 即退化为全文口径）。
 *
 * 纯函数模块，不依赖 Vue。
 */

/** SSE 事件名常量（与后端 `EventType` 一一对应，设计 §6）。 */
export const EVENT = Object.freeze({
  RUN_START: 'run_start',
  STEP: 'step',
  DELTA: 'delta',
  TOOL_CALL: 'tool_call',
  TOOL_RESULT: 'tool_result',
  DIFF_PROPOSAL: 'diff_proposal',
  APPROVAL_REQUIRED: 'approval_required',
  ARTIFACT: 'artifact',
  FINAL: 'final',
  ERROR: 'error',
  DONE: 'done',
})

/**
 * 前端侧的「转待办」总开关（设计 §13-1 的双开关之一）。
 * 与后端 `agent_api.TODO_CHIP_ENABLED` 保持一致：M1 收尾已正式开启，5 个 chip 全部可见。
 * 若需回退，前后端两处常量一起改回 `false` 即可。
 */
export const TODO_CHIP_ENABLED = true

/** 拼进模板的选区引文上限，避免 chip 一点就把整篇文档塞进输入框。 */
export const SELECTION_QUOTE_LIMIT = 600

/**
 * 压平并截断选区文本，作为引文片段。
 *
 * @param {string} text 选区原文
 * @param {number} [limit=SELECTION_QUOTE_LIMIT] 上限字符数
 * @returns {string} 可直接嵌入模板的引文（无选区时为空串）
 */
function quote(text, limit = SELECTION_QUOTE_LIMIT) {
  const flat = String(text || '').replace(/\r\n/g, '\n').trim()
  if (!flat) return ''
  return flat.length > limit ? `${flat.slice(0, limit)}…` : flat
}

/**
 * 选区所在的段落描述，用于让 agent 知道「改哪一段」。
 *
 * @param {object | null} selection 钉住的选区快照（`{ text, blockIndex, ... }`）
 * @returns {string} 形如 `第 8 段` / `选中内容`
 */
function blockHint(selection) {
  const raw = selection ? selection.blockIndex : null
  const index = raw === null || raw === undefined ? Number.NaN : Number(raw)
  return Number.isFinite(index) && index >= 0 ? `第 ${index + 1} 段` : '选中内容'
}

/**
 * 5 个 chips 模板。`text(selection)` 是唯一的模板生成入口：
 * 有选区 → 带引文与段落定位；无选区 → 退化为全文口径。
 */
export const CHIP_TEMPLATES = Object.freeze([
  Object.freeze({
    id: 'summarize',
    label: '总结',
    hint: '一句话结论 + 要点 + 待确认问题',
    needsSelection: false,
    todo: false,
    text: (selection) => {
      const quoted = quote(selection ? selection.text : '')
      if (!quoted) {
        return '请总结这份文档：先给一句话结论，再列 3–6 条要点，最后列出需要我确认的问题。'
      }
      return [
        `请只针对我选中的${blockHint(selection)}做总结，不要扩写到全文：`,
        '',
        `「${quoted}」`,
        '',
        '输出：一句话结论 + 3 条要点 + 1 个需要确认的问题。',
      ].join('\n')
    },
  }),
  Object.freeze({
    id: 'polish',
    label: '润色',
    hint: '更克制、删掉重复表达',
    needsSelection: true,
    todo: false,
    text: (selection) => {
      const quoted = quote(selection ? selection.text : '')
      if (!quoted) {
        return '请润色全文：更克制、删掉重复表达、保持原有事实与结论不变，并说明改了哪几处。'
      }
      return [
        `请润色我选中的${blockHint(selection)}：更克制、删掉重复表达，事实与结论不变。`,
        '',
        `「${quoted}」`,
      ].join('\n')
    },
  }),
  Object.freeze({
    id: 'continue',
    label: '续写',
    hint: '顺着这段往下写',
    needsSelection: true,
    todo: false,
    text: (selection) => {
      const quoted = quote(selection ? selection.text : '')
      if (!quoted) {
        return '请接着文档末尾继续写下一段，保持现有语气与结构，先不要给出最终结论。'
      }
      return [
        `请接着我选中的${blockHint(selection)}继续往下写一段，语气与结构保持一致，先不要给出最终结论：`,
        '',
        `「${quoted}」`,
      ].join('\n')
    },
  }),
  Object.freeze({
    id: 'ask',
    label: '问答',
    hint: '只依据正文回答',
    needsSelection: false,
    todo: false,
    text: (selection) => {
      const quoted = quote(selection ? selection.text : '')
      if (!quoted) {
        return '关于这份文档，我的问题是：'
      }
      return [`关于我选中的${blockHint(selection)}：`, '', `「${quoted}」`, '', '我的问题是：'].join('\n')
    },
  }),
  Object.freeze({
    id: 'todo',
    label: '转待办',
    hint: '拆成可执行动作',
    needsSelection: true,
    todo: true,
    text: (selection) => {
      const quoted = quote(selection ? selection.text : '')
      if (!quoted) {
        return '请把这份文档里的行动项拆成待办：每条一句话、可执行，并给出建议的截止日期。'
      }
      return [
        `请把我选中的${blockHint(selection)}拆成待办：每条一句话、可执行，并给出建议的截止日期。`,
        '',
        `「${quoted}」`,
      ].join('\n')
    },
  }),
])

/**
 * 按 id 取 chip 模板。
 *
 * @param {string} id chip id
 * @returns {object | null} 模板对象，找不到返回 null
 */
export function findChip(id) {
  return CHIP_TEMPLATES.find((chip) => chip.id === id) || null
}

/**
 * 生成要填入输入框的文本（**只填不发**，发送由输入区的发送按钮负责）。
 *
 * @param {string | object} chipOrId chip 模板或其 id
 * @param {object | null} [selection=null] 钉住的选区快照
 * @returns {string} 模板文本；chip 非法时返回空串
 */
export function buildChipText(chipOrId, selection = null) {
  const chip = typeof chipOrId === 'string' ? findChip(chipOrId) : chipOrId
  if (!chip || typeof chip.text !== 'function') return ''
  return chip.text(selection || null)
}

/**
 * 当前应渲染的 chips：受「转待办」开关过滤。
 *
 * @param {{todoChip?: boolean}} [options] 开关覆盖（后端 config 传入）
 * @returns {Array<object>} 可见的 chip 模板数组
 */
export function visibleChips(options = {}) {
  const todoChip = options && options.todoChip !== undefined ? options.todoChip : TODO_CHIP_ENABLED
  return CHIP_TEMPLATES.filter((chip) => !chip.todo || Boolean(todoChip))
}

/**
 * 选区是否非空（决定 chips 走「带引文」还是「全文」口径）。
 *
 * @param {object | null} selection 钉住的选区快照
 * @returns {boolean} 是否已钉住有效选区
 */
export function hasSelection(selection) {
  return Boolean(selection && typeof selection.text === 'string' && selection.text.trim())
}
