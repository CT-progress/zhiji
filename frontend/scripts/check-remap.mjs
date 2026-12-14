#!/usr/bin/env node
/**
 * `useDocSelection.remapSelection` 的回归护栏。
 *
 * 为什么是一个裸 Node 脚本而不是 vitest/jest：
 * 1. 项目定了「零新增依赖」，前端至今没有任何测试框架，为了一个纯函数拉一整套
 *    runner + 配置 + CI 钩子不划算；
 * 2. 被测的 `remapSelection` / `splitBlocksWithSpans` 是**纯函数**（同模块只有
 *    `useDocSelection()` 用到 `vue` 的 `ref`，Node 里 `ref` 本身可用），
 *    Node 22 直接 `import` 就能跑，不需要转译；
 * 3. 一行命令即可接入任何 CI：`node scripts/check-remap.mjs`，非零退出码即失败。
 *
 * 覆盖两个曾经踩过的坑，改动 `remapSelection` 前后务必跑一遍：
 * - **可靠性门槛必须数「变更块数」而不是 `blocks` 总数**：`equal` 块不影响可
 *   映射性，12 段改 6 处的正常编辑（`mode` 仍是 `blocks`）不能被判成不可靠；
 * - **insert / delete 的 `delta` 要补一个 `\n\n` 边界分隔符**：后端的
 *   `old_text` / `new_text` 不含切片与邻居之间的那个分隔符，少算 2 个字符会让
 *   选区偏 2 格，再靠「文本唯一命中」兜回来时 `updated` 会被误标成 true。
 *
 * 另加一条 T15 的回归护栏（场景 6）：**点 × 之后不许回退到瞬时选区**。
 * `useDocSelection()` 只用到 `vue` 的 `ref`，在 Node 里可直接构造，所以这条
 * 断言走的是真实组合式函数，而不是手搓的假对象。
 *
 * 选区坐标一律用**子串 `indexOf` 定位**，不手算字符偏移——手算过一次，错了。
 */

import {
  blockMetaAt,
  remapSelection,
  splitBlocksWithSpans,
  useDocSelection,
} from '../src/workspaces/docs/useDocSelection.js'

/** 段落分隔符，与后端 `diff.py` 的 `_BLOCK_SEPARATOR` 一致 */
const SEP = '\n\n'

let failed = 0
let total = 0

/**
 * 断言并打印一行结果。
 *
 * @param {boolean} condition 断言条件
 * @param {string} label 用例名
 * @param {string} [detail] 失败时附带的实参快照
 * @returns {void}
 */
function check(condition, label, detail) {
  total += 1
  if (condition) {
    console.log(`PASS  ${label}`)
    return
  }
  failed += 1
  console.log(`FAIL  ${label}${detail ? `  → ${detail}` : ''}`)
}

/**
 * 拼正文。
 *
 * @param {string[]} paragraphs 段落数组
 * @returns {string} 用空行连接的正文
 */
function join(paragraphs) {
  return paragraphs.join(SEP)
}

/**
 * 用子串定位构造钉住的选区（不手算偏移）。
 *
 * @param {string} content 正文
 * @param {string} needle 选区原文
 * @returns {{start: number, end: number, text: string, blockIndex: number,
 *   blockCount: number, pinnedDraftVersion: number, pinnedAt: number}} 选区快照
 */
function pinTo(content, needle) {
  const first = content.indexOf(needle)
  if (first < 0) throw new Error(`定位失败：正文里找不到 ${JSON.stringify(needle)}`)
  if (content.indexOf(needle, first + 1) >= 0) {
    throw new Error(`定位不唯一：${JSON.stringify(needle)} 在正文里出现多次`)
  }
  const meta = blockMetaAt(content, first)
  return {
    start: first,
    end: first + needle.length,
    text: needle,
    blockIndex: meta.blockIndex,
    blockCount: meta.blockCount,
    pinnedDraftVersion: 17,
    pinnedAt: 0,
  }
}

/**
 * 构造 `equal` 块（段落下标左右各一份）。
 *
 * @param {number} i1 旧侧起点
 * @param {number} i2 旧侧终点（不含）
 * @param {number} [j1=i1] 新侧起点
 * @param {number} [j2=i2] 新侧终点（不含）
 * @returns {object} 后端格式的 diff 块
 */
function equalBlock(i1, i2, j1 = i1, j2 = i2) {
  return { kind: 'equal', old_range: [i1, i2], new_range: [j1, j2], omitted_lines: i2 - i1 }
}

/**
 * 构造单段 `replace` 块。
 *
 * @param {number} i 旧段落下标
 * @param {string} oldText 旧段落文本
 * @param {string} newText 新段落文本
 * @returns {object} 后端格式的 diff 块
 */
function replaceBlock(i, oldText, newText) {
  return {
    kind: 'replace',
    old_range: [i, i + 1],
    new_range: [i, i + 1],
    old_text: oldText,
    new_text: newText,
    segments: [],
  }
}

/**
 * 构造 `delete` 块（新侧段落数为 0）。
 *
 * @param {number} i1 旧侧起点
 * @param {number} i2 旧侧终点（不含）
 * @param {string} oldText 被删原文（多段时用空行连接）
 * @returns {object} 后端格式的 diff 块
 */
function deleteBlock(i1, i2, oldText) {
  return {
    kind: 'delete',
    old_range: [i1, i2],
    new_range: [i1, i1],
    old_text: oldText,
    new_text: '',
    segments: [],
  }
}

// ---------------------------------------------------------------------------
// 场景 1：1 处修改 + 选区在其后 → 选区原样保留（只平移，不算 updated）
// ---------------------------------------------------------------------------
{
  const oldParas = ['第一段原文，比较长一些。', '第二段原文。', '第三段原文，就是它了。']
  const newParas = ['第一段改写后明显更长的一句话。', '第二段原文。', '第三段原文，就是它了。']
  const oldText = join(oldParas)
  const newText = join(newParas)
  const pinned = pinTo(oldText, oldParas[2])

  const result = remapSelection(
    pinned,
    [replaceBlock(0, oldParas[0], newParas[0]), equalBlock(1, 3)],
    oldText,
    newText,
    'blocks',
  )

  const shifted = newParas[0].length - oldParas[0].length
  check(result !== null, '场景1 返回了结果')
  check(result !== null && result.text === oldParas[2], '场景1 选区文本未变',
    JSON.stringify(result && result.text))
  check(result !== null && result.updated === false, '场景1 updated === false',
    JSON.stringify(result && result.updated))
  check(result !== null && result.start === pinned.start + shifted, '场景1 起点平移量正确',
    JSON.stringify(result && result.start - pinned.start) + ' vs ' + shifted)
}

// ---------------------------------------------------------------------------
// 场景 2（本次 bug 的回归用例）：12 段 / 6 处分散修改 → 未改段落上的选区仍可映射
//
// blocks 共 12 个（6 个 replace + 6 个 equal），changed_blocks = 6 ≤ 8，
// 后端 mode 就是 'blocks'。门槛如果按 blocks 总数算，这里会被误判成不可靠。
// ---------------------------------------------------------------------------
{
  const oldParas = Array.from({ length: 12 }, (_, i) => `段落${i + 1} 原文内容`)
  const newParas = oldParas.map((text, i) =>
    i % 2 === 0 ? text : `段落${i + 1} 改写后的内容，比原来长不少`,
  )
  const oldText = join(oldParas)
  const newText = join(newParas)

  const blocks = []
  for (let i = 0; i < 12; i += 1) {
    if (i % 2 === 0) blocks.push(equalBlock(i, i + 1))
    else blocks.push(replaceBlock(i, oldParas[i], newParas[i]))
  }
  const changedCount = blocks.filter((block) => block.kind !== 'equal').length

  // 选区落在第 11 段（0 基下标 10，偶数段 = 未被改动）
  const pinned = pinTo(oldText, oldParas[10])
  const result = remapSelection(pinned, blocks, oldText, newText, 'blocks')

  check(changedCount === 6 && blocks.length === 12, '场景2 用例本身符合 bug 前提',
    `changed=${changedCount} total=${blocks.length}`)
  check(result !== null, '场景2 blocks 总数 12 但变更仅 6 处 → 仍能重映射')
  check(result !== null && result.text === oldParas[10], '场景2 选区文本未变',
    JSON.stringify(result && result.text))
  check(result !== null && result.updated === false, '场景2 updated === false',
    JSON.stringify(result && result.updated))
  check(result !== null && newText.slice(result.start, result.end) === oldParas[10],
    '场景2 新正文里切出来的就是同一段',
    JSON.stringify(result && newText.slice(result.start, result.end)))
}

// ---------------------------------------------------------------------------
// 场景 3：选区本身被改写 → 返回新文本 + updated === true
// ---------------------------------------------------------------------------
{
  const oldParas = ['第一段原文。', '第二段原文，会被改写。', '第三段原文。']
  const newParas = ['第一段原文。', '第二段改写后。', '第三段原文。']
  const oldText = join(oldParas)
  const newText = join(newParas)
  const pinned = pinTo(oldText, oldParas[1])

  const result = remapSelection(
    pinned,
    [equalBlock(0, 1), replaceBlock(1, oldParas[1], newParas[1]), equalBlock(2, 3)],
    oldText,
    newText,
    'blocks',
  )

  check(result !== null, '场景3 返回了结果')
  check(result !== null && result.text === newParas[1], '场景3 取到改写后的新文本',
    JSON.stringify(result && result.text))
  check(result !== null && result.updated === true, '场景3 updated === true',
    JSON.stringify(result && result.updated))
}

// ---------------------------------------------------------------------------
// 场景 4：选区之前的段落被删除 → 选区左移，文本仍一致
//
// 这里同时守住「delete 的 delta 要减一个分隔符」：删掉一段，正文少的是
// 「段落文本 + 一个 \n\n」，只按文本长度算会少移 2 格。
// ---------------------------------------------------------------------------
{
  const oldParas = ['第一段原文，会被整段删掉。', '第二段原文。', '第三段原文，选中的就是它。']
  const newParas = ['第二段原文。', '第三段原文，选中的就是它。']
  const oldText = join(oldParas)
  const newText = join(newParas)
  const pinned = pinTo(oldText, oldParas[2])

  const result = remapSelection(
    pinned,
    [deleteBlock(0, 1, oldParas[0]), equalBlock(1, 3, 0, 2)],
    oldText,
    newText,
    'blocks',
  )

  const shifted = oldParas[0].length + SEP.length
  check(result !== null, '场景4 返回了结果')
  check(result !== null && result.text === oldParas[2], '场景4 选区文本仍一致',
    JSON.stringify(result && result.text))
  check(result !== null && result.updated === false, '场景4 updated === false',
    JSON.stringify(result && result.updated))
  check(result !== null && result.start === pinned.start - shifted, '场景4 左移量含分隔符',
    JSON.stringify(result && pinned.start - result.start) + ' vs ' + shifted)
}

// ---------------------------------------------------------------------------
// 场景 5：delete 块跨过选区边界 → 不可靠，返回 null
// ---------------------------------------------------------------------------
{
  const oldParas = ['第一段。', '第二段。', '第三段，选区在这里。', '第四段。', '第五段，保留。']
  const newParas = [oldParas[4]]
  const oldText = join(oldParas)
  const newText = join(newParas)
  const pinned = pinTo(oldText, oldParas[2])

  const result = remapSelection(
    pinned,
    [deleteBlock(0, 4, oldParas.slice(0, 4).join(SEP)), equalBlock(4, 5, 0, 1)],
    oldText,
    newText,
    'blocks',
  )

  check(result === null, '场景5 跨选区边界的 delete → null',
    JSON.stringify(result && result.text))
}

// ---------------------------------------------------------------------------
// 附加守卫：切分口径必须与后端 split_blocks 一致
// ---------------------------------------------------------------------------
{
  const spans = splitBlocksWithSpans('A\n\n\n\nB\n\n')
  check(spans.length === 2 && spans[1].text === 'B', '切分：多重空行折叠、空白段丢弃',
    JSON.stringify(spans.map((span) => span.text)))
  check(splitBlocksWithSpans('   \n\n \n').length === 0, '切分：全空白正文 → 0 段')
  const crlf = splitBlocksWithSpans('A\r\n\r\nB')
  // 归一化后是 'A\n\nB'，所以第二段起点是 3（不是原始串里的 4）
  check(crlf.length === 2 && crlf[1].start === 3, '切分：CRLF 归一化后坐标正确',
    JSON.stringify(crlf))
}

// ---------------------------------------------------------------------------
// 场景 6（T15 回归）：点 × 之后不许回退到瞬时选区
//
// 失败现象（QA 真机 4b）：编辑器保持焦点、文字仍是选中状态时点 ×，选区标记条
// 立刻又出现了——`current()` 在 `pinned` 为空时无条件回退 textarea 的瞬时选区，
// 而用户点 × 的那一刻瞬时选区仍然非空。
//
// 验收标准：dismissed 之后 `current()` 必须返回 null（即使瞬时选区非空）；
// 用户重新选择（pin）或切文档（reset）后恢复。
// ---------------------------------------------------------------------------
{
  const content = join(['第一段原文。', '第二段原文，会被选中。', '第三段原文。'])
  const needle = '第二段原文，会被选中。'
  const transient = pinTo(content, needle)
  const selection = useDocSelection()

  // 1. 先在编辑器里选中一段（模拟 mouseup → pin）
  const pinnedOk = selection.pin(transient.start, transient.end, content, { draftVersion: 7 })
  check(pinnedOk === true, '场景6 选中后 pin 成功')
  check(selection.current(content, transient) !== null, '场景6 有选区时 current 非空')

  // 2. 点 ×：清掉钉住选区，但 textarea 里的文字仍是选中状态
  selection.clear()
  check(selection.dismissed.value === true, '场景6 clear() 置 dismissed')
  const afterDismiss = selection.current(content, transient)
  check(
    afterDismiss === null,
    '场景6 点 × 后 current 不再回退瞬时选区',
    JSON.stringify(afterDismiss && afterDismiss.text),
  )

  // 3. 用户重新选一段（mouseup → pin）→ 选区恢复
  const again = selection.pin(transient.start, transient.end, content, { draftVersion: 7 })
  check(again === true && selection.dismissed.value === false, '场景6 重新选择后 dismissed 复位')
  check(
    selection.current(content, transient) !== null,
    '场景6 重新选择后 current 恢复非空',
  )

  // 4. 切文档（reset）→ dismissed 复位，新文档里的第一次选择不被吞掉
  selection.clear()
  selection.reset()
  check(selection.dismissed.value === false, '场景6 切文档后 dismissed 复位')
  check(selection.pinned.value === null, '场景6 切文档后 pinned 为空')
  check(
    selection.current(content, transient) !== null,
    '场景6 切文档后瞬时选区兜底仍然可用（「选完立刻发」不受影响）',
  )

  // 5. 空选区不算「重新选择」：dismissed 保持 true，避免误复位
  selection.clear()
  const emptyPin = selection.pin(3, 3, content)
  check(emptyPin === false && selection.dismissed.value === true, '场景6 空选区不会复位 dismissed')
}

console.log('')
if (failed === 0) {
  console.log(`ALL PASS（${total} 条断言）`)
} else {
  console.log(`${failed}/${total} 条断言失败`)
  process.exitCode = 1
}
