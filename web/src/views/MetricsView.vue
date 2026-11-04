<script setup lang="ts">
// Online metrics (§3.2) from /metrics/summary: run and tool health, latency, usage, user
// satisfaction, a slice table (route, model, prompt version, tool), and the latest eval run.
import { computed, onMounted, ref, watch } from "vue";

import { getMetrics } from "../api/metrics";
import type { MetricsSlice, MetricsSummary } from "../api/types";

const days = ref(7);
const by = ref<MetricsSlice>("route");
const data = ref<MetricsSummary | null>(null);
const loading = ref(false);
const error = ref<string | null>(null);
const showTable = ref(false);

const SLICES: { value: MetricsSlice; label: string }[] = [
  { value: "route", label: "Route" },
  { value: "model", label: "Model" },
  { value: "prompt_version", label: "Prompt version" },
  { value: "tool", label: "Tool" },
];

async function load() {
  loading.value = true;
  error.value = null;
  try {
    data.value = await getMetrics(days.value, by.value);
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}
onMounted(load);
watch([days, by], load);

const pct = (v: number | null | undefined) => (v == null ? "—" : `${(v * 100).toFixed(v >= 0.995 || v === 0 ? 0 : 1)}%`);
const ms = (v: number | null | undefined) =>
  v == null ? "—" : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`;
const num = (v: number | null | undefined, digits = 0) => (v == null ? "—" : v.toLocaleString(undefined, { maximumFractionDigits: digits }));

const tiles = computed(() => {
  const d = data.value;
  if (!d) return [];
  return [
    { label: "Runs", value: num(d.runs.total), note: `${d.runs.by_status.failed ?? 0} failed` },
    { label: "Completion", value: pct(d.runs.completion_rate), note: "completed / ended" },
    { label: "Resolved", value: pct(d.runs.resolved_rate), note: "no reject, undo or 👎" },
    { label: "Tool success", value: pct(d.tools.success_rate), note: `${num(d.tools.calls)} calls` },
    { label: "TTFT p50 / p95", value: `${ms(d.latency_ms.ttft_p50)} / ${ms(d.latency_ms.ttft_p95)}`, note: "first token" },
    { label: "Run p95", value: ms(d.latency_ms.total_p95), note: `p50 ${ms(d.latency_ms.total_p50)}` },
    { label: "Approval rejects", value: pct(d.approvals.reject_rate), note: `${d.approvals.decided} decided, ${d.approvals.pending} pending` },
    { label: "Undo rate", value: pct(d.changes.undo_rate), note: `${d.changes.undone} of ${d.changes.applied} changes` },
    { label: "Citation repairs", value: pct(d.answers.citation_repair_rate), note: `${pct(d.answers.uncited_rate)} uncited` },
    { label: "Edit conflicts", value: pct(d.tools.conflict_rate), note: "of tool calls" },
    { label: "GPU time", value: `${num(d.usage.gpu_seconds, 1)} s`, note: `${num(d.usage.tokens_in + d.usage.tokens_out)} tokens` },
    { label: "Cost", value: `$${d.usage.cost_usd.toFixed(d.usage.cost_usd < 1 ? 4 : 2)}`, note: "from prices.yaml" },
  ];
});

// Weekly 👍/👎: grouped bars on one count axis.
const W = 560;
const H = 180;
const PAD = { top: 12, right: 8, bottom: 26, left: 32 };
const weeks = computed(() => data.value?.feedback.weekly ?? []);
const yMax = computed(() => {
  const m = Math.max(1, ...weeks.value.flatMap((w) => [w.up, w.down]));
  const step = m <= 5 ? 1 : Math.ceil(m / 4);
  return Math.ceil(m / step) * step;
});
const yTicks = computed(() => {
  const step = yMax.value <= 5 ? 1 : yMax.value / 4;
  return Array.from({ length: Math.round(yMax.value / step) + 1 }, (_, i) => i * step);
});
const band = computed(() => (W - PAD.left - PAD.right) / Math.max(1, weeks.value.length));
const barW = computed(() => Math.min(18, (band.value - 10) / 2));
const y = (v: number) => PAD.top + (H - PAD.top - PAD.bottom) * (1 - v / yMax.value);
const weekLabel = (iso: string) => new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });

// A bar path with 4px rounded top corners, anchored square to the baseline.
function bar(x: number, v: number): string {
  const base = y(0);
  const top = y(v);
  const h = base - top;
  if (h <= 0) return "";
  const r = Math.min(4, h, barW.value / 2);
  const w = barW.value;
  return `M${x},${base} V${top + r} Q${x},${top} ${x + r},${top} H${x + w - r} Q${x + w},${top} ${x + w},${top + r} V${base} Z`;
}

const hover = ref<{ i: number; x: number } | null>(null);

const evalRun = computed(() => data.value?.eval ?? null);
const sliceRows = computed(() => data.value?.slice.rows ?? []);
</script>

<template>
  <section class="panel metrics">
    <div class="panel-head">
      <h1>Metrics</h1>
      <div class="filters">
        <label>
          Window
          <select v-model.number="days">
            <option :value="1">24 hours</option>
            <option :value="7">7 days</option>
            <option :value="30">30 days</option>
            <option :value="90">90 days</option>
          </select>
        </label>
        <button type="button" :disabled="loading" @click="load">Refresh</button>
      </div>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-if="!data && !error" class="muted">Loading…</p>

    <template v-if="data">
      <ul class="tiles" aria-label="Summary">
        <li v-for="t in tiles" :key="t.label" class="tile">
          <span class="tile-label">{{ t.label }}</span>
          <span class="tile-value">{{ t.value }}</span>
          <span class="tile-note">{{ t.note }}</span>
        </li>
      </ul>

      <div class="chart-card viz-root">
        <div class="panel-head">
          <h2>Feedback per week</h2>
          <button type="button" class="link small" @click="showTable = !showTable">{{ showTable ? "Show chart" : "Show table" }}</button>
        </div>
        <p class="legend">
          <span><i class="swatch s1" />👍 helpful ({{ data.feedback.up }})</span>
          <span><i class="swatch s2" />👎 not helpful ({{ data.feedback.down }})</span>
        </p>
        <table v-if="showTable">
          <thead><tr><th>Week of</th><th>👍</th><th>👎</th></tr></thead>
          <tbody>
            <tr v-for="w in weeks" :key="w.week"><td>{{ weekLabel(w.week) }}</td><td class="mono">{{ w.up }}</td><td class="mono">{{ w.down }}</td></tr>
          </tbody>
        </table>
        <div v-else class="chart-scroll"><div class="chart-wrap" @mouseleave="hover = null">
          <svg :viewBox="`0 0 ${W} ${H}`" role="img" aria-label="Thumbs up and down per week, last 8 weeks">
            <g class="grid">
              <g v-for="t in yTicks" :key="t">
                <line :x1="PAD.left" :x2="W - PAD.right" :y1="y(t)" :y2="y(t)" />
                <text :x="PAD.left - 6" :y="y(t) + 4" text-anchor="end">{{ t }}</text>
              </g>
            </g>
            <g v-for="(w, i) in weeks" :key="w.week">
              <rect
                class="hit"
                :x="PAD.left + i * band"
                :y="PAD.top"
                :width="band"
                :height="H - PAD.top - PAD.bottom"
                @mouseenter="hover = { i, x: PAD.left + i * band + band / 2 }"
              />
              <path class="bar s1" :d="bar(PAD.left + i * band + band / 2 - barW - 1, w.up)" />
              <path class="bar s2" :d="bar(PAD.left + i * band + band / 2 + 1, w.down)" />
              <text class="axis" :x="PAD.left + i * band + band / 2" :y="H - 8" text-anchor="middle">{{ weekLabel(w.week) }}</text>
            </g>
            <line class="baseline" :x1="PAD.left" :x2="W - PAD.right" :y1="y(0)" :y2="y(0)" />
          </svg>
          <div
            v-if="hover && weeks[hover.i]"
            class="tooltip"
            :style="{ left: `${(hover.x / W) * 100}%` }"
            role="status"
          >
            <strong>Week of {{ weekLabel(weeks[hover.i].week) }}</strong>
            <span><i class="swatch s1" />👍 {{ weeks[hover.i].up }}</span>
            <span><i class="swatch s2" />👎 {{ weeks[hover.i].down }}</span>
          </div>
        </div></div>
      </div>

      <div class="panel-head">
        <h2>By {{ SLICES.find((s) => s.value === by)?.label.toLowerCase() }}</h2>
        <label class="filters">
          Slice
          <select v-model="by">
            <option v-for="s in SLICES" :key="s.value" :value="s.value">{{ s.label }}</option>
          </select>
        </label>
      </div>
      <div class="table-scroll">
        <table v-if="by === 'tool'">
          <thead><tr><th>Tool</th><th>Calls</th><th>Success</th><th>Conflicts</th><th>p95</th></tr></thead>
          <tbody>
            <tr v-for="r in sliceRows" :key="r.key">
              <td class="mono">{{ r.key }}</td><td class="mono">{{ r.calls }}</td><td class="mono">{{ pct(r.success_rate) }}</td>
              <td class="mono">{{ pct(r.conflict_rate) }}</td><td class="mono">{{ ms(r.latency_p95) }}</td>
            </tr>
          </tbody>
        </table>
        <table v-else>
          <thead><tr><th>{{ SLICES.find((s) => s.value === by)?.label }}</th><th>Runs</th><th>Completion</th><th>Resolved</th><th>Tool success</th><th>TTFT p95</th><th>Run p95</th><th>GPU s</th></tr></thead>
          <tbody>
            <tr v-for="r in sliceRows" :key="r.key">
              <td class="mono">{{ r.key }}</td><td class="mono">{{ r.runs }}</td><td class="mono">{{ pct(r.completion_rate) }}</td>
              <td class="mono">{{ pct(r.resolved_rate) }}</td><td class="mono">{{ pct(r.tool_success_rate) }}</td>
              <td class="mono">{{ ms(r.ttft_p95) }}</td><td class="mono">{{ ms(r.latency_p95) }}</td><td class="mono">{{ num(r.gpu_seconds, 1) }}</td>
            </tr>
          </tbody>
        </table>
        <p v-if="!sliceRows.length" class="muted small">No runs in this window.</p>
      </div>

      <h2>Latest eval run</h2>
      <p v-if="!evalRun" class="muted">No eval run yet. Run <span class="mono">make eval</span>.</p>
      <template v-else>
        <p>
          <span :class="['badge', evalRun.passed ? 'ok' : 'down']">{{ evalRun.passed ? "✓ passed" : "✗ failed" }}</span>
          <span class="muted eval-meta">
            {{ new Date(evalRun.started_at).toLocaleString() }} · {{ evalRun.git_sha ?? "no git sha" }} ·
            {{ evalRun.prompt_version }}<template v-if="evalRun.baseline"> · baseline</template>
          </span>
        </p>
        <div class="table-scroll">
          <table>
            <thead><tr><th>Metric</th><th>Value</th><th>Gate</th><th>Baseline</th><th>Result</th></tr></thead>
            <tbody>
              <tr v-for="g in evalRun.gates" :key="g.metric">
                <td class="mono">{{ g.metric }}</td>
                <td class="mono">{{ num(g.value, 3) }}</td>
                <td class="mono">{{ g.threshold == null ? "track" : num(g.threshold, 3) }}</td>
                <td class="mono">{{ num(g.baseline, 3) }}</td>
                <td>
                  <span v-if="!g.passed" class="badge down">✗ {{ g.reason }}</span>
                  <span v-else-if="g.warning" class="badge degraded">! {{ g.reason }}</span>
                  <span v-else class="badge ok">✓</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </template>
  </section>
</template>

<style scoped>
.filters { display: flex; align-items: center; gap: 0.5rem; font-size: 0.875rem; }
.tiles {
  list-style: none; padding: 0; margin: 1rem 0; display: grid; gap: 0.6rem;
  grid-template-columns: repeat(auto-fill, minmax(10.5rem, 1fr));
}
.tile { display: grid; gap: 0.15rem; padding: 0.7rem 0.8rem; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); }
.tile-label { font-size: 0.78rem; color: var(--muted); }
.tile-value { font-size: 1.35rem; font-weight: 600; font-variant-numeric: tabular-nums; }
.tile-note { font-size: 0.75rem; color: var(--muted); }
h2 { font-size: 1rem; margin: 1.25rem 0 0.25rem; }
.chart-card { border: 1px solid var(--border); border-radius: 10px; padding: 0.25rem 0.9rem 0.75rem; background: var(--surface); }
.chart-card h2 { margin-top: 0.6rem; }
.viz-root { --series-1: #2a78d6; --series-2: #eb6834; }
@media (prefers-color-scheme: dark) { .viz-root { --series-1: #3987e5; --series-2: #d95926; } }
.legend { display: flex; flex-wrap: wrap; gap: 1rem; margin: 0.25rem 0; font-size: 0.82rem; }
.swatch { display: inline-block; width: 0.7rem; height: 0.7rem; border-radius: 3px; margin-right: 0.35rem; vertical-align: -1px; }
.swatch.s1 { background: var(--series-1); }
.swatch.s2 { background: var(--series-2); }
.chart-scroll { overflow-x: auto; }
.chart-wrap { position: relative; min-width: 30rem; }
svg { width: 100%; height: auto; display: block; overflow: visible; }
.grid line { stroke: var(--border); stroke-width: 1; }
.grid text, .axis { fill: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }
.baseline { stroke: var(--muted); stroke-width: 1; }
.bar.s1 { fill: var(--series-1); }
.bar.s2 { fill: var(--series-2); }
.hit { fill: transparent; }
.hit:hover { fill: var(--accent-soft); opacity: 0.5; }
.tooltip {
  position: absolute; top: 0; transform: translateX(-50%); pointer-events: none;
  display: grid; gap: 0.1rem; padding: 0.4rem 0.6rem; font-size: 0.8rem; white-space: nowrap;
  background: var(--surface); border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 2px 8px rgb(0 0 0 / 0.12);
}
.table-scroll { overflow-x: auto; }
.eval-meta { margin-left: 0.5rem; }
</style>
