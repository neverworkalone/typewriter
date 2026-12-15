<script setup>
import { computed, nextTick, ref, watch } from 'vue';

import { isPagedRelationGroup, pageRelationItems } from '../domain/relation-paging.js';
import { DEFAULT_DEFINITION_LIMIT } from '../runtime/meaning-order.js';
import { DEFAULT_SETTINGS } from '../ui/settings.js';

const props = defineProps({
  record: {
    type: Object,
    required: true,
  },
  settings: {
    type: Object,
    default: () => DEFAULT_SETTINGS,
  },
  compact: {
    type: Boolean,
    default: false,
  },
  wide: {
    type: Boolean,
    default: false,
  },
  interactive: {
    type: Boolean,
    default: true,
  },
  showBack: {
    type: Boolean,
    default: false,
  },
  candidateOptions: {
    type: Array,
    default: () => [],
  },
  hiddenCandidateCount: {
    type: Number,
    default: 0,
  },
  candidatesExpanded: {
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
  'relation',
  'back',
  'select-candidate',
  'toggle-more-candidates',
  'candidate-focus',
  'candidate-keydown',
  'relation-page',
]);

const senses = computed(() => (Array.isArray(props.record.senses) ? props.record.senses : []));
const settings = computed(() => props.settings || DEFAULT_SETTINGS);
const showCandidatePicker = computed(() => (
  props.candidateOptions.length + props.hiddenCandidateCount > 1
));
const showCandidateToggle = computed(() => (
  props.interactive && (props.hiddenCandidateCount > 0 || props.candidatesExpanded)
));
const selectedCandidateKey = computed(() => {
  if (!showCandidatePicker.value) return null;

  const selected = props.candidateOptions.find((option) => (
    option.recordId === props.selectedRecordId
    && option.senseId === props.selectedSenseId
  ));
  return selected?.key || props.candidateOptions[0]?.key || null;
});
const selectedSense = computed(() => {
  if (!showCandidatePicker.value) return null;

  const selectedOption = props.candidateOptions.find(({ key }) => (
    key === selectedCandidateKey.value
  ));
  return senses.value.find(({ id }) => id === selectedOption?.senseId)
    || senses.value[0]
    || null;
});
const visibleSenses = computed(() => {
  if (!showCandidatePicker.value) return senses.value;
  return selectedSense.value ? [selectedSense.value] : [];
});
const isPolysemous = computed(() => visibleSenses.value.length > 1);
const hasVisibleSenseRelations = computed(() => (
  visibleSenses.value.some((sense) => sense.hasRelations)
));
const candidateRefs = new Map();
const localRelationPages = ref({});

function pageKey(sense, group) {
  return `${props.record.id}:${sense.id}:${group.id}`;
}

function pagedItems(sense, group) {
  const key = pageKey(sense, group);
  const page = props.relationPages?.[key] ?? localRelationPages.value[key] ?? 1;
  return pageRelationItems(group.id, group.items, page);
}

function hasPagination(group, page) {
  return props.interactive && isPagedRelationGroup(group.id) && page.pageCount > 1;
}

// The popup keeps its inline arrows; the wide tab layout shows the same controls beside the section title.
function hasInlinePagination(group, page) {
  return !props.wide && hasPagination(group, page);
}

function hasHeaderPagination(group, page) {
  return props.wide && hasPagination(group, page);
}

// 뜻풀이 더보기: a meaning shows its first three definitions until expanded. The state is per displayed sense and is
// dropped whenever the result, the selected candidate or the displayed senses change, so it never leaks to another one.
const expandedDefinitions = ref({});
const isDefinitionExpanded = (sense) => expandedDefinitions.value[sense.id] === true;
function visibleDefinitionItems(sense, group) {
  return isDefinitionExpanded(sense) ? group.items : group.items.slice(0, DEFAULT_DEFINITION_LIMIT);
}
const hasHiddenDefinitions = (group) => group.items.length > DEFAULT_DEFINITION_LIMIT;
function toggleDefinitions(sense) {
  expandedDefinitions.value = { ...expandedDefinitions.value, [sense.id]: !isDefinitionExpanded(sense) };
}
watch(
  () => [props.record, selectedCandidateKey.value],
  () => {
    expandedDefinitions.value = {};
  },
);

async function changeRelationPage(sense, group, page, event) {
  const key = pageKey(sense, group);
  const section = event.currentTarget.closest('.result-section');
  const scrollRegion = section?.closest('.dictionary-scroll-region');
  const sectionTop = section?.getBoundingClientRect().top;
  const direction = event.currentTarget.dataset.pageDirection;
  const nextPage = pageRelationItems(group.id, group.items, page);
  if (nextPage.page === pagedItems(sense, group).page) return;

  if (!props.relationPages) {
    localRelationPages.value = { ...localRelationPages.value, [key]: nextPage.page };
  }
  emit('relation-page', { key, page: nextPage.page });

  await nextTick();
  if (section && scrollRegion && Number.isFinite(sectionTop)) {
    scrollRegion.scrollTop += section.getBoundingClientRect().top - sectionTop;
  }

  const focusDirection = direction === 'next'
    ? (nextPage.hasNext ? 'next' : 'previous')
    : (nextPage.hasPrevious ? 'previous' : 'next');
  section?.querySelector(`[data-page-direction="${focusDirection}"]`)?.focus?.({ preventScroll: true });
}

function isGroupVisible(group) {
  return settings.value[group.id] !== false && Array.isArray(group.items) && group.items.length > 0;
}

function visibleGroups(sense) {
  return (sense.groups || []).filter(isGroupVisible);
}

// Display-only numbering of the source glosses inside one selected record (multi-sense, Issue #820).
function definitionNumber(index) {
  return `${index + 1}.`;
}

function relationText(relation) {
  return relation.text || relation.label || relation.targetLemma || relation.targetId;
}

function relationTargetId(relation) {
  return relation.action?.targetRecordId || relation.targetId;
}

function relationLinkTag(relation) {
  return props.interactive && relationTargetId(relation) ? 'button' : 'span';
}

function openRelation(relation) {
  if (props.interactive) {
    emit('relation', relation);
  }
}

function setCandidateRef(key, element) {
  if (element) {
    candidateRefs.set(key, element);
  } else {
    candidateRefs.delete(key);
  }
}

function focusCandidate(key) {
  candidateRefs.get(key)?.focus?.();
}

defineExpose({ focusCandidate });
</script>

<template>
  <article
    class="dictionary-result"
    :class="{ 'is-compact': compact, 'is-wide': wide }"
    data-dictionary-record
    :data-record-id="record.id"
    tabindex="-1"
  >
    <header class="result-header">
      <h2>{{ record.lemma }}</h2>
      <button
        v-if="showBack"
        class="back-button"
        type="button"
        aria-label="이전 결과로 돌아가기"
        @click="emit('back')"
      >← 뒤로</button>
    </header>
    <div v-if="!showCandidatePicker" class="result-divider" aria-hidden="true"></div>

    <div
      v-if="showCandidatePicker"
      class="candidate-list"
      role="listbox"
      aria-label="검색 후보"
    >
      <button
        v-for="(option, optionIndex) in candidateOptions"
        :key="option.key"
        :ref="(element) => setCandidateRef(option.key, element)"
        class="candidate-option"
        :class="{ 'is-selected': option.key === selectedCandidateKey }"
        :id="`search-candidate-${option.key}`"
        :data-record-id="option.recordId"
        :data-sense-id="option.senseId || undefined"
        role="option"
        type="button"
        tabindex="-1"
        :aria-selected="String(option.key === selectedCandidateKey)"
        :aria-posinset="optionIndex + 1"
        :aria-setsize="candidateOptions.length + hiddenCandidateCount"
        @focus="emit('candidate-focus', option)"
        @keydown="emit('candidate-keydown', { option, event: $event })"
        @click="emit('select-candidate', option)"
      >
        <span class="candidate-indicator" aria-hidden="true"></span>
        <span class="candidate-label">{{ option.label }}</span>
      </button>
      <button
        v-if="showCandidateToggle"
        class="relation-more candidate-more"
        type="button"
        :aria-expanded="String(candidatesExpanded)"
        @click="emit('toggle-more-candidates')"
      >{{ candidatesExpanded ? '접기' : `더보기 (${hiddenCandidateCount})` }}</button>
    </div>

    <div v-if="senses.length === 0" class="result-no-senses">
      표시할 뜻풀이가 없습니다.
    </div>

    <section
      v-for="(sense, senseIndex) in visibleSenses"
      :key="sense.id"
      class="sense-block"
      :class="{ 'is-polysemous': isPolysemous }"
      :data-sense-id="sense.id"
    >
      <div v-if="isPolysemous" class="sense-label">
        뜻 {{ senseIndex + 1 }}<span v-if="sense.pos"> · {{ sense.pos }}</span>
      </div>

      <template v-if="visibleGroups(sense).length > 0">
        <section
          v-for="(group, groupIndex) in visibleGroups(sense)"
          :key="`${sense.id}-${group.id}`"
          class="result-section"
          :class="{
            'is-definition': group.kind === 'definition',
            'has-inline-pagination': hasInlinePagination(group, pagedItems(sense, group)),
          }"
          :data-group-id="group.id"
        >
          <div
            v-if="group.kind !== 'definition' && hasHeaderPagination(group, pagedItems(sense, group))"
            class="section-header"
          >
            <h3>{{ group.label }}</h3>
            <div
              v-for="page in [pagedItems(sense, group)]"
              :key="`${sense.id}-${group.id}-header-page`"
              class="relation-pagination"
            >
              <button
                class="relation-header-page-button"
                type="button"
                data-page-direction="previous"
                :disabled="!page.hasPrevious"
                :aria-label="`${group.label} 이전 20개`"
                @click="changeRelationPage(sense, group, page.page - 1, $event)"
              ><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M13 8H3M6.5 4.5 3 8l3.5 3.5" /></svg></button>
              <span class="relation-page-count" aria-hidden="true">{{ page.page }} / {{ page.pageCount }}</span>
              <button
                class="relation-header-page-button"
                type="button"
                data-page-direction="next"
                :disabled="!page.hasNext"
                :aria-label="`${group.label} 다음 20개`"
                @click="changeRelationPage(sense, group, page.page + 1, $event)"
              ><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8h10M9.5 4.5 13 8l-3.5 3.5" /></svg></button>
            </div>
          </div>
          <h3 v-else>{{ group.label }}</h3>
          <template v-if="group.kind === 'definition'">
            <p
              v-for="(item, itemIndex) in visibleDefinitionItems(sense, group)"
              :key="item.id"
              class="definition-text"
            >
              <span v-if="group.items.length > 1" class="definition-number">{{ definitionNumber(itemIndex) }}</span>{{ group.items.length > 1 ? ' ' : '' }}{{ item.text || item.gloss }}
            </p>
            <button
              v-if="interactive && hasHiddenDefinitions(group)"
              class="relation-more definition-more"
              type="button"
              :aria-expanded="String(isDefinitionExpanded(sense))"
              @click="toggleDefinitions(sense)"
            >{{ isDefinitionExpanded(sense) ? '뜻풀이 접기' : `뜻풀이 더보기 (${group.items.length - DEFAULT_DEFINITION_LIMIT})` }}</button>
          </template>
          <template v-else>
            <div
              v-for="page in [pagedItems(sense, group)]"
              :key="`${sense.id}-${group.id}-relation-page`"
              class="relation-list"
              :class="{ 'has-inline-pagination': hasInlinePagination(group, page) }"
            >
              <span
                v-for="(relation, relationIndex) in page.items"
                :key="relation.id"
                class="relation-entry"
                :class="{
                  'has-previous-page': hasInlinePagination(group, page) && page.hasPrevious && relationIndex === 0,
                  'has-next-page': hasInlinePagination(group, page) && page.hasNext && relationIndex === page.items.length - 1,
                }"
              >
                <button
                  v-if="hasInlinePagination(group, page) && page.hasPrevious && relationIndex === 0"
                  class="relation-page-button"
                  type="button"
                  data-page-direction="previous"
                  :aria-label="`${group.label} 이전 20개`"
                  @click="changeRelationPage(sense, group, page.page - 1, $event)"
                ><span class="relation-page-glyph" aria-hidden="true"><svg viewBox="0 0 16 16"><path d="M11.8 8h-7M7.5 5.1 4.6 8l2.9 2.9" /></svg></span></button>
                <component
                  :is="relationLinkTag(relation)"
                  class="relation-link"
                  :class="{
                    'is-static': !relationTargetId(relation),
                    'is-disabled': !interactive && relationTargetId(relation),
                  }"
                  :type="relationLinkTag(relation) === 'button' ? 'button' : undefined"
                  :data-target-record-id="relationTargetId(relation) || undefined"
                  :title="relation.note || undefined"
                  @click="relationTargetId(relation) && openRelation(relation)"
                >{{ relationText(relation) }}</component>
                <span
                  v-if="relationIndex < page.items.length - 1"
                  class="relation-separator"
                  aria-hidden="true"
                >·</span>
                <button
                  v-if="hasInlinePagination(group, page) && page.hasNext && relationIndex === page.items.length - 1"
                  class="relation-page-button"
                  type="button"
                  data-page-direction="next"
                  :aria-label="`${group.label} 다음 20개`"
                  @click="changeRelationPage(sense, group, page.page + 1, $event)"
                ><span class="relation-page-glyph" aria-hidden="true"><svg viewBox="0 0 16 16"><path d="M4.2 8h7M8.5 5.1 11.4 8l-2.9 2.9" /></svg></span></button>
              </span>
              <span
                v-if="hasPagination(group, page)"
                class="relation-page-status sr-only"
                role="status"
                aria-live="polite"
                aria-atomic="true"
              >{{ group.label }} {{ page.start }}–{{ page.end }} / 전체 {{ page.total }}개</span>
            </div>
          </template>
          <div
            v-if="groupIndex === 0 && group.kind === 'definition'"
            class="definition-divider"
            aria-hidden="true"
          ></div>
        </section>
      </template>
      <p v-else class="no-visible-groups">표시할 항목이 없습니다.</p>
    </section>

    <p
      v-if="!hasVisibleSenseRelations"
      class="editorial-gap-note"
      data-editorial-gap
    >연결된 관계어는 아직 정리되지 않았습니다.</p>
  </article>
</template>

<style scoped>
.dictionary-result {
  width: 100%;
  color: var(--tw-color-text);
}

.dictionary-result:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 3px;
  border-radius: 3px;
}

.result-header {
  display: flex;
  min-height: 28px;
  gap: 16px;
  align-items: center;
  overflow: hidden;
}

.result-header h2 {
  margin: 0;
  font-size: 20px;
  font-weight: 700;
  line-height: 28px;
  white-space: nowrap;
}

.back-button {
  flex: 0 0 auto;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--tw-color-accent-text);
  cursor: pointer;
  font: inherit;
  font-size: 14px;
  font-weight: 500;
  line-height: 17px;
  white-space: nowrap;
}

.back-button:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 2px;
  border-radius: 2px;
}

.result-divider,
.definition-divider {
  width: 100%;
  height: 1px;
  background: var(--tw-color-divider);
}

.result-divider {
  margin: 8px 0;
}

.candidate-list {
  display: flex;
  width: max-content;
  min-width: 200px;
  max-width: 100%;
  flex-direction: column;
  gap: 1px;
  align-self: flex-start;
  margin: 8px 0 9px;
  padding: 2px 10px 2px 9px;
  border: 1px solid var(--tw-color-border);
  border-radius: 8px;
  background: var(--tw-color-surface);
}

.candidate-option {
  display: flex;
  width: 100%;
  min-width: 0;
  min-height: 20px;
  align-items: center;
  gap: 5px;
  padding: 2px 0 2px 7px;
  border: 0;
  background: transparent;
  color: var(--tw-color-accent-text);
  cursor: pointer;
  font: inherit;
  font-size: 13px;
  line-height: normal;
  text-align: left;
}

.candidate-option.is-selected {
  color: var(--tw-color-text);
  font-weight: 500;
}

.candidate-indicator {
  flex: 0 0 2px;
  width: 2px;
  height: 16px;
  border-radius: 1px;
  background: transparent;
}

.candidate-option.is-selected .candidate-indicator {
  background: var(--tw-color-accent);
}

.candidate-label {
  min-width: 0;
  flex: 1 1 auto;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.candidate-option:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 2px;
  border-radius: 2px;
}

.sense-block + .sense-block {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--tw-color-divider);
}

.sense-label {
  margin-bottom: 6px;
  color: var(--tw-color-text-secondary);
  font-size: 11px;
  font-weight: 700;
}

.result-section {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 3px;
  overflow: hidden;
  line-height: 1.35;
}

.result-section + .result-section {
  margin-top: 8px;
}

.result-section h3 {
  margin: 0;
  color: var(--tw-color-text-secondary);
  font-size: 12px;
  font-weight: 700;
  line-height: 14px;
  white-space: nowrap;
}

.definition-text {
  margin: 0;
  color: var(--tw-color-text);
  font-size: 14px;
  line-height: 22px;
  overflow-wrap: anywhere;
}

.definition-number {
  color: var(--tw-color-text-muted);
}

.definition-divider {
  margin-top: 5px;
}

.relation-list {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  column-gap: 8px;
  row-gap: 4px;
  overflow: hidden;
  white-space: normal;
}

.relation-list .relation-entry {
  display: contents;
}

.relation-list.has-inline-pagination {
  align-items: baseline;
  column-gap: 0;
  row-gap: 0;
  overflow: visible;
}

.relation-list.has-inline-pagination .relation-entry {
  display: inline-flex;
  position: relative;
  align-items: baseline;
}

.relation-list.has-inline-pagination .relation-entry.has-previous-page {
  padding-left: 28px;
}

.relation-list.has-inline-pagination .relation-entry.has-next-page {
  padding-right: 32px;
}

.result-section.has-inline-pagination > h3,
.relation-list.has-inline-pagination .relation-link,
.relation-list.has-inline-pagination .relation-separator {
  position: relative;
  z-index: 1;
}

.relation-link {
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--tw-color-accent-text);
  cursor: pointer;
  font: inherit;
  font-size: 14px;
  font-weight: 500;
  line-height: 17px;
  text-align: left;
}

.relation-more {
  align-self: flex-start;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--tw-color-text-secondary);
  cursor: pointer;
  font: inherit;
  font-size: 12px;
  line-height: 16px;
}

.relation-more:hover {
  color: var(--tw-color-accent-text);
}

.relation-more:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 2px;
  border-radius: 2px;
}

.relation-page-button {
  display: inline-flex;
  position: absolute;
  z-index: 0;
  bottom: 0;
  flex: 0 0 32px;
  width: 32px;
  height: 32px;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--tw-color-accent-text);
  cursor: pointer;
  font: inherit;
  font-size: 18px;
  font-weight: 500;
  line-height: normal;
}

.relation-entry.has-previous-page > .relation-page-button {
  left: -4px;
}

.relation-entry.has-next-page > .relation-page-button {
  right: 0;
}

.relation-page-glyph {
  position: relative;
  display: inline-flex;
  width: 16px;
  height: 16px;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: var(--tw-color-page-glyph);
  color: var(--tw-color-page-glyph-text);
  transform: translateY(7.5px);
}

.relation-page-glyph svg {
  width: 16px;
  height: 16px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.3;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.relation-page-button:hover .relation-page-glyph {
  background: var(--tw-color-page-glyph-hover);
  color: var(--tw-color-accent-text);
}

.relation-entry.has-previous-page > .relation-page-button .relation-page-glyph {
  transform: translate(-1px, 7.5px);
}

.relation-entry.has-next-page > .relation-page-button .relation-page-glyph {
  transform: translate(-2px, 7.5px);
}

.relation-list.has-inline-pagination .relation-separator {
  margin-right: 8px;
  margin-left: 4px;
}

.relation-page-button:focus-visible {
  outline: none;
}

.relation-page-button:focus-visible .relation-page-glyph::after {
  position: absolute;
  inset: -4px;
  border: 2px solid var(--tw-color-accent-text);
  border-radius: 50%;
  content: '';
  pointer-events: none;
}

.dictionary-result.is-compact .relation-more {
  font-size: 10.5px;
}

.dictionary-result.is-compact .relation-list.has-inline-pagination {
  column-gap: 0;
  row-gap: 0;
}

.dictionary-result.is-compact .result-section.has-inline-pagination {
  padding-top: 2px;
}

.dictionary-result.is-compact .relation-page-glyph {
  transform: translateY(8.5px);
}

.dictionary-result.is-compact .relation-entry.has-previous-page > .relation-page-button .relation-page-glyph {
  transform: translate(-1px, 8.5px);
}

.dictionary-result.is-compact .relation-entry.has-next-page > .relation-page-button .relation-page-glyph {
  transform: translate(-2px, 8.5px);
}

.relation-link.is-static {
  color: var(--tw-color-text);
  cursor: default;
  font-weight: 400;
}

.relation-link.is-disabled {
  cursor: default;
}

.relation-link:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 2px;
  border-radius: 2px;
}

.relation-separator {
  margin-left: -4px;
  color: var(--tw-color-text-faint);
  font-size: 12px;
  line-height: 14px;
}

.result-no-senses,
.no-visible-groups,
.editorial-gap-note {
  margin: 0;
  color: var(--tw-color-text-muted);
  font-size: 13px;
  line-height: 20px;
}

.editorial-gap-note {
  margin-top: 8px;
  font-size: 12px;
}

.no-visible-groups {
  padding: 4px 0;
}

.dictionary-result.is-compact .result-header {
  min-height: 24.5px;
}

.dictionary-result.is-compact .result-header h2 {
  font-size: 17.5px;
  line-height: 24.5px;
}

.dictionary-result.is-compact .back-button {
  font-size: 12.25px;
  line-height: 15px;
}

.dictionary-result.is-compact .result-divider {
  margin: 7px 0;
}

.dictionary-result.is-compact .candidate-list {
  min-width: 175px;
  gap: 0.875px;
  margin: 7px 0;
  padding: 1.75px 8.75px 1.75px 7.875px;
  border-radius: 7px;
}

.dictionary-result.is-compact .candidate-option {
  min-height: 17.5px;
  gap: 4.375px;
  padding: 1.75px 0 1.75px 6.125px;
  font-size: 11.375px;
}

.dictionary-result.is-compact .candidate-indicator {
  flex-basis: 1.75px;
  width: 1.75px;
  height: 14px;
}

.dictionary-result.is-compact .result-section {
  gap: 2.625px;
}

.dictionary-result.is-compact .result-section + .result-section {
  margin-top: 7px;
}

.dictionary-result.is-compact .result-section h3 {
  font-size: 10.5px;
  line-height: 13px;
}

.dictionary-result.is-compact .definition-text,
.dictionary-result.is-compact .relation-link {
  font-size: 12.25px;
}

.dictionary-result.is-compact .editorial-gap-note {
  margin-top: 7px;
  font-size: 10.5px;
}

.dictionary-result.is-compact .definition-text {
  line-height: 19.25px;
}

.dictionary-result.is-compact .relation-list {
  column-gap: 7px;
  row-gap: 3.5px;
}

.dictionary-result.is-compact .relation-link {
  line-height: 15px;
}

.dictionary-result.is-compact .relation-separator {
  margin-left: -3.5px;
  font-size: 10.5px;
  line-height: 13px;
}

.dictionary-result.is-compact .definition-divider {
  margin-top: 4.375px;
}

.dictionary-result.is-compact .sense-block + .sense-block {
  margin-top: 10.5px;
  padding-top: 10.5px;
}
.dictionary-result.is-wide .result-header {
  min-height: 44px;
}

.dictionary-result.is-wide .result-header h2 {
  font-size: 32px;
  line-height: 44px;
}

.dictionary-result.is-wide .back-button {
  font-size: 16px;
  line-height: 24px;
}

.dictionary-result.is-wide .result-divider {
  margin: 16px 0;
}

.dictionary-result.is-wide .candidate-list {
  min-width: 280px;
  gap: 2px;
  margin: 16px 0;
  padding: 4px 14px 4px 12px;
}

.dictionary-result.is-wide .candidate-option {
  min-height: 28px;
  gap: 8px;
  padding: 2px 0 2px 8px;
  font-size: 16px;
}

.dictionary-result.is-wide .candidate-indicator {
  height: 20px;
}

.dictionary-result.is-wide .sense-block + .sense-block {
  margin-top: 24px;
  padding-top: 24px;
}

.dictionary-result.is-wide .sense-label {
  margin-bottom: 12px;
  font-size: 13px;
}

.dictionary-result.is-wide .result-section {
  gap: 8px;
}

.dictionary-result.is-wide .result-section + .result-section {
  margin-top: 24px;
}

.dictionary-result.is-wide .result-section h3 {
  font-size: 14px;
  line-height: 24px;
}

.dictionary-result.is-wide .definition-text {
  font-size: 16px;
  line-height: 26px;
}

.dictionary-result.is-wide .definition-divider {
  margin-top: 0;
}

.dictionary-result.is-wide .relation-list {
  column-gap: 8px;
  row-gap: 8px;
}

.dictionary-result.is-wide .relation-link {
  font-size: 16px;
  font-weight: 400;
  line-height: 24px;
}

.dictionary-result.is-wide .relation-list .relation-entry {
  display: inline-flex;
  align-items: baseline;
  white-space: nowrap;
}

.dictionary-result.is-wide .relation-separator {
  margin-left: 4px;
  font-size: 14px;
  line-height: 24px;
}

.dictionary-result.is-wide .relation-more {
  font-size: 14px;
  line-height: 20px;
}

.dictionary-result.is-wide .result-no-senses,
.dictionary-result.is-wide .no-visible-groups {
  font-size: 15px;
  line-height: 24px;
}

.dictionary-result.is-wide .editorial-gap-note {
  margin-top: 24px;
  font-size: 14px;
  line-height: 22px;
}

.section-header {
  display: flex;
  min-height: 24px;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.relation-pagination {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  gap: 4px;
  margin: -4px 0;
}

.relation-header-page-button {
  display: inline-flex;
  width: 32px;
  height: 32px;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--tw-color-accent-text);
  cursor: pointer;
}

.relation-header-page-button svg {
  width: 18px;
  height: 18px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.4;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.relation-header-page-button:hover:not(:disabled) {
  background: var(--tw-color-hover);
}

.relation-header-page-button:disabled {
  color: var(--tw-color-text-faint);
  cursor: default;
  opacity: 0.6;
}

.relation-header-page-button:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: -2px;
}

.relation-page-count {
  min-width: 26px;
  color: var(--tw-color-text-muted);
  font-size: 13px;
  line-height: 16px;
  text-align: center;
  white-space: nowrap;
}
</style>
