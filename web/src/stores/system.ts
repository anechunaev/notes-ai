// Degraded dependencies (§4.1) for the banner: seeded from /api/health (`degraded`), then kept
// current by `system.degraded` events on the chat socket. A slow poll covers pages without one.
import { defineStore } from "pinia";
import { ref } from "vue";

import { fetchHealth, type DegradedDep } from "../api/health";

const POLL_MS = 60_000;

export const useSystemStore = defineStore("system", () => {
  const degraded = ref<Record<string, DegradedDep>>({});
  let timer: ReturnType<typeof setInterval> | null = null;

  async function refresh() {
    try {
      degraded.value = (await fetchHealth()).degraded ?? {};
    } catch {
      // /api/health unreachable: the chat view already shows "Reconnecting…"
    }
  }

  function apply(deps: Record<string, DegradedDep>) {
    degraded.value = deps ?? {};
  }

  function start() {
    if (timer) return;
    refresh();
    timer = setInterval(refresh, POLL_MS);
  }

  function stop() {
    if (timer) clearInterval(timer);
    timer = null;
    degraded.value = {};
  }

  return { degraded, refresh, apply, start, stop };
});
