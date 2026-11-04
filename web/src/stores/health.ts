import { defineStore } from "pinia";
import { ref } from "vue";

import { fetchHealth, type HealthReport } from "../api/health";

export const useHealthStore = defineStore("health", () => {
  const report = ref<HealthReport | null>(null);
  const error = ref<string | null>(null);
  const loading = ref(false);

  async function refresh() {
    loading.value = true;
    try {
      report.value = await fetchHealth();
      error.value = null;
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      loading.value = false;
    }
  }

  return { report, error, loading, refresh };
});
