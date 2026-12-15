<script setup>
import { nextTick, ref } from 'vue';

const props = defineProps({
  modelValue: {
    type: String,
    default: '',
  },
  compact: {
    type: Boolean,
    default: false,
  },
  wide: {
    type: Boolean,
    default: false,
  },
  hero: {
    type: Boolean,
    default: false,
  },
  autofocus: {
    type: Boolean,
    default: false,
  },
  disabled: {
    type: Boolean,
    default: false,
  },
  readonly: {
    type: Boolean,
    default: false,
  },
});

const emit = defineEmits([
  'update:modelValue',
  'submit',
  'clear',
  'focus',
  'tab',
  'navigate-candidates',
]);

const input = ref(null);
const button = ref(null);
const isComposing = ref(false);

function isComposingEvent(event) {
  return isComposing.value || event.isComposing || event.keyCode === 229;
}

function updateValue(event) {
  emit('update:modelValue', event.target.value);
}

function submit() {
  if (props.disabled || props.readonly || isComposing.value) return;
  emit('submit', input.value?.value ?? props.modelValue);
}

function clearValue() {
  if (props.disabled || props.readonly) return;

  emit('update:modelValue', '');
  emit('clear');
  nextTick(() => input.value?.focus());
}

function handleEscape(event) {
  if (isComposingEvent(event)) return;

  if (input.value?.value) {
    event.preventDefault();
    event.stopPropagation();
    clearValue();
  }
}

function handleTab(event) {
  emit('tab', event);
  if (event.shiftKey || props.disabled) return;

  event.preventDefault();
  button.value?.focus();
}

function handleKeydown(event) {
  if (event.key === 'Enter') {
    if (isComposingEvent(event)) return;

    event.preventDefault();
    submit();
    return;
  }

  if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
  if (isComposingEvent(event) || props.disabled || props.readonly) return;

  emit('navigate-candidates', {
    direction: event.key === 'ArrowDown' ? 'next' : 'previous',
    event,
  });
}

function handleCompositionStart() {
  isComposing.value = true;
}

function handleCompositionEnd() {
  isComposing.value = false;
}

function focus() {
  nextTick(() => input.value?.focus());
}

defineExpose({ focus });
</script>

<template>
  <form
    class="search-row"
    :class="{ 'is-compact': compact, 'is-wide': wide, 'is-hero': wide && hero }"
    role="search"
    @submit.prevent="submit"
  >
    <div class="search-input-wrap">
      <input
        ref="input"
        class="search-input"
        :value="modelValue"
        :placeholder="readonly ? '쓸쓸하다' : '단어를 입력하세요'"
        :autofocus="autofocus"
        :disabled="disabled"
        :readonly="readonly"
        aria-label="검색어"
        @input="updateValue"
        @focus="emit('focus', $event)"
        @compositionstart="handleCompositionStart"
        @compositionend="handleCompositionEnd"
        @keydown.tab="handleTab"
        @keydown="handleKeydown"
        @keydown.escape="handleEscape"
      />
      <button
        v-if="modelValue && !disabled && !readonly"
        class="search-clear-button"
        type="button"
        aria-label="검색어 지우기"
        title="검색어 지우기"
        @mousedown.prevent
        @click="clearValue"
      ><span aria-hidden="true">×</span></button>
    </div>
    <button
      ref="button"
      class="search-button"
      type="submit"
      :disabled="disabled || readonly"
    >검색</button>
  </form>
</template>

<style scoped>
.search-row {
  display: flex;
  width: 100%;
  height: 36px;
  gap: 8px;
  align-items: flex-start;
}

.search-input-wrap {
  position: relative;
  min-width: 0;
  flex: 1 1 auto;
}

.search-input,
.search-button {
  font: inherit;
}

.search-input {
  width: 100%;
  height: 36px;
  padding: 0 36px 0 12px;
  overflow: hidden;
  border: 1px solid var(--tw-color-accent);
  border-radius: 8px;
  outline: none;
  background: var(--tw-color-surface);
  color: var(--tw-color-text);
  font-size: 14px;
}

.search-input::placeholder {
  color: var(--tw-color-text-muted);
  opacity: 1;
}

.search-input:focus,
.search-input:focus-visible {
  outline: none;
  box-shadow: none;
}

.search-clear-button {
  position: absolute;
  top: 50%;
  right: 7px;
  display: grid;
  width: 24px;
  height: 24px;
  padding: 0;
  transform: translateY(-50%);
  place-items: center;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--tw-color-accent-text);
  cursor: pointer;
  font-size: 21px;
  line-height: 1;
}

.search-clear-button:hover {
  background: var(--tw-color-hover);
}

.search-clear-button:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 1px;
}

.search-button:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 2px;
}

.search-button {
  flex: 0 0 72px;
  width: 72px;
  height: 36px;
  padding: 0;
  border: 0;
  border-radius: 8px;
  background: var(--tw-color-accent);
  color: var(--tw-color-on-accent);
  cursor: pointer;
  font-size: 14px;
  font-weight: 700;
}

.search-button:disabled {
  cursor: default;
  opacity: 1;
}

.search-row.is-compact {
  height: 31.5px;
  gap: 7px;
}

.search-row.is-compact .search-input,
.search-row.is-compact .search-button {
  height: 31.5px;
  border-radius: 7px;
  font-size: 12.25px;
}

.search-row.is-compact .search-input {
  padding-left: 10.5px;
  padding-right: 31.5px;
}

.search-row.is-compact .search-clear-button {
  right: 5.25px;
  width: 21px;
  height: 21px;
  font-size: 18.375px;
}

.search-row.is-compact .search-button {
  flex-basis: 63px;
  width: 63px;
}
.search-row.is-wide {
  height: 48px;
}

.search-row.is-wide .search-input,
.search-row.is-wide .search-button {
  height: 48px;
}

.search-row.is-wide .search-input {
  padding: 0 44px 0 16px;
  border-color: var(--tw-color-input-border, var(--tw-color-accent));
  font-size: 18px;
}

.search-row.is-wide .search-input:focus,
.search-row.is-wide .search-input:focus-visible {
  border-color: var(--tw-color-accent);
}

.search-row.is-wide .search-clear-button {
  right: 10px;
  width: 28px;
  height: 28px;
  font-size: 26px;
}

.search-row.is-wide .search-button {
  flex-basis: 88px;
  width: 88px;
  background: var(--tw-color-link-strong, var(--tw-color-accent));
  font-size: 16px;
}

.search-row.is-hero,
.search-row.is-hero .search-input,
.search-row.is-hero .search-button {
  height: 56px;
}

.search-row.is-hero .search-input {
  box-shadow: 0 1px 4px rgba(43, 41, 39, 0.08);
}

.search-row.is-hero .search-input:focus,
.search-row.is-hero .search-input:focus-visible {
  box-shadow: 0 1px 4px rgba(43, 41, 39, 0.08);
}

.search-row.is-hero .search-button {
  flex-basis: 96px;
  width: 96px;
}
</style>
