<script setup>
defineProps({
  compact: {
    type: Boolean,
    default: false,
  },
  wide: {
    type: Boolean,
    default: false,
  },
  settingsHref: {
    type: String,
    default: 'options.html',
  },
  showTabLink: {
    type: Boolean,
    default: false,
  },
});

defineEmits(['open-settings', 'open-tab']);
</script>

<template>
  <div class="product-footer-wrap" :class="{ 'is-compact': compact, 'is-wide': wide }">
    <div class="footer-divider" aria-hidden="true"></div>
    <footer class="product-footer">
      <span>Typewriter</span>
      <a
        :href="settingsHref"
        data-settings-link
        @click.prevent="$emit('open-settings')"
      >설정</a>
      <a
        v-if="showTabLink"
        href="tab.html"
        target="_blank"
        data-tab-link
        @click.prevent="$emit('open-tab')"
      >크게 보기 ↗</a>
    </footer>
  </div>
</template>

<style scoped>
.product-footer-wrap {
  width: 100%;
  display: contents;
}

.footer-divider {
  width: 100%;
  height: 1px;
  background: var(--tw-color-footer-divider);
}

.product-footer {
  display: flex;
  width: 100%;
  height: 20px;
  padding-right: 12px;
  gap: 12px;
  align-items: center;
  justify-content: flex-end;
  overflow: hidden;
  color: var(--tw-color-text-muted);
  font-size: 12px;
  line-height: normal;
  white-space: nowrap;
}

.product-footer a {
  color: var(--tw-color-accent);
  font-weight: 700;
  text-decoration: none;
}

.product-footer a:focus-visible {
  outline: 2px solid var(--tw-color-accent-text);
  outline-offset: 2px;
  border-radius: 2px;
}

.product-footer-wrap.is-compact .product-footer {
  height: 17.5px;
  padding-right: 10.5px;
  gap: 10.5px;
  font-size: 10.5px;
}
.product-footer-wrap.is-wide {
  display: flex;
  flex-direction: column;
}

.product-footer-wrap.is-wide .product-footer {
  height: 40px;
  padding-right: 12px;
  font-size: 13px;
}

.product-footer-wrap.is-wide .product-footer a {
  color: var(--tw-color-link-strong, var(--tw-color-accent));
}
</style>
