<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { Check, ChevronDown } from 'lucide-vue-next'

const props = defineProps({
  modelValue: { type: [String, Number], default: '' },
  options: { type: Array, default: () => [] },
  placeholder: { type: String, default: '请选择' },
  disabled: { type: Boolean, default: false },
  align: { type: String, default: 'left' },
  width: { type: String, default: '' },
  ariaLabel: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue', 'change'])

const open = ref(false)
const active = ref(-1)
const triggerEl = ref(null)
const panelStyle = ref({})
const rootEl = ref(null)

const current = computed(() => props.options.find((o) => o.value === props.modelValue))
const label = computed(() => current.value?.label ?? props.placeholder)

function place() {
  const el = triggerEl.value
  if (!el) return
  const r = el.getBoundingClientRect()
  const est = Math.min(280, props.options.length * 40 + 12)
  const below = window.innerHeight - r.bottom
  const flip = below < est && r.top > est
  panelStyle.value = {
    position: 'fixed',
    left: props.align === 'right' ? 'auto' : `${r.left}px`,
    right: props.align === 'right' ? `${window.innerWidth - r.right}px` : 'auto',
    top: flip ? 'auto' : `${r.bottom + 8}px`,
    bottom: flip ? `${window.innerHeight - r.top + 8}px` : 'auto',
    minWidth: `${r.width}px`,
    width: props.width || 'max-content',
    maxWidth: '320px',
    zIndex: 90,
  }
}

async function toggle() {
  if (props.disabled) return
  open.value = !open.value
  if (open.value) {
    place()
    active.value = Math.max(0, props.options.findIndex((o) => o.value === props.modelValue))
    await nextTick()
    document.addEventListener('pointerdown', onOutside, true)
    window.addEventListener('scroll', place, true)
    window.addEventListener('resize', place)
  } else {
    detach()
  }
}

function detach() {
  document.removeEventListener('pointerdown', onOutside, true)
  window.removeEventListener('scroll', place, true)
  window.removeEventListener('resize', place)
}

function onOutside(ev) {
  if (rootEl.value?.contains(ev.target)) return
  if (ev.target.closest?.('.app-select-panel')) return
  close()
}

function close() {
  open.value = false
  detach()
}

function pick(opt) {
  emit('update:modelValue', opt.value)
  emit('change', opt.value)
  close()
}

function onKey(ev) {
  if (props.disabled) return
  if (!open.value && ['Enter', ' ', 'ArrowDown'].includes(ev.key)) {
    ev.preventDefault()
    toggle()
    return
  }
  if (!open.value) return
  if (ev.key === 'Escape') { ev.preventDefault(); close() }
  else if (ev.key === 'ArrowDown') { ev.preventDefault(); active.value = (active.value + 1) % props.options.length }
  else if (ev.key === 'ArrowUp') { ev.preventDefault(); active.value = (active.value - 1 + props.options.length) % props.options.length }
  else if (ev.key === 'Enter') {
    ev.preventDefault()
    const opt = props.options[active.value]
    if (opt) pick(opt)
  }
}

watch(() => props.disabled, (v) => { if (v) close() })
onBeforeUnmount(detach)
</script>

<template>
  <div ref="rootEl" class="app-select" :class="{ open, disabled }">
    <button
      ref="triggerEl"
      type="button"
      class="app-select-trigger"
      :disabled="disabled"
      :aria-label="ariaLabel || label"
      :aria-expanded="open"
      aria-haspopup="listbox"
      @click="toggle"
      @keydown="onKey"
    >
      <span v-if="current?.dot" class="app-select-dot" :style="{ background: current.dot }"></span>
      <span class="app-select-label" :class="{ placeholder: !current }">{{ label }}</span>
      <ChevronDown :size="13" class="app-select-chevron" />
    </button>

    <Teleport to="body">
      <transition name="app-select-pop">
        <div v-if="open" class="app-select-panel" :style="panelStyle" role="listbox">
          <button
            v-for="(opt, i) in options"
            :key="String(opt.value)"
            type="button"
            role="option"
            class="app-select-option"
            :class="{ selected: opt.value === modelValue, active: i === active }"
            :aria-selected="opt.value === modelValue"
            @pointerenter="active = i"
            @click="pick(opt)"
          >
            <span v-if="opt.dot" class="app-select-dot" :style="{ background: opt.dot }"></span>
            <span class="app-select-opt-copy">
              <strong>{{ opt.label }}</strong>
              <small v-if="opt.hint">{{ opt.hint }}</small>
            </span>
            <Check v-if="opt.value === modelValue" :size="14" class="app-select-tick" />
          </button>
        </div>
      </transition>
    </Teleport>
  </div>
</template>

<style scoped>
.app-select { position: relative; display: inline-flex; min-width: 0; }

.app-select-trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 36px;
  min-width: 0;
  padding: 0 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-md);
  background: var(--surface);
  color: var(--text);
  font-size: var(--fs-xs);
  font-weight: 500;
  box-shadow: var(--hi-edge);
  transition: border-color var(--t-fast), background var(--t-fast), box-shadow var(--t-fast);
}
.app-select-trigger:hover:not(:disabled) { border-color: rgba(55, 179, 148, 0.5); background: var(--surface-2); }
.app-select.open .app-select-trigger {
  border-color: var(--accent);
  box-shadow: var(--hi-edge), 0 0 0 3px var(--accent-soft);
}
.app-select-trigger:disabled { opacity: 0.45; cursor: not-allowed; }

.app-select-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.app-select-label.placeholder { color: var(--faint); }
.app-select-chevron { flex: none; color: var(--faint); transition: transform var(--t-fast), color var(--t-fast); }
.app-select.open .app-select-chevron { transform: rotate(180deg); color: var(--accent); }

.app-select-dot { width: 7px; height: 7px; flex: none; border-radius: 50%; }

.app-select-panel {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px;
  border: 1px solid var(--line-strong);
  border-radius: var(--r-lg);
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.06), transparent 38%), #20242A;
  box-shadow: var(--shadow), var(--hi-edge);
  max-height: 280px;
  overflow-y: auto;
  transform-origin: top center;
}

.app-select-option {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 34px;
  padding: 6px 8px;
  border: 1px solid transparent;
  border-radius: var(--r-sm);
  color: var(--muted);
  text-align: left;
  transition: background var(--t-fast), color var(--t-fast), border-color var(--t-fast);
}
.app-select-option.active { background: rgba(255, 255, 255, 0.05); color: var(--text); }
.app-select-option.selected {
  border-color: rgba(55, 179, 148, 0.35);
  background: var(--accent-soft);
  color: var(--text);
}
.app-select-opt-copy { min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 1px; }
.app-select-opt-copy strong { font-size: var(--fs-xs); font-weight: 550; }
.app-select-opt-copy small { color: var(--faint); font-size: var(--fs-2xs); }
.app-select-tick { flex: none; color: var(--accent); }

.app-select-pop-enter-active { transition: opacity 0.16s var(--ease), transform 0.16s var(--ease); }
.app-select-pop-leave-active { transition: opacity 0.12s var(--ease), transform 0.12s var(--ease); }
.app-select-pop-enter-from, .app-select-pop-leave-to { opacity: 0; transform: translateY(-4px) scale(0.985); }
</style>
