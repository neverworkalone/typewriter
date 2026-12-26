import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue';

import { SearchSession } from '../domain/index.js';
import { DictionaryRuntime } from '../runtime/query-adapter.js';
import { createSettingsStore, DEFAULT_SETTINGS } from './settings.js';

export const TAB_PAGE = 'tab.html';

export const dictionaryAppProps = Object.freeze({
  runtime: {
    type: Object,
    default: null,
  },
  session: {
    type: Object,
    default: null,
  },
  settingsStore: {
    type: Object,
    default: null,
  },
  openOptionsPage: {
    type: Function,
    default: null,
  },
  openTabPage: {
    type: Function,
    default: null,
  },
});

// Search, history, relation-page and settings state shared by popup.html and tab.html (#13380).
// Each mounted surface owns its own SearchSession over the shared background dictionary runtime.
export function useDictionaryApp(props) {
  const ownsRuntime = !props.runtime && !props.session;
  const runtime = props.runtime || (props.session ? null : new DictionaryRuntime({ omitTargetGloss: true }));
  const session = props.session || new SearchSession({ runtime, resetHistoryOnSearch: true });
  const settingsStore = props.settingsStore || createSettingsStore();

  const query = ref('');
  const searchState = ref(session.state);
  const settings = ref({ ...DEFAULT_SETTINGS });
  const runtimeStatus = ref(null);
  const lastRecords = ref([]);
  const relationPages = ref({});
  const dictionaryPanel = ref(null);
  let unsubscribe = null;
  let unsubscribeSettings = null;

  const records = computed(() => (
    searchState.value.status === 'ready'
      ? searchState.value.results
      : searchState.value.status === 'loading'
        ? lastRecords.value
        : []
  ));
  const activeRelationPages = computed(() => (
    relationPages.value[searchState.value.historyId] || {}
  ));

  function applyState(nextState) {
    const previous = searchState.value;
    // Cancellation restores the same history ID. Back navigation skips loading altogether.
    if (
      previous.status === 'loading'
      && nextState.historyId !== previous.historyId
      && nextState.mode === 'exact'
      && (nextState.status === 'ready' || nextState.status === 'empty')
    ) {
      relationPages.value = {};
    }
    searchState.value = nextState;

    if (nextState.status === 'ready') {
      lastRecords.value = nextState.results;
    } else if (nextState.status === 'empty' || nextState.status === 'error') {
      lastRecords.value = [];
    }

    if (nextState.status === 'loading' && nextState.query !== null) {
      query.value = nextState.query;
    }
    if (nextState.status === 'ready') {
      query.value = nextState.query ?? nextState.results[0]?.lemma ?? query.value;
    }
  }

  async function loadSettings() {
    try {
      settings.value = await settingsStore.load();
    } catch {
      settings.value = { ...DEFAULT_SETTINGS };
    }
  }

  async function loadRuntimeStatus() {
    if (typeof runtime?.getRuntimeStatus !== 'function') return;

    try {
      runtimeStatus.value = await runtime.getRuntimeStatus();
    } catch {
      runtimeStatus.value = null;
    }
  }

  async function search(value = query.value) {
    const term = typeof value === 'string' ? value : '';
    if (!term.trim()) return;

    query.value = term;
    await session.searchExact(term);
    await nextTick();
    dictionaryPanel.value?.focusSearch?.();
  }

  function updateRelationPage({ key, page }) {
    const historyId = searchState.value.historyId || 'current';
    relationPages.value = {
      ...relationPages.value,
      [historyId]: {
        ...relationPages.value[historyId],
        [key]: page,
      },
    };
  }

  function clearSearch() {
    if (typeof session.cancelPending === 'function') {
      session.cancelPending();
    }
    query.value = '';
  }

  async function openRelation(relation) {
    await session.openRelationTarget(relation);
    await nextTick();
    dictionaryPanel.value?.focusSearch?.();
  }

  async function goBack() {
    session.back?.();
    await nextTick();
    dictionaryPanel.value?.focusSearch?.();
  }

  function selectCandidate(candidate) {
    if (candidate && typeof candidate === 'object') {
      session.selectCandidate?.(candidate.recordId, candidate.senseId);
      return;
    }

    session.selectCandidate?.(candidate);
  }

  async function retry() {
    if (searchState.value.error?.kind === 'load' && typeof runtime?.retry === 'function') {
      try {
        await runtime.retry();
      } catch {
        // SearchSession records the final load failure below.
      }
    }

    if (searchState.value.mode === 'relation-target' && searchState.value.targetRecordId) {
      await openRelation(searchState.value.targetRecordId);
      return;
    }

    await search(searchState.value.query || query.value);
  }

  function openOptions() {
    if (props.openOptionsPage) {
      props.openOptionsPage();
      return;
    }

    const extensionRuntime = globalThis.chrome?.runtime;
    if (typeof extensionRuntime?.openOptionsPage === 'function') {
      extensionRuntime.openOptionsPage();
      return;
    }

    if (typeof window !== 'undefined') {
      window.location.assign('options.html');
    }
  }

  // 크게 보기 ↗: always a new ordinary tab; chrome.tabs.create needs no `tabs` permission.
  function openTab() {
    if (props.openTabPage) {
      props.openTabPage();
      return;
    }

    const extension = globalThis.chrome;
    if (typeof extension?.tabs?.create === 'function' && typeof extension.runtime?.getURL === 'function') {
      extension.tabs.create({ url: extension.runtime.getURL(TAB_PAGE) });
      return;
    }

    if (typeof window !== 'undefined') {
      window.open(TAB_PAGE, '_blank', 'noopener');
    }
  }

  const panelProps = computed(() => ({
    query: query.value,
    records: records.value,
    status: searchState.value.status,
    error: searchState.value.error,
    emptyReason: searchState.value.emptyReason,
    mode: searchState.value.mode,
    canGoBack: searchState.value.canGoBack,
    selectedRecordId: searchState.value.selectedRecordId,
    selectedSenseId: searchState.value.selectedSenseId,
    relationPages: activeRelationPages.value,
    settings: settings.value,
  }));

  // Read-only runtime evidence exposed on each surface root for product verification.
  const runtimeAttributes = computed(() => ({
    'data-runtime-query-only': runtimeStatus.value?.query_only,
    'data-runtime-write-blocked': runtimeStatus.value?.write_blocked,
    'data-runtime-persisted-write-count': runtimeStatus.value?.persisted_write_count,
    'data-runtime-dictionary-version': runtimeStatus.value?.dictionary_version,
    'data-runtime-schema-version': runtimeStatus.value?.schema_version,
    'data-runtime-source-revision': runtimeStatus.value?.source_revision,
  }));

  const panelListeners = Object.freeze({
    'update:query': (value) => {
      query.value = value;
    },
    submit: search,
    clear: clearSearch,
    relation: openRelation,
    'relation-page': updateRelationPage,
    back: goBack,
    'select-candidate': selectCandidate,
    retry,
    'open-settings': openOptions,
    'open-tab': openTab,
  });

  onMounted(() => {
    unsubscribe = session.subscribe(applyState);
    unsubscribeSettings = settingsStore.subscribe?.((nextSettings) => {
      settings.value = nextSettings;
    }) || null;
    void loadSettings();
    void loadRuntimeStatus();
  });

  onBeforeUnmount(() => {
    unsubscribe?.();
    unsubscribeSettings?.();
    if (ownsRuntime) runtime?.close();
  });

  return {
    dictionaryPanel,
    panelListeners,
    panelProps,
    runtimeAttributes,
    searchState,
  };
}
