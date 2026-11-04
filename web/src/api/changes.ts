import { api } from "./http";
import type { Change, ChangeRef } from "./types";

export function listChanges(before?: string) {
  const q = new URLSearchParams({ limit: "50" });
  if (before) q.set("before", before);
  return api<{ changes: Change[] }>(`/changes?${q}`).then((r) => r.changes);
}

export const undoChange = (changeId: string) =>
  api<{ result: Record<string, unknown>; change: ChangeRef }>(`/changes/${changeId}/undo`, { method: "POST" });
