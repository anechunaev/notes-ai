import { api } from "./http";
import type { Approval } from "./types";

export function listApprovals(filter: { status?: Approval["status"]; sessionId?: string } = {}) {
  const q = new URLSearchParams();
  if (filter.status) q.set("status", filter.status);
  if (filter.sessionId) q.set("session_id", filter.sessionId);
  return api<{ approvals: Approval[] }>(`/approvals?${q}`).then((r) => r.approvals);
}

export const decideApproval = (id: string, decision: "approve" | "reject", comment?: string) =>
  api<{ approval: Approval }>(`/approvals/${id}`, {
    method: "POST",
    body: { decision, comment: comment || null },
  }).then((r) => r.approval);
