export type CheckStatus = "ok" | "degraded" | "down";

export interface CheckResult {
  status: CheckStatus;
  detail: Record<string, unknown>;
  error: string | null;
  latency_ms: number;
}

/** A dependency that live calls found failing (obs/degraded.py), shown as a banner. */
export interface DegradedDep {
  detail: string;
  since: string;
  service: string;
}

export interface HealthReport {
  status: CheckStatus;
  checked_at: string;
  checks: Record<string, CheckResult>;
  degraded?: Record<string, DegradedDep>;
}

export async function fetchHealth(): Promise<HealthReport> {
  const res = await fetch("/api/health", { headers: { Accept: "application/json" } });
  // 503 still carries a report (db down); anything else without JSON is a proxy/API failure.
  if (!res.ok && res.status !== 503) throw new Error(`GET /api/health: HTTP ${res.status}`);
  return (await res.json()) as HealthReport;
}
