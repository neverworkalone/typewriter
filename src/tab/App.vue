<script setup>
import { watchEffect } from 'vue';

import DictionaryPanel from '../components/DictionaryPanel.vue';
import { getBackgroundPreset } from '../ui/settings.js';
import { dictionaryAppProps, useDictionaryApp } from '../ui/use-dictionary-app.js';

const props = defineProps(dictionaryAppProps);
const {
  dictionaryPanel,
  panelListeners,
  panelProps,
  runtimeAttributes,
} = useDictionaryApp(props);

// The page behind the panel follows the saved background, including live settings changes.
watchEffect(() => {
  if (typeof document === 'undefined') return;
  document.documentElement.style.backgroundColor = getBackgroundPreset(
    panelProps.value.settings?.background,
  ).color;
});
</script>

<template>
  <main
    class="tab-app"
    data-product-surface="tab"
    v-bind="runtimeAttributes"
  >
    <span class="sr-only">말의 결을 찾는 사전</span>
    <DictionaryPanel
      ref="dictionaryPanel"
      v-bind="panelProps"
      wide
      autofocus
      v-on="panelListeners"
    />
  </main>
</template>
