<script setup lang="ts">
// Recent changes to the vault, newest first, each undoable once (§2.13 Activity).
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";

import { listChanges, undoChange } from "../api/changes";
import type { Change } from "../api/types";

const changes = ref<Change[]>([]);
const loading = ref(false);
const done = ref(false);
const error = ref<string | null>(null);
const working = ref<string | null>(null);

const LABELS: Record<Change["reason"], string> = {
  create: "Created",
  edit: "Edited",
  move: "Moved",
  delete: "Deleted",
  undo: "Undo",
};

async function load(more = false) {
  loading.value = true;
  error.value = null;
  try {
    const before = more ? changes.value[changes.value.length - 1]?.created_at : undefined;
    const page = await listChanges(before);
    changes.value = more ? [...changes.value, ...page] : page;
    done.value = page.length < 50;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

async function undo(c: Change) {
  working.value = c.change_id;
  error.value = null;
  try {
    await undoChange(c.change_id);
    await load();
  } catch (e) {
    error.value = `Couldn't undo ${c.path}: ${e instanceof Error ? e.message : String(e)}`;
  } finally {
    working.value = null;
  }
}

onMounted(() => load());
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <h1>Activity</h1>
      <button type="button" :disabled="loading" @click="load()">Refresh</button>
    </div>
    <p class="muted small">Every change to your notes. Undo restores the note as it was; it is refused if the note changed since.</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-if="!loading && !changes.length" class="muted">No changes yet.</p>
    <table v-if="changes.length" class="activity">
      <thead>
        <tr><th>When</th><th>Change</th><th>Note</th><th>By</th><th /></tr>
      </thead>
      <tbody>
        <tr v-for="c in changes" :key="c.change_id" :class="{ undone: c.undone_by }">
          <td class="small">{{ new Date(c.created_at).toLocaleString() }}</td>
          <td>{{ LABELS[c.reason] }}</td>
          <td class="mono">
            {{ c.path }}<template v-if="c.new_path"> → {{ c.new_path }}</template>
          </td>
          <td class="small muted">
            {{ c.client_name ?? "owner" }}
            <RouterLink v-if="c.session_id" :to="{ name: 'session', params: { id: c.session_id } }">chat</RouterLink>
          </td>
          <td>
            <span v-if="c.undone_by" class="small muted">undone</span>
            <button
              v-else-if="c.reason !== 'undo'"
              type="button"
              :disabled="working === c.change_id"
              @click="undo(c)"
            >Undo</button>
          </td>
        </tr>
      </tbody>
    </table>
    <button v-if="changes.length && !done" type="button" class="link" :disabled="loading" @click="load(true)">Load more</button>
  </section>
</template>
