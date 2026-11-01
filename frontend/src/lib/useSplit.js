import { computed, onBeforeUnmount, ref } from 'vue'

const clamp = (v, min, max) => Math.min(max, Math.max(min, v))

/**
 * 三栏工作区的可拖拽列宽。
 * 通过 CSS 变量 --split-l / --split-r 驱动 grid-template-columns，
 * 中间画布始终为 minmax(0, 1fr)，因此左右拖动都能实时生效。
 */
export function useSplit(key, opts = {}) {
  const {
    left = 236,
    right = 348,
    minLeft = 168,
    maxLeft = 420,
    minRight = 220,
    maxRight = 520,
  } = opts

  const storageKey = `zhiji.split.${key}`
  let saved = {}
  try {
    saved = JSON.parse(localStorage.getItem(storageKey) || '{}') || {}
  } catch {
    saved = {}
  }

  const l = ref(clamp(Number(saved.l) || left, minLeft, maxLeft))
  const r = ref(clamp(Number(saved.r) || right, minRight, maxRight))

  const style = computed(() => ({
    '--split-l': `${l.value}px`,
    '--split-r': `${r.value}px`,
  }))

  let drag = null

  function persist() {
    try {
      localStorage.setItem(storageKey, JSON.stringify({ l: l.value, r: r.value }))
    } catch {
      /* ignore quota errors */
    }
  }

  function onMove(ev) {
    if (!drag) return
    const dx = ev.clientX - drag.x
    if (drag.side === 'left') l.value = clamp(drag.l + dx, minLeft, maxLeft)
    else r.value = clamp(drag.r - dx, minRight, maxRight)
  }

  function onUp() {
    drag = null
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
    document.body.style.cursor = ''
    document.body.style.userSelect = ''
    persist()
  }

  function startDrag(side, ev) {
    ev.preventDefault()
    drag = { side, x: ev.clientX, l: l.value, r: r.value }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
  }

  function reset() {
    l.value = left
    r.value = right
    persist()
  }

  function nudge(side, delta) {
    if (side === 'left') l.value = clamp(l.value + delta, minLeft, maxLeft)
    else r.value = clamp(r.value - delta, minRight, maxRight)
    persist()
  }

  onBeforeUnmount(() => {
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
  })

  return { style, leftWidth: l, rightWidth: r, startDrag, reset, nudge }
}
