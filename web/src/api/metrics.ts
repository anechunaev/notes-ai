import { api } from "./http";
import type { MetricsSlice, MetricsSummary } from "./types";

export const getMetrics = (days: number, by: MetricsSlice) =>
  api<MetricsSummary>(`/metrics/summary?days=${days}&by=${by}`);
