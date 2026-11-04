<script setup lang="ts">
import { computed, watch } from "vue";
import { RouterLink, RouterView, useRouter } from "vue-router";

import { setUnauthorizedHandler } from "./api/http";
import { useApprovalsStore } from "./stores/approvals";
import { useAuthStore } from "./stores/auth";
import { useSystemStore } from "./stores/system";

const auth = useAuthStore();
const approvals = useApprovalsStore();
const system = useSystemStore();
const router = useRouter();

watch(
  () => auth.authenticated,
  (yes) => {
    if (yes) {
      approvals.start();
      system.start();
    } else {
      approvals.stop();
      system.stop();
    }
  },
  { immediate: true },
);

// What each degraded dependency means for the user (§4.1 fallbacks).
const DEGRADED_TEXT: Record<string, string> = {
  rerank: "The reranker is unavailable: search results are in fusion order and may be less precise.",
  embed: "The embedding model is unavailable: search matches words only, and new edits are indexed later.",
  llm: "The language model is unreachable or slow: answers may fail or use the fallback model.",
  vault: "The notes folder is unavailable: changes to notes are disabled.",
};
const degradedLines = computed(() =>
  Object.entries(system.degraded).map(([dep, info]) => ({
    dep,
    text: DEGRADED_TEXT[dep] ?? `${dep} is degraded.`,
    title: `${info.detail} (since ${new Date(info.since).toLocaleString()}, seen by ${info.service})`,
  })),
);
// The badge opens the session of the oldest pending approval.
const firstPending = computed(() => approvals.pending[approvals.pending.length - 1] ?? null);

setUnauthorizedHandler(() => {
  auth.expire();
  router.push({ name: "login", query: { next: router.currentRoute.value.fullPath } });
});

async function logout() {
  await auth.logout().catch(() => auth.expire());
  await router.push({ name: "login" });
}
</script>

<template>
  <header class="topbar">
    <RouterLink to="/" class="brand">Notes AI</RouterLink>
    <nav v-if="auth.authenticated">
      <RouterLink to="/">Chat</RouterLink>
      <RouterLink to="/activity">Activity</RouterLink>
      <RouterLink to="/metrics">Metrics</RouterLink>
      <RouterLink to="/settings">Settings</RouterLink>
      <RouterLink to="/status">Status</RouterLink>
    </nav>
    <RouterLink
      v-if="auth.authenticated && firstPending"
      class="pending-badge"
      :to="{ name: 'session', params: { id: firstPending.session_id } }"
      :title="`${approvals.count} change(s) waiting for your approval`"
    >
      {{ approvals.count }} pending approval{{ approvals.count === 1 ? "" : "s" }}
    </RouterLink>
    <span class="spacer" />
    <button v-if="auth.authenticated" type="button" class="link" @click="logout">Sign out</button>
  </header>
  <div v-if="auth.authenticated && degradedLines.length" class="degraded-banner" role="status">
    <p v-for="line in degradedLines" :key="line.dep" :title="line.title">{{ line.text }}</p>
  </div>
  <main>
    <RouterView />
  </main>
</template>
