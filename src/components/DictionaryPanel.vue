<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';

import { expandExactSearchCandidates, firstSentence } from '../domain/exact-search-candidates.js';
import { SEARCH_MODES, SEARCH_STATUS } from '../domain/search-state.js';
import { SEARCH_UNSUPPORTED_REASONS } from '../runtime/search-query.js';
import { DEFAULT_SETTINGS, getBackgroundPreset } from '../ui/settings.js';
import DictionaryResult from './DictionaryResult.vue';
import ProductFooter from './ProductFooter.vue';
import SearchBar from './SearchBar.vue';

const props = defineProps({
  query: {
    type: String,
    default: '',
  },
  records: {
    type: Array,
    default: () => [],
  },
  status: {
    type: String,
    default: SEARCH_STATUS.idle,
  },
  error: {
    type: Object,
    default: null,
  },
  emptyReason: {
    type: String,
    default: null,
  },
  mode: {
    type: String,
    default: 'idle',
  },
  canGoBack: {
    type: Boolean,
    default: false,
  },
  settings: {
    type: Object,
    default: () => DEFAULT_SETTINGS,
  },
  compact: {
    type: Boolean,
    default: false,
  },
  // tab.html: page-width layout with a sticky search bar and browser page scroll (#13380).
  wide: {
    type: Boolean,
    default: false,
  },
  showTabLink: {
    type: Boolean,
    default: false,
  },
  settingsHref: {
    type: String,
    default: 'options.html',
  },
  interactive: {
    type: Boolean,
    default: true,
  },
  autofocus: {
    type: Boolean,
    default: false,
  },
  selectedRecordId: {
    type: String,
    default: null,
  },
  selectedSenseId: {
    type: String,
    default: null,
  },
  relationPages: {
    type: Object,
    default: null,
  },
});

const emit = defineEmits([
  'update:query',
  'submit',
  'clear',
  'relation',
  'back',
  'retry',
  'open-settings',
  'open-tab',
  'select-candidate',
  'relation-page',
]);

const searchBar = ref(null);
const resultRefs = new Map();
const resultInstances = new Map();

const EMPTY_REASONS = Object.freeze({
  noExactMatch: 'no-exact-match',
  relationTargetNotFound: 'relation-target-not-found',
});

const isReady = computed(() => (
  props.records.length > 0
  && (props.status === SEARCH_STATUS.ready || props.status === SEARCH_STATUS.loading)
));
const isInitialLoading = computed(() => (
  props.status === SEARCH_STATUS.loading && props.records.length === 0
));
const isStart = computed(() => props.status === SEARCH_STATUS.idle || isInitialLoading.value);
const isScrolled = ref(false);

function updateScrolled() {
  isScrolled.value = window.scrollY > 0;
}

onMounted(() => {
  if (!props.wide || typeof window === 'undefined') return;
  window.addEventListener('scroll', updateScrolled, { passive: true });
  updateScrolled();
});

onBeforeUnmount(() => {
  if (typeof window === 'undefined') return;
  window.removeEventListener('scroll', updateScrolled);
});

const isRelationTarget = computed(() => isReady.value && props.mode === 'relation-target');
const showBack = computed(() => (
  props.interactive
  && props.canGoBack
  && props.status === SEARCH_STATUS.ready
  && props.mode === SEARCH_MODES.relationTarget
  && props.records.length > 0
));
function definitionLabel(record, sense, senseIndex) {
  if (typeof sense?.gloss === 'string' && sense.gloss.length > 0) {
    return sense.gloss.split('\n')[0];
  }

  const definitionGroup = sense?.groups?.find(({ kind }) => kind === 'definition');
  const definition = definitionGroup?.items?.[0];
  return definition?.text || definition?.gloss || `${record.lemma} 뜻 ${senseIndex + 1}`;
}

const allCandidateOptions = computed(() => {
  if (
    !props.interactive
    || props.mode !== SEARCH_MODES.exact
    || props.status !== SEARCH_STATUS.ready
  ) {
    return [];
  }

  return expandExactSearchCandidates(props.records).map((candidate) => ({
    isMore: candidate.isMore,
    key: candidate.key,
    recordId: candidate.recordId,
    senseId: candidate.senseId,
    label: candidate.isSenseChoice
      ? firstSentence(definitionLabel(candidate.record, candidate.sense, candidate.senseIndex))
      : candidate.record.lemma,
  }));
});

// 더보기: meanings beyond the default view stay hidden until requested (or until one of them is selected).
const showAllCandidates = ref(false);
watch(() => props.records, () => {
  showAllCandidates.value = false;
});
const candidateOptions = computed(() => (
  showAllCandidates.value
    ? allCandidateOptions.value
    : allCandidateOptions.value.filter((option) => (
      !option.isMore
      || (option.recordId === props.selectedRecordId && option.senseId === props.selectedSenseId)
    ))
));
const hiddenCandidateCount = computed(() => (
  allCandidateOptions.value.length - candidateOptions.value.length
));
const candidateListEnabled = computed(() => allCandidateOptions.value.length > 1);
const selectedCandidateOption = computed(() => {
  if (!candidateListEnabled.value) return null;

  const selected = candidateOptions.value.find((option) => (
    option.recordId === props.selectedRecordId
    && option.senseId === props.selectedSenseId
  ));
  if (selected) return selected;

  const firstForRecord = candidateOptions.value.find((option) => (
    option.recordId === props.selectedRecordId
  ));
  return firstForRecord || candidateOptions.value[0] || null;
});
const selectedCandidateRecordId = computed(() => (
  selectedCandidateOption.value?.recordId ?? props.selectedRecordId ?? null
));
const selectedCandidateSenseId = computed(() => (
  selectedCandidateOption.value?.senseId ?? props.selectedSenseId ?? null
));
const selectedCandidateIndex = computed(() => (
  candidateOptions.value.findIndex(({ key }) => key === selectedCandidateOption.value?.key)
));
const visibleRecords = computed(() => {
  if (!candidateListEnabled.value) return props.records;

  const selectedRecordId = selectedCandidateRecordId.value;
  return props.records.filter((record) => record.id === selectedRecordId);
});
const backgroundPreset = computed(() => getBackgroundPreset(props.settings?.background));
const statePresentation = computed(() => {
  if (props.status === SEARCH_STATUS.loading) {
    return {
      category: 'loading',
      title: '검색 중입니다.',
      description: '잠시만 기다려 주세요.',
    };
  }

  if (props.status === SEARCH_STATUS.empty) {
    if (props.emptyReason === EMPTY_REASONS.relationTargetNotFound) {
      return {
        category: 'relation-target',
        title: '관계 대상을 찾을 수 없습니다.',
        description: '이 관계어는 현재 사전에서 확인되지 않습니다.',
      };
    }
    if (props.emptyReason === SEARCH_UNSUPPORTED_REASONS.referenceOnly) {
      return {
        category: 'unsupported',
        title: '관계어는 직접 검색할 수 없습니다.',
        description: '검색 결과에서 관계어를 눌러 탐색해 주세요.',
      };
    }
    if (props.emptyReason === SEARCH_UNSUPPORTED_REASONS.internalWhitespace) {
      return {
        category: 'unsupported',
        title: '지원하지 않는 입력 형식입니다.',
        description: '표현은 사전에 등록된 공백 그대로 입력해 주세요.',
      };
    }
    if (props.emptyReason === SEARCH_UNSUPPORTED_REASONS.emptyAfterNormalization) {
      return {
        category: 'unsupported',
        title: '검색어를 입력해 주세요.',
        description: '',
      };
    }
    return {
      category: 'no-data',
      title: '사전에 없는 말입니다.',
      description: '자주 쓰는 말이라면 등록을 요청해 보세요.',
    };
  }

  if (props.error?.kind === 'load') {
    return {
      category: 'runtime',
      title: '사전을 불러오지 못했습니다.',
      description: '확장 프로그램을 업데이트하거나 다시 설치한 뒤 다시 시도해 주세요.',
    };
  }
  if (props.error?.kind === 'query') {
    return {
      category: 'runtime',
      title: '검색을 처리하지 못했습니다.',
      description: '잠시 후 다시 시도해 주세요.',
    };
  }
  return {
    category: 'unknown',
    title: '결과를 표시할 수 없습니다.',
    description: '',
  };
});

const statusTitle = computed(() => statePresentation.value.title);
const statusDescription = computed(() => statePresentation.value.description);

const showRetry = computed(() => props.status === SEARCH_STATUS.error);

function setResultRef(recordId, instance) {
  const element = instance?.$el || instance;
  if (element) {
    resultRefs.set(recordId, element);
    resultInstances.set(recordId, instance);
  } else {
    resultRefs.delete(recordId);
    resultInstances.delete(recordId);
  }
}

function focusSearch() {
  searchBar.value?.focus();
}

function focusCandidateAt(index, event) {
  if (!candidateListEnabled.value || candidateOptions.value.length === 0) return;

  const boundedIndex = Math.max(0, Math.min(index, candidateOptions.value.length - 1));
  const option = candidateOptions.value[boundedIndex];
  if (!option) return;

  event?.preventDefault();
  emit('select-candidate', option);
  nextTick(() => resultInstances.get(option.recordId)?.focusCandidate?.(option.key));
}

function moveCandidate(direction, event) {
  if (!candidateListEnabled.value) return;

  const currentIndex = selectedCandidateIndex.value;
  const nextIndex = currentIndex < 0
    ? direction === 'next' ? 0 : candidateOptions.value.length - 1
    : currentIndex + (direction === 'next' ? 1 : -1);
  focusCandidateAt(nextIndex, event);
}

function handleSearchBarNavigation({ direction, event }) {
  if (!candidateListEnabled.value) return;

  const currentIndex = selectedCandidateIndex.value;
  focusCandidateAt(
    currentIndex < 0
      ? direction === 'next' ? 0 : candidateOptions.value.length - 1
      : currentIndex,
    event,
  );
}

function handleCandidateFocus(option) {
  if (candidateListEnabled.value) {
    emit('select-candidate', option);
  }
}

function focusCandidateResult(recordId) {
  nextTick(() => {
    const result = resultRefs.get(recordId);
    if (!result) return;

    const firstRelation = result.querySelector('.relation-link:not(.is-static)');
    (firstRelation || result).focus?.();
  });
}

function handleCandidateKeydown({ option, event }) {
  if (!candidateListEnabled.value) return;

  if (event.key === 'ArrowDown') {
    moveCandidate('next', event);
    return;
  }
  if (event.key === 'ArrowUp') {
    moveCandidate('previous', event);
    return;
  }
  if (event.key === 'Enter') {
    event.preventDefault();
    emit('select-candidate', option);
    focusCandidateResult(option.recordId);
    return;
  }
  if (event.key === 'Escape') {
    event.preventDefault();
    focusSearch();
  }
}

defineExpose({ focusSearch });
</script>

<template>
  <section
    class="dictionary-panel"
    :class="[
      {
        'is-compact': compact,
        'is-wide': wide,
        'is-start': wide && isStart,
        'is-scrolled': wide && isScrolled,
        'has-results': isReady,
        'is-relation-target': isRelationTarget,
      },
      `state-${status}`,
    ]"
    :aria-busy="status === SEARCH_STATUS.loading"
    :data-background-preset="backgroundPreset.key"
    :style="{ '--dictionary-panel-background': backgroundPreset.color }"
    data-dictionary-panel
  >
    <div class="dictionary-search-region">
      <h1 v-if="wide && isStart" class="tab-logo"><span>T</span>ypewriter</h1>
      <SearchBar
        ref="searchBar"
        :model-value="query"
        :compact="compact"
        :wide="wide"
        :hero="isStart"
        :autofocus="autofocus"
        :readonly="!interactive"
        @update:model-value="emit('update:query', $event)"
        @submit="emit('submit', $event)"
        @clear="emit('clear')"
        @navigate-candidates="handleSearchBarNavigation"
      />
    </div>

    <div v-if="isReady" class="dictionary-scroll-region">
      <DictionaryResult
        v-for="record in visibleRecords"
        :key="record.id"
        :ref="(instance) => setResultRef(record.id, instance)"
        :record="record"
        :settings="settings"
        :compact="compact"
        :wide="wide"
        :interactive="interactive"
        :show-back="showBack"
        :candidate-options="candidateOptions"
        :hidden-candidate-count="hiddenCandidateCount"
        :candidates-expanded="showAllCandidates"
        :selected-record-id="selectedCandidateRecordId"
        :selected-sense-id="selectedCandidateSenseId"
        :relation-pages="relationPages"
        @relation="emit('relation', $event)"
        @relation-page="emit('relation-page', $event)"
        @back="emit('back')"
        @select-candidate="emit('select-candidate', $event)"
        @toggle-more-candidates="showAllCandidates = !showAllCandidates"
        @candidate-focus="handleCandidateFocus"
        @candidate-keydown="handleCandidateKeydown"
      />
      <ProductFooter
        :compact="compact"
        :wide="wide"
        :settings-href="settingsHref"
        :show-tab-link="showTabLink"
        @open-settings="emit('open-settings')"
        @open-tab="emit('open-tab')"
      />
    </div>

    <div
      v-else-if="status === SEARCH_STATUS.idle || isInitialLoading"
      class="dictionary-empty-region"
      :class="{ 'is-loading': isInitialLoading }"
    >
      <ProductFooter
        :compact="compact"
        :wide="wide"
        :settings-href="settingsHref"
        :show-tab-link="showTabLink"
        @open-settings="emit('open-settings')"
        @open-tab="emit('open-tab')"
      />
    </div>

    <div
      v-else
      class="dictionary-state-region"
      :class="{ 'is-empty': status === SEARCH_STATUS.empty }"
      :data-search-state="status"
      :data-search-category="statePresentation.category"
      :data-search-reason="emptyReason || undefined"
      :data-search-error-code="error?.code || undefined"
      :data-search-error-kind="error?.kind || undefined"
      role="status"
      aria-live="polite"
    >
      <div class="state-copy">
        <strong>{{ statusTitle }}</strong>
        <span v-if="statusDescription">{{ statusDescription }}</span>
      </div>
      <button
        v-if="showRetry"
        class="retry-button"
        type="button"
        @click="emit('retry')"
      >다시 시도</button>
      <ProductFooter
        :compact="compact"
        :wide="wide"
        :settings-href="settingsHref"
        :show-tab-link="showTabLink"
        @open-settings="emit('open-settings')"
        @open-tab="emit('open-tab')"
      />
    </div>
  </section>
</template>

<style scoped>
.dictionary-panel {
  --tw-color-text: #2b2927;
  --tw-color-text-secondary: #5f5955;
  --tw-color-text-muted: #77716b;
  --tw-color-text-faint: #968f89;
  --tw-color-surface: #fff;
  --tw-color-panel-border: #e1ddda;
  --tw-color-border: #e1ddda;
  --tw-color-divider: #e1ddda;
  --tw-color-footer-divider: #d8d3cf;
  --tw-color-hover: rgba(126, 67, 62, 0.08);
  --tw-color-accent: #e5534b;
  --tw-color-on-accent: #fff;
  --tw-color-accent-text: #7e433e;
  --tw-color-page-glyph: #f2e8e4;
  --tw-color-page-glyph-hover: #e8d6d0;
  --tw-color-page-glyph-text: #8e5b54;

  display: flex;
  width: 480px;
  max-width: 100vw;
  flex-direction: column;
  gap: 8px;
  padding: 10px 10px 8px;
  overflow: hidden;
  border: 1px solid var(--tw-color-panel-border);
  background: var(--dictionary-panel-background, #f6f3ee);
  box-shadow: 0 4px 14px rgba(26, 36, 51, 0.12);
}

.dictionary-panel[data-background-preset="starry-night"] {
  --tw-color-text: #e8eaed;
  --tw-color-text-secondary: #bdc1c6;
  --tw-color-text-muted: #9aa0a6;
  --tw-color-text-faint: #5f6368;
  --tw-color-surface: #303134;
  --tw-color-panel-border: #202124;
  --tw-color-border: #5f6368;
  --tw-color-divider: #3c4043;
  --tw-color-footer-divider: #3c4043;
  --tw-color-hover: #3c4043;
  --tw-color-accent: #e58b8b;
  --tw-color-on-accent: #202124;
  --tw-color-accent-text: #e58b8b;
  --tw-color-page-glyph: #3c4043;
  --tw-color-page-glyph-hover: #5f6368;
  --tw-color-page-glyph-text: #e58b8b;

  color-scheme: dark;
}

.dictionary-search-region {
  display: contents;
}

.dictionary-scroll-region {
  display: flex;
  min-height: 0;
  max-height: 487px;
  flex-direction: column;
  gap: 8px;
  padding: 8px 4px 0;
  overflow-y: auto;
  scrollbar-color: var(--tw-color-text-faint) transparent;
  scrollbar-width: thin;
}

.dictionary-scroll-region::-webkit-scrollbar {
  width: 4px;
}

.dictionary-scroll-region::-webkit-scrollbar-track {
  background: transparent;
}

.dictionary-scroll-region::-webkit-scrollbar-thumb {
  border-radius: 999px;
  background: var(--tw-color-text-faint);
}

.dictionary-scroll-region :deep(.dictionary-result + .dictionary-result) {
  padding-top: 12px;
  border-top: 1px solid var(--tw-color-divider);
}

.retry-button:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 2px;
  border-radius: 3px;
}

.dictionary-empty-region,
.dictionary-state-region {
  display: flex;
  min-height: 20px;
  flex-direction: column;
  gap: 8px;
}

.dictionary-state-region {
  min-height: 104px;
  justify-content: center;
  padding: 8px 4px 0;
}

.dictionary-state-region.is-empty {
  min-height: 104px;
  padding: 0 4px;
  justify-content: flex-start;
}

.dictionary-state-region.is-empty .state-copy {
  flex: 1 1 auto;
  min-height: 0;
  gap: 0;
  justify-content: center;
}

.state-copy {
  display: flex;
  flex-direction: column;
  gap: 4px;
  color: var(--tw-color-text-muted);
  text-align: center;
}

.state-copy strong {
  color: var(--tw-color-text-secondary);
  font-size: 14px;
}

.state-copy span {
  font-size: 12px;
  line-height: 18px;
}

.retry-button {
  align-self: center;
  min-height: 28px;
  padding: 4px 12px;
  border: 1px solid var(--tw-color-accent);
  border-radius: 6px;
  background: var(--tw-color-surface);
  color: var(--tw-color-accent-text);
  cursor: pointer;
  font: inherit;
  font-size: 12px;
  font-weight: 700;
}

.dictionary-panel.is-compact {
  width: 420px;
  gap: 7px;
  padding: 8.75px 8.75px 7px;
}

.dictionary-panel.is-compact .dictionary-scroll-region {
  max-height: none;
  gap: 7px;
  padding: 7px 3.5px 0;
  overflow-y: visible;
  scrollbar-width: none;
}

.dictionary-panel.is-compact.has-results .dictionary-scroll-region {
  min-height: 0;
}

.dictionary-panel.is-compact .dictionary-scroll-region :deep(.dictionary-result + .dictionary-result) {
  padding-top: 10.5px;
}

.dictionary-panel.is-compact .dictionary-state-region {
  min-height: 92px;
  padding-top: 7px;
}

.dictionary-panel.is-compact .state-copy strong {
  font-size: 12.25px;
}

.dictionary-panel.is-compact .state-copy span,
.dictionary-panel.is-compact .retry-button {
  font-size: 10.5px;
}

.dictionary-panel.is-compact .dictionary-scroll-region::-webkit-scrollbar {
  display: none;
}

/* tab.html (#13380): no popup card, fixed width or result height limit; the page scrolls. */
.dictionary-panel.is-wide {
  --tw-color-input-border: #c1b9b0;
  --tw-color-link-strong: #c73f38;

  width: 100%;
  max-width: none;
  min-height: 100vh;
  gap: 0;
  padding: 0;
  overflow: visible;
  border: 0;
  box-shadow: none;
}

.dictionary-panel.is-wide[data-background-preset="starry-night"] {
  --tw-color-input-border: #5f6368;
  --tw-color-link-strong: #e58b8b;
}

.dictionary-panel.is-wide .dictionary-search-region {
  position: sticky;
  z-index: 2;
  top: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 16px 24px;
  border-bottom: 1px solid var(--tw-color-divider);
  background: var(--dictionary-panel-background, #f6f3ee);
  transition: box-shadow 120ms ease;
}

.dictionary-panel.is-wide.is-scrolled .dictionary-search-region {
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.08);
}

.dictionary-panel.is-wide .dictionary-search-region > .search-row {
  max-width: 480px;
}

.dictionary-panel.is-wide.is-start .dictionary-search-region {
  position: static;
  padding: max(32px, calc(100vh / 3 - 112px)) 24px 0;
  border-bottom: 0;
  background: transparent;
  box-shadow: none;
}

.dictionary-panel.is-wide.is-start .dictionary-search-region > .search-row {
  max-width: 560px;
}

.tab-logo {
  margin: 0 0 28px;
  color: var(--tw-color-text);
  font-size: 48px;
  font-weight: 700;
  line-height: 56px;
  white-space: nowrap;
}

.tab-logo span {
  color: var(--tw-color-accent);
}

.dictionary-panel.is-wide .dictionary-scroll-region,
.dictionary-panel.is-wide .dictionary-empty-region,
.dictionary-panel.is-wide .dictionary-state-region {
  width: 100%;
  max-width: 768px;
  margin: 0 auto;
  padding: 32px 24px;
}

.dictionary-panel.is-wide .dictionary-scroll-region {
  max-height: none;
  gap: 24px;
  overflow: visible;
}

.dictionary-panel.is-wide .dictionary-scroll-region :deep(.dictionary-result + .dictionary-result) {
  padding-top: 24px;
}

.dictionary-panel.is-wide .dictionary-empty-region {
  flex: 1 1 auto;
  justify-content: flex-end;
  gap: 0;
}

.dictionary-panel.is-wide .dictionary-state-region,
.dictionary-panel.is-wide .dictionary-state-region.is-empty {
  min-height: 0;
  justify-content: flex-start;
  gap: 24px;
}

.dictionary-panel.is-wide .dictionary-state-region .state-copy {
  flex: 0 0 auto;
  gap: 8px;
  padding: 48px 0 24px;
}

.dictionary-panel.is-wide .state-copy strong {
  font-size: 18px;
}

.dictionary-panel.is-wide .state-copy span,
.dictionary-panel.is-wide .retry-button {
  font-size: 14px;
  line-height: 22px;
}

.dictionary-panel.is-wide .retry-button {
  min-height: 36px;
  padding: 6px 16px;
}
</style>
