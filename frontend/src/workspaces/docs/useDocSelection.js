/**
 * 选区钉住 + 应用 diff 后的坐标重映射（设计 §7.6）。
 *
 * **为什么不能读 textarea 的瞬时选区**：用户点进输入框的那一刻，textarea 的
 * `selectionStart` 就归零了。多轮对话里必须有一份「跨轮存活」的选区快照，
 * 所以这里维护 `pinned`：非空选择时写入 → 跨多轮存活 → 点 × / 重新选择 /
 * 切文档 / 重映射失败时清除。
 *
 * ---------------------------------------------------------------------------
 * ⚠️ **后端 `old_range` / `new_range` 是段落下标，不是字符偏移**
 *
 * `src/zhiji/agent/diff.py` 第 148-168 行用的是
 * `SequenceMatcher(None, old_blocks, new_blocks).get_opcodes()`，`i1/i2/j1/j2`
 * 是**段落列表**的下标；`docs/DESIGN_DOCS_AGENT.md` §7.6 里那段
 * `start += delta` 的伪代码把它当成字符偏移来平移，**算出来的位置是错的**，
 * 会把选区钉到完全不相干的一段文字上。
 *
 * 正确做法：先用 `splitBlocksWithSpans()` 把旧正文切成与后端 `split_blocks`
 * **语义严格一致**的段落列表，并记录每段在正文里的 `[start, end)` 字符区间，
 * 再用段落下标查到字符区间，最后按字符区间做平移。
 * **不要照着设计文档的伪代码改回来。**
 * ---------------------------------------------------------------------------
 *
 * 纯逻辑 + 一个 ref，不依赖任何组件。
 */

import { ref } from 'vue'
import { DIFF_FULL_MODE_THRESHOLD } from '../../lib/diffRender.js'

/** 与后端 `diff.py` 的 `_BLOCK_SEPARATOR` 一致：一个空行分隔两段。 */
const BLOCK_SEPARATOR = '\n\n'

/**
 * 统一换行符（与后端 `split_blocks` 的第一步一致）。
 *
 * @param {string} text 原始文本
 * @returns {string} 把 `\r\n` / `\r` 全部换成 `\n` 的文本
 */
function normalizeNewlines(text) {
  return String(text ?? '').replace(/\r\n/g, '\n').replace(/\r/g, '\n')
}

/**
 * 与后端 `split_blocks`（`src/zhiji/agent/diff.py` 第 51-63 行）语义一致的切分，
 * 额外记录每段在**归一化后全文**里的字符区间。
 *
 * 后端实现等价于：
 * ```python
 * normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
 * [b for b in normalized.split("\n\n") if b.strip()]
 * ```
 * 所以这里也做三件事：统一换行、去掉首尾换行、丢掉空白段。
 *
 * @param {string} text 正文
 * @returns {Array<{start: number, end: number, text: string}>} 段落及其字符区间
 */
export function splitBlocksWithSpans(text) {
  const normalized = normalizeNewlines(text).replace(/^\n+/, '').replace(/\n+$/, '')
  if (!normalized.trim()) return []

  const spans = []
  let cursor = 0
  for (;;) {
    const next = normalized.indexOf(BLOCK_SEPARATOR, cursor)
    const end = next < 0 ? normalized.length : next
    const body = normalized.slice(cursor, end)
    if (body.trim()) spans.push({ start: cursor, end, text: body })
    if (next < 0) break
    cursor = next + BLOCK_SEPARATOR.length
  }
  return spans
}

/**
 * 某个字符位置落在第几段（0 基），用于「第 7 段 · 146 字」这类定位文案。
 *
 * @param {string} content 正文
 * @param {number} position 字符位置
 * @returns {{blockIndex: number, blockCount: number}} 段落下标与总段数
 */
export function blockMetaAt(content, position) {
  const spans = splitBlocksWithSpans(content)
  if (!spans.length) return { blockIndex: 0, blockCount: 0 }
  const pos = Math.max(0, Math.trunc(Number(position) || 0))
  let index = spans.findIndex((span) => pos < span.end)
  if (index < 0) index = spans.length - 1
  return { blockIndex: index, blockCount: spans.length }
}

/**
 * 把 `blocks` 里的一个变更块折算成「旧正文里的字符区间 + 长度差」。
 *
 * `old_range` 是**段落下标**（见文件头注释）：`[i1, i2)` 表示旧段落列表的
 * 第 i1 段到第 i2-1 段；`insert` 块 `i1 === i2`（没有旧区间），`delete` 块
 * `new_text` 为空。
 *
 * **`delta` 必须补上边界分隔符**：`old_text` / `new_text` 是
 * `'\n\n'.join(slice)`，**不含**该切片与左右邻居之间的那个 `\n\n`
 * （`diff.py` 第 151-152 行）。所以段落数一变，正文实际增删的字符就比
 * `new_text.length - old_text.length` 多一个分隔符：
 * - 纯插入（旧侧 0 段）：正文多出「新文本 + 一个分隔符」→ `+2`
 * - 纯删除（新侧 0 段）：正文少掉「旧文本 + 一个分隔符」→ `-2`
 * - 替换（两侧都非空）：内部分隔符数由 `n-1` 变 `m-1`，已含在两侧文本长度里 → `0`
 *
 * 少这 2 个字符时，insert / delete 之后的选区会偏 2 格：要么靠后面的
 * 「文本唯一命中」兜回来（`updated` 被误标成 true），要么直接判不可靠。
 *
 * @param {object} block 后端 diff 块
 * @param {Array<{start: number, end: number}>} spans 旧正文的段落区间
 * @param {number} fallback 越界时的兜底字符位置（通常是旧正文长度）
 * @returns {{kind: string, oldCharStart: number, oldCharEnd: number, delta: number}|null}
 */
function toCharChange(block, spans, fallback) {
  if (!block || typeof block !== 'object') return null
  const range = Array.isArray(block.old_range) ? block.old_range : null
  if (!range || range.length < 2) return null

  const i1 = Math.max(0, Math.trunc(Number(range[0]) || 0))
  const i2 = Math.max(i1, Math.trunc(Number(range[1]) || 0))
  const oldCharStart = i1 < spans.length ? spans[i1].start : fallback
  const oldCharEnd = i2 > i1 && i2 - 1 < spans.length ? spans[i2 - 1].end : oldCharStart

  const oldCount = i2 - i1
  const newRange = Array.isArray(block.new_range) ? block.new_range : null
  const newCount = newRange && newRange.length >= 2
    ? Math.max(0, Math.trunc(Number(newRange[1]) || 0) - Math.trunc(Number(newRange[0]) || 0))
    : oldCount

  const baseDelta =
    String(block.new_text ?? '').length - String(block.old_text ?? '').length
  const boundaryDelta = (oldCount === 0 ? BLOCK_SEPARATOR.length : 0) -
    (newCount === 0 ? BLOCK_SEPARATOR.length : 0)

  return {
    kind: String(block.kind || ''),
    oldCharStart,
    oldCharEnd,
    delta: baseDelta + boundaryDelta,
  }
}

/**
 * 组装重映射结果（同时刷新段落下标，保证「第 N 段」跟着正文走）。
 *
 * @param {object} pinned 原钉住选区
 * @param {number} start 新起点
 * @param {number} end 新终点
 * @param {string} text 新选区文本
 * @param {boolean} updated 是否因正文变更而更新过
 * @param {string} content 新正文
 * @returns {object} 新的钉住选区
 */
function buildRemapped(pinned, start, end, text, updated, content) {
  const meta = blockMetaAt(content, start)
  return {
    start,
    end,
    text,
    blockIndex: meta.blockIndex,
    blockCount: meta.blockCount,
    pinnedDraftVersion: Number(pinned.pinnedDraftVersion) || 0,
    pinnedAt: Number(pinned.pinnedAt) || Date.now(),
    updated,
  }
}

/**
 * 应用 diff 后把钉住的选区平移到新正文的同一段内容上。
 *
 * 可靠性门槛（任一不满足就返回 `null`，调用方据此清除选区并提示用户）：
 * 1. `mode === 'full'`（全文视图 = 整篇被重写）→ 不可靠；
 * 2. **变更块数** > `DIFF_FULL_MODE_THRESHOLD`（8）→ 不可靠
 *    （注意：不是 `blocks` 总数，`equal` 块不影响可映射性）；
 * 3. 存在**跨选区边界**的 `delete` 块 → 不可靠；
 * 4. 平移后的文本取不出来 / 对不上 → 不可靠。
 *
 * @param {object|null} pinned 钉住的选区
 * @param {Array<object>} blocks 后端 `diff_proposal.blocks`
 * @param {string} oldContent 应用前的正文
 * @param {string} newContent 应用后的正文
 * @param {string} [mode='blocks'] 后端 `diff_proposal.mode`
 * @returns {object|null} 新的钉住选区；不可靠时返回 null
 */
export function remapSelection(pinned, blocks, oldContent, newContent, mode = 'blocks') {
  if (!pinned) return null
  if (mode === 'full') return null

  const list = Array.isArray(blocks) ? blocks : []
  if (!list.length) return null

  // 坐标必须建立在同一套换行口径上；正文含 \r 时归一化会改长度，直接判不可靠
  const oldText = normalizeNewlines(oldContent)
  const newText = normalizeNewlines(newContent)
  if (oldText !== String(oldContent ?? '') || newText !== String(newContent ?? '')) return null

  const spans = splitBlocksWithSpans(oldText)
  if (!spans.length) return null

  const changed = []
  for (const block of list) {
    if (block && block.kind === 'equal') continue
    const change = toCharChange(block, spans, oldText.length)
    if (change) changed.push(change)
  }
  if (!changed.length) return null

  // 可靠性门槛按【变更块数】判，不能按 `blocks` 总数：`equal` 块不影响可映射性，
  // 而 12 段里改 6 处是完全正常的编辑（后端 `mode` 也还是 `blocks`），
  // 用总数当门槛会把这类可靠场景误判成不可靠，白白清掉用户的选区。
  if (changed.length > DIFF_FULL_MODE_THRESHOLD) return null

  changed.sort((a, b) => a.oldCharStart - b.oldCharStart)

  const pinnedStart = Math.max(0, Math.trunc(Number(pinned.start) || 0))
  const pinnedEnd = Math.max(pinnedStart, Math.trunc(Number(pinned.end) || 0))

  // 跨选区边界的删除会把选区赖以定位的原文整段吃掉，无法可靠平移
  const eaten = changed.some((item) => {
    if (item.kind !== 'delete') return false
    return item.oldCharStart < pinnedStart && item.oldCharEnd > pinnedEnd
  })
  if (eaten) return null

  // 累计位移而不是边算边改 start/end：两个变更块都在选区之前且 delta 为负时，
  // 用「已平移过的 start」去比「未平移的 oldCharEnd」会误判成重叠。
  let before = 0
  let inside = 0
  let overlap = false
  for (const item of changed) {
    if (item.oldCharEnd <= pinnedStart) {
      before += item.delta
      continue
    }
    if (item.oldCharStart >= pinnedEnd) continue
    inside += item.delta
    overlap = true
  }

  const limit = newText.length
  let start = Math.min(Math.max(0, pinnedStart + before), limit)
  let end = Math.min(Math.max(start, pinnedEnd + before + inside), limit)

  const expected = typeof pinned.text === 'string' ? pinned.text : ''

  if (overlap) {
    // 选区本身被改过：文本一定变了，取新范围内的内容并标记「已更新」
    const text = newText.slice(start, end)
    if (!text.trim()) return null
    return buildRemapped(pinned, start, end, text, true, newText)
  }

  if (expected && newText.slice(start, end) === expected) {
    return buildRemapped(pinned, start, end, expected, false, newText)
  }

  if (expected) {
    // 平移后对不上（例如用户手改过选区附近）→ 只在全文唯一命中时才采纳
    const first = newText.indexOf(expected)
    const unique = first >= 0 && newText.indexOf(expected, first + 1) < 0
    if (unique) {
      start = first
      end = first + expected.length
      return buildRemapped(pinned, start, end, expected, true, newText)
    }
  }

  return null
}

/**
 * 钉住选区的响应式宿主（每个工作区实例一份）。
 *
 * **为什么要有 `dismissed`**：`current()` 在 `pinned` 为空时会回退到 textarea 的
 * 瞬时选区（「选完立刻发」的场景）。但用户点选区条上的 × 时，编辑器里的文字
 * **仍然是选中状态**，`@select` / `@blur` / `@keyup` 随时会把瞬时选区重新捕获
 * 回来——只看 `pinned` 是否为空，× 就会被瞬时选区立刻「抵消」，标记条清不掉。
 * 所以 × 不能靠「清空 pinned」表达，而要记一个「用户主动放弃」的意图：
 * `dismissed` 为 true 时 `current()` 直接返回 null，**不再回退瞬时选区**；
 * 用户重新选择（`pin()`）或切文档（`reset()`）时复位。
 *
 * @returns {object} `{ pinned, updated, dismissed, pin, clear, reset, current, remap }`
 */
export function useDocSelection() {
  /** 钉住的选区；`null` 表示没有选区 */
  const pinned = ref(null)
  /** 上一次重映射是否改动过选区内容（输入区显示「已更新」徽标） */
  const updated = ref(false)
  /** 用户是否已主动放弃当前选区（点 × / 重映射失败）；true 时禁止回退瞬时选区 */
  const dismissed = ref(false)

  /**
   * 写入钉住的选区（覆盖旧值）。空选区 / 纯空白不写入。
   *
   * @param {number} from 起点（字符偏移）
   * @param {number} to 终点（字符偏移）
   * @param {string} content 当前正文
   * @param {{blockIndex?: number, blockCount?: number, draftVersion?: number}} [meta]
   *   段落定位信息；不传则按 `content` 现算
   * @returns {boolean} 是否写入成功
   */
  function pin(from, to, content, meta = {}) {
    const start = Math.max(0, Math.trunc(Number(from) || 0))
    const end = Math.max(0, Math.trunc(Number(to) || 0))
    if (end <= start) return false

    const text = String(content ?? '').slice(start, end)
    if (!text.trim()) return false

    const derived = blockMetaAt(content, start)
    pinned.value = {
      start,
      end,
      text,
      blockIndex: Number.isFinite(Number(meta.blockIndex))
        ? Math.trunc(Number(meta.blockIndex))
        : derived.blockIndex,
      blockCount: Number.isFinite(Number(meta.blockCount))
        ? Math.trunc(Number(meta.blockCount))
        : derived.blockCount,
      pinnedDraftVersion: Math.trunc(Number(meta.draftVersion) || 0),
      pinnedAt: Date.now(),
    }
    updated.value = false
    // 用户重新选了一段 → 上一次的「主动放弃」失效
    dismissed.value = false
    return true
  }

  /**
   * 清除钉住的选区（点 × / 重映射失败）。
   *
   * 会置 `dismissed = true`：此后 `current()` 不再回退到瞬时选区，直到用户重新
   * 选择或切文档。**不要**用它来表达「重映射失败后还想保留瞬时选区」。
   *
   * @returns {void}
   */
  function clear() {
    pinned.value = null
    updated.value = false
    dismissed.value = true
  }

  /**
   * 重置为「全新文档」状态：清空选区并把 `dismissed` 一并复位。
   *
   * 切文档时必须用它而不是 `clear()`——否则上一份文档的「× 掉了」会带到新文档，
   * 用户在新文档里选中的第一段会被吞掉。
   *
   * @returns {void}
   */
  function reset() {
    pinned.value = null
    updated.value = false
    dismissed.value = false
  }

  /**
   * 发送时取选区：优先钉住的，其次瞬时选区兜底（「选完立刻发」的场景）。
   *
   * `dismissed` 为 true（用户点过 ×）时**不做兜底**，直接返回 null——用户刚点 ×
   * 时编辑器里的文字往往还是选中的，兜底会把刚清掉的选区又变回来。
   *
   * @param {string} content 当前正文
   * @param {{start?: number, end?: number}|null} [transient] 编辑器瞬时选区
   * @returns {object|null} 选区快照
   */
  function current(content, transient = null) {
    if (pinned.value) return pinned.value
    if (dismissed.value) return null
    if (!transient) return null

    const start = Math.max(0, Math.trunc(Number(transient.start) || 0))
    const end = Math.max(0, Math.trunc(Number(transient.end) || 0))
    if (end <= start) return null

    const text = String(content ?? '').slice(start, end)
    if (!text.trim()) return null
    const meta = blockMetaAt(content, start)
    return {
      start,
      end,
      text,
      blockIndex: meta.blockIndex,
      blockCount: meta.blockCount,
      pinnedDraftVersion: 0,
      pinnedAt: Date.now(),
    }
  }

  /**
   * 应用 diff 后重映射选区；失败则清除并返回 `null`（调用方负责提示用户）。
   *
   * @param {Array<object>} blocks 后端 `diff_proposal.blocks`
   * @param {string} oldContent 应用前正文
   * @param {string} newContent 应用后正文
   * @param {string} [mode='blocks'] 后端 `diff_proposal.mode`
   * @returns {object|null} 新的钉住选区
   */
  function remap(blocks, oldContent, newContent, mode = 'blocks') {
    const next = remapSelection(pinned.value, blocks, oldContent, newContent, mode)
    if (!next) {
      clear()
      return null
    }
    pinned.value = next
    updated.value = Boolean(next.updated)
    dismissed.value = false
    return next
  }

  return { pinned, updated, dismissed, pin, clear, reset, current, remap }
}
