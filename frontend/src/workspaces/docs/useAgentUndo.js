/**
 * 单槽位内存撤销（设计 §7.4）。
 *
 * **为什么不落库**：PRD 只要「最近一次」，保留窗口是「10 秒或至下一次编辑」，
 * 本质是前端交互态而不是业务数据；后端建表要新增迁移 + 权限过滤 + 过期清理，
 * 换来的只是跨会话撤销（PRD 明确不做）。
 *
 * 语义：
 * - 一次只留一个快照（`capture` 直接覆盖旧值）；
 * - 只能撤一次（`take` 取走即清空）；
 * - 失效条件：切换文档、10 秒超时、下一次 `capture`；
 * - `remainingMs` 供 UI 显示倒计时，每 200ms 刷新一次（够用且不浪费）。
 *
 * `onBeforeUnmount` 里自动 `clear()`，组件销毁不会漏定时器。
 */

import { onBeforeUnmount, ref } from 'vue'

/** 撤销窗口（毫秒） */
const UNDO_WINDOW_MS = 10000
/** 倒计时刷新间隔（毫秒） */
const TICK_MS = 200

/**
 * 创建一个撤销槽位。
 *
 * @param {{windowMs?: number}} [options] `windowMs` 可覆盖默认 10 秒窗口（测试用）
 * @returns {object} `{ snapshot, remainingMs, windowMs, capture, canUndo, peek, take, clear }`
 */
export function useAgentUndo(options = {}) {
  const windowMs = Number(options.windowMs) > 0 ? Number(options.windowMs) : UNDO_WINDOW_MS

  /** 当前快照 `{ docId, before, after, appliedAt }`；`null` 表示没有可撤销的修改 */
  const snapshot = ref(null)
  /** 剩余可撤销时间（毫秒） */
  const remainingMs = ref(0)

  let timer = null

  /**
   * 停掉倒计时定时器。
   *
   * @returns {void}
   */
  function stopTimer() {
    if (timer) {
      clearInterval(timer)
      timer = null
    }
  }

  /**
   * 倒计时心跳：超窗口就自我销毁。
   *
   * @returns {void}
   */
  function tick() {
    if (!snapshot.value) {
      remainingMs.value = 0
      stopTimer()
      return
    }
    const left = windowMs - (Date.now() - snapshot.value.appliedAt)
    if (left <= 0) {
      clear()
      return
    }
    remainingMs.value = left
  }

  /**
   * 启动倒计时。
   *
   * @returns {void}
   */
  function startTimer() {
    stopTimer()
    remainingMs.value = windowMs
    timer = setInterval(tick, TICK_MS)
  }

  /**
   * 记录一次 AI 写入（应用 diff 前调用）。
   *
   * `before === after` 说明正文没变（例如写入失败），此时不占用槽位。
   *
   * @param {{docId?: string|null, before?: string, after?: string}} payload 快照
   * @returns {object|null} 写入的快照
   */
  function capture({ docId = null, before = '', after = '' } = {}) {
    if (before === after) {
      clear()
      return null
    }
    snapshot.value = { docId, before, after, appliedAt: Date.now() }
    startTimer()
    return snapshot.value
  }

  /**
   * 当前是否可撤销（文档不同或已超窗口都算不可撤）。
   *
   * @param {string|null} [docId] 当前文档 id
   * @returns {boolean} 是否可撤销
   */
  function canUndo(docId = null) {
    const snap = snapshot.value
    if (!snap) return false
    if (docId && snap.docId && snap.docId !== docId) return false
    return Date.now() - snap.appliedAt <= windowMs
  }

  /**
   * 看一眼快照但不清空（撤销前要拿 `after` 做「是否手改过」的比对）。
   *
   * @returns {object|null} 快照
   */
  function peek() {
    const snap = snapshot.value
    if (!snap) return null
    return canUndo(snap.docId) ? snap : null
  }

  /**
   * 取走快照并清空槽位（只能撤一次）。
   *
   * @returns {object|null} 快照
   */
  function take() {
    const snap = peek()
    clear()
    return snap
  }

  /**
   * 清空槽位（切文档 / 超时 / 用户已撤销）。
   *
   * @returns {void}
   */
  function clear() {
    stopTimer()
    snapshot.value = null
    remainingMs.value = 0
  }

  onBeforeUnmount(clear)

  return { snapshot, remainingMs, windowMs, capture, canUndo, peek, take, clear }
}
