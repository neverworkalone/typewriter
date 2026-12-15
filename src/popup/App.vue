<script setup>
import DictionaryPanel from '../components/DictionaryPanel.vue';
import { dictionaryAppProps, useDictionaryApp } from '../ui/use-dictionary-app.js';

const props = defineProps(dictionaryAppProps);
const {
  dictionaryPanel,
  panelListeners,
  panelProps,
  runtimeAttributes,
} = useDictionaryApp(props);
</script>

<template>
  <main
    class="popup-app"
    data-product-surface="popup"
    v-bind="runtimeAttributes"
  >
    <span class="sr-only">말의 결을 찾는 사전</span>
    <DictionaryPanel
      ref="dictionaryPanel"
      v-bind="panelProps"
      show-tab-link
      autofocus
      v-on="panelListeners"
    />
  </main>
</template>
