// The global pending-approvals badge: loaded on start, refreshed by approval events seen in the
// chat and by a slow poll (approvals can come from any session, and from MCP in M4).
import { defineStore } from "pinia";
import { computed, ref } from "vue";

import { listApprovals } from "../api/approvals";
import type { Approval } from "../api/types";

const POLL_MS = 30_000;

export const useApprovalsStore = defineStore("approvals", () => {
  const pending = ref<Approval[]>([]);
  const count = computed(() => pending.value.length);
  let timer: ReturnType<typeof setInterval> | null = null;

  async function refresh() {
    pending.value = await listApprovals({ status: "pending" }).catch(() => pending.value);
  }

  function start() {
    if (timer) return;
    refresh();
    timer = setInterval(refresh, POLL_MS);
  }

  function stop() {
    if (timer) clearInterval(timer);
    timer = null;
    pending.value = [];
  }

  return { pending, count, refresh, start, stop };
});
