<script setup lang="ts">
import { onMounted, onUnmounted } from "vue";

import { useHealthStore } from "../stores/health";

const health = useHealthStore();
let timer: number | undefined;

onMounted(() => {
  health.refresh();
  timer = window.setInterval(health.refresh, 10_000);
});
onUnmounted(() => window.clearInterval(timer));

function summary(detail: Record<string, unknown>): string {
  return Object.entries(detail)
    .filter(([, v]) => v !== null && !(Array.isArray(v) && v.length === 0))
    .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(", ") : String(v)}`)
    .join(" · ");
}
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <h1>System status</h1>
      <button type="button" :disabled="health.loading" @click="health.refresh()">Refresh</button>
    </div>
    <p class="muted">Dependencies of the API, the index and the models.</p>

    <p v-if="health.error" class="error" role="alert">{{ health.error }}</p>

    <template v-if="health.report">
      <p>
        Overall:
        <span :class="['badge', health.report.status]">{{ health.report.status }}</span>
        <span class="muted"> checked {{ new Date(health.report.checked_at).toLocaleTimeString() }}</span>
      </p>
      <table>
        <thead>
          <tr><th>Dependency</th><th>Status</th><th>Latency</th><th>Details</th></tr>
        </thead>
        <tbody>
          <tr v-for="(check, name) in health.report.checks" :key="name">
            <td class="mono">{{ name }}</td>
            <td><span :class="['badge', check.status]">{{ check.status }}</span></td>
            <td class="mono">{{ check.latency_ms }} ms</td>
            <td>
              <span v-if="check.error" class="error">{{ check.error }}</span>
              <span class="muted">{{ summary(check.detail) }}</span>
            </td>
          </tr>
        </tbody>
      </table>
    </template>
    <p v-else-if="!health.error" class="muted">Loading…</p>
  </section>
</template>
