/**
 * diff 渲染辅助：把后端 `build_diff()` 的 `blocks` 摊平成可直接 `v-for` 的渲染行。
 *
 * 设计依据 `docs/DESIGN_DOCS_AGENT.md` §7.3 —— **diff 由后端计算，前端只负责渲染**。
 * 本模块不含任何 diff 算法，只做三件事：
 *   1. 把 `equal` 块折算成「… 省略 N 行 …」占位行（未变区折叠）；
 *   2. 按 `mode` / `changed_blocks` 决定差异视图还是全文视图（§7.3 第 4 步）；
 *   3. 给每个变更块补上中文标签、行数、段落下标等**纯展示**元数据。
 *
 * 纯函数、**不依赖 Vue**（可被单元测试直接 import）。
 *
 * 后端字段（`src/zhiji/agent/diff.py`，字段名不可猜）：
 *   equal    : { kind:'equal', old_range:[s,e], new_range:[s,e], omitted_lines:int }
 *   replace  : { kind:'replace', old_range, new_range, old_start, new_start,
 *                old_text, new_text, segments:[{ text, changed }] }
 *   insert   : 同上，old_text 为 ''、old_range 为 [i, i]
 *   delete   : 同上，new_text 为 ''、new_range 为 [i, i]、segments 为 []
 *   stats    : { changed_blocks, added_chars, removed_chars, old_lines, new_lines }
 */

/** 变更块数超过该阈值则切全文视图（与后端 `DIFF_FULL_MODE_THRESHOLD` 同值，设计 §12）。 */
export const DIFF_FULL_MODE_THRESHOLD = 8

/** 视图模式的中文名，供头部/徽标直接使用。 */
export const MODE_LABEL = Object.freeze({
  blocks: '差异视图',
  full: '全文视图',
})

/** 变更块的类型元数据：中文标签 + 语义色调（组件据此选 CSS 类）。 */
const KIND_META = Object.freeze({
  replace: { label: '替换', tone: 'replace' },
  insert: { label: '新增', tone: 'insert' },
  delete: { label: '删除', tone: 'delete' },
})

/**
 * 取安全整数：后端 JSON 里可能是字符串、null 或缺失。
 *
 * @param {unknown} value 原始值
 * @param {number} [fallback=0] 无法解析时的兜底值
 * @returns {number} 整数
 */
function toInt(value, fallback = 0) {
  const num = Number(value)
  return Number.isFinite(num) ? Math.trunc(num) : fallback
}

/**
 * 文本行数（空串算 0 行，与后端 `_count_lines` 口径一致）。
 *
 * @param {string} text 文本
 * @returns {number} 行数
 */
function countLines(text) {
  if (!text) return 0
  return String(text).replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n').length
}

/**
 * 读取 `old_range` / `new_range`（后端是 `[start, end)` 的段落下标二元组）。
 *
 * @param {object} block diff 块
 * @param {'old_range'|'new_range'} key 字段名
 * @returns {[number, number] | null} 规范化后的区间，缺失时返回 null
 */
function readRange(block, key) {
  const raw = block ? block[key] : null
  if (!Array.isArray(raw) || raw.length < 2) return null
  return [toInt(raw[0]), toInt(raw[1])]
}

/**
 * 未变区折叠占位文案。
 *
 * @param {number} lines 省略行数
 * @returns {string} 形如 `… 省略 42 行 …`
 */
export function omittedLabel(lines) {
  return `… 省略 ${toInt(lines)} 行 …`
}

/**
 * 决定最终视图模式：`mode === 'full'` 或变更块数超阈值 → 全文视图。
 *
 * @param {string} [mode='blocks'] 后端给的模式（`blocks` / `full`）
 * @param {object} [stats={}] diff 统计
 * @param {number} [threshold=DIFF_FULL_MODE_THRESHOLD] 阈值
 * @returns {'blocks'|'full'} 实际渲染模式
 */
export function resolveDiffMode(mode = 'blocks', stats = {}, threshold = DIFF_FULL_MODE_THRESHOLD) {
  if (mode === 'full') return 'full'
  return toInt(stats ? stats.changed_blocks : 0) > toInt(threshold, DIFF_FULL_MODE_THRESHOLD)
    ? 'full'
    : 'blocks'
}

/**
 * 构造一条「未变区折叠」行。
 *
 * @param {object} block `equal` 块
 * @param {number} index 原始下标（用作稳定 key）
 * @param {'blocks'|'full'} resolvedMode 当前视图模式
 * @returns {object} 渲染行
 */
function makeOmittedRow(block, index, resolvedMode) {
  const lines = toInt(block ? block.omitted_lines : 0)
  const oldRange = readRange(block, 'old_range')
  const newRange = readRange(block, 'new_range')
  let hint = ''
  if (resolvedMode === 'full' && newRange && newRange[1] > newRange[0]) {
    // 单段与多段分开表述，避免出现「第 1–1 段」这种读起来别扭的写法
    hint =
      newRange[1] - newRange[0] === 1
        ? `第 ${newRange[0] + 1} 段未变`
        : `第 ${newRange[0] + 1}–${newRange[1]} 段未变`
  }
  return {
    type: 'omitted',
    key: `omitted-${index}`,
    lines,
    label: omittedLabel(lines),
    hint,
    oldRange,
    newRange,
  }
}

/**
 * 行数标签：替换看新旧行数变化，新增/删除只看单侧。
 *
 * @param {string} kind 块类型
 * @param {number} oldLines 旧侧行数
 * @param {number} newLines 新侧行数
 * @returns {string} 展示用标签
 */
function lineLabel(kind, oldLines, newLines) {
  if (kind === 'insert') return `+${newLines} 行`
  if (kind === 'delete') return `−${oldLines} 行`
  return `${oldLines} 行 → ${newLines} 行`
}

/**
 * 段落下标标签（仅全文视图展示，帮助用户定位变更位置）。
 *
 * @param {[number, number] | null} oldRange 旧侧段落下标
 * @param {[number, number] | null} newRange 新侧段落下标
 * @param {string} kind 块类型
 * @returns {string} 形如 `¶8` / `插入 ¶9` / `删除 ¶9–10`
 */
function paragraphLabel(oldRange, newRange, kind) {
  if (kind === 'insert' && newRange) return `插入 ¶${newRange[0] + 1}`
  if (kind === 'delete' && oldRange) {
    return oldRange[1] - oldRange[0] > 1
      ? `删除 ¶${oldRange[0] + 1}–${oldRange[1]}`
      : `删除 ¶${oldRange[0] + 1}`
  }
  if (newRange) return `¶${newRange[0] + 1}`
  return ''
}

/**
 * 构造一条变更块渲染行。
 *
 * `segments` 只描述**新文本**的字符级变化，删除的内容已完整落在 `old_text` 里
 * （左列渲染），所以这里不需要也不允许重新拼 HTML（防注入，设计 §7.3）。
 *
 * @param {object} block 变更块
 * @param {number} index 原始下标
 * @param {'blocks'|'full'} resolvedMode 当前视图模式
 * @returns {object} 渲染行
 */
function makeChangedRow(block, index, resolvedMode) {
  const rawKind = block ? String(block.kind || '') : ''
  const kind = KIND_META[rawKind] ? rawKind : 'replace'
  const oldText = typeof block.old_text === 'string' ? block.old_text : ''
  const newText = typeof block.new_text === 'string' ? block.new_text : ''
  const segments = Array.isArray(block.segments)
    ? block.segments
        .filter((seg) => seg && typeof seg.text === 'string' && seg.text.length > 0)
        .map((seg) => ({ text: seg.text, changed: Boolean(seg.changed) }))
    : []
  const oldRange = readRange(block, 'old_range')
  const newRange = readRange(block, 'new_range')
  const oldLines = countLines(oldText)
  const newLines = countLines(newText)

  return {
    type: 'changed',
    key: `changed-${index}`,
    kind,
    tone: KIND_META[kind].tone,
    label: KIND_META[kind].label,
    oldText,
    newText,
    segments,
    oldLines,
    newLines,
    lineLabel: lineLabel(kind, oldLines, newLines),
    paragraph: resolvedMode === 'full' ? paragraphLabel(oldRange, newRange, kind) : '',
    oldRange,
    newRange,
  }
}

/**
 * `blocks` → 渲染行。
 *
 * 两种视图的差异（设计 §7.3 第 4 步）：
 * - `blocks`（差异视图）：**相邻未变区合并**成一条折叠行，视图只保留「变更 + 省略」，
 *   变更块密集时不至于被大量 1 行省略割碎；
 * - `full`（全文视图）：未变区**逐条保留**并补段落下标，构成完整文档时间轴；
 *   用于变更块 > 8 或用户主动「看全文」的场景。
 *
 * @param {Array<object>} blocks 后端 `diff_proposal.blocks`
 * @param {{mode?: string, stats?: object, threshold?: number}} [options] 选项
 * @returns {{mode: 'blocks'|'full', rows: Array<object>, changedCount: number}}
 *   渲染行数组（`type` 为 `omitted` 或 `changed`）
 */
export function buildDiffRows(blocks, options = {}) {
  const opts = options || {}
  const stats = opts.stats || {}
  const resolvedMode = resolveDiffMode(opts.mode, stats, opts.threshold)
  const list = Array.isArray(blocks) ? blocks : []
  const rows = []
  /** @type {object | null} 差异视图下待合并的未变区行 */
  let pending = null

  const flushPending = () => {
    if (!pending) return
    rows.push(pending)
    pending = null
  }

  list.forEach((block, index) => {
    if (!block || typeof block !== 'object') return

    // `equal`（以及任何未知 kind）都按「未变区」处理，绝不因为脏数据整屏炸掉
    if (!KIND_META[String(block.kind || '')]) {
      if (resolvedMode === 'full') {
        flushPending()
        rows.push(makeOmittedRow(block, index, resolvedMode))
        return
      }
      if (pending) {
        pending.lines += toInt(block.omitted_lines)
        pending.label = omittedLabel(pending.lines)
        const newRange = readRange(block, 'new_range')
        if (newRange && pending.newRange) pending.newRange = [pending.newRange[0], newRange[1]]
        const oldRange = readRange(block, 'old_range')
        if (oldRange && pending.oldRange) pending.oldRange = [pending.oldRange[0], oldRange[1]]
        return
      }
      pending = makeOmittedRow(block, index, resolvedMode)
      return
    }

    flushPending()
    rows.push(makeChangedRow(block, index, resolvedMode))
  })
  flushPending()

  return {
    mode: resolvedMode,
    rows,
    changedCount: rows.filter((row) => row.type === 'changed').length,
  }
}

/**
 * 归一化 `stats`，产出底部操作条要的字数统计。
 *
 * @param {object} [stats={}] 后端 `diff_proposal.stats`
 * @returns {{added: number, removed: number, changedBlocks: number, oldLines: number,
 *   newLines: number, deltaLabel: string, blockLabel: string}} 展示用统计
 */
export function summarizeStats(stats = {}) {
  const source = stats || {}
  const added = toInt(source.added_chars)
  const removed = toInt(source.removed_chars)
  const changedBlocks = toInt(source.changed_blocks)
  return {
    added,
    removed,
    changedBlocks,
    oldLines: toInt(source.old_lines),
    newLines: toInt(source.new_lines),
    deltaLabel: `+${added} / −${removed} 字`,
    blockLabel: `改 ${changedBlocks} 段`,
  }
}
