<script setup lang="ts">
import { nextTick, ref, watch } from "vue";

import { getNote } from "../api/sessions";
import type { Citation, Note } from "../api/types";
import { renderNote } from "../markdown";

const props = defineProps<{ citation: Citation }>();
const emit = defineEmits<{ close: [] }>();

const note = ref<Note | null>(null);
const html = ref("");
const frontmatter = ref<string | null>(null);
const error = ref<string | null>(null);
const changed = ref(false);
const body = ref<HTMLElement | null>(null);

async function load() {
  error.value = null;
  try {
    const path = props.citation.path;
    const loaded = await getNote(path);
    if (props.citation.path !== path) return;
    note.value = loaded;
    const rendered = renderNote(loaded.content);
    html.value = rendered.html;
    frontmatter.value = rendered.frontmatter;
    await nextTick();
    highlight();
  } catch (e) {
    note.value = null;
    error.value = e instanceof Error ? e.message : String(e);
  }
}

function highlight() {
  const root = body.value;
  if (!root) return;
  const { line_start, line_end } = props.citation;
  let first: HTMLElement | null = null;
  let any = false;
  for (const el of root.querySelectorAll<HTMLElement>("[data-ls]")) {
    const ls = Number(el.dataset.ls);
    const le = Number(el.dataset.le);
    const hit = ls <= line_end && le >= line_start;
    el.classList.toggle("cited", hit);
    if (hit) {
      any = true;
      first ??= el;
    }
  }
  // The note was edited since the answer: its lines may no longer match the citation.
  changed.value = !any;
  first?.scrollIntoView({ block: "center", behavior: "smooth" });
}

watch(() => props.citation, load, { immediate: true });
</script>

<template>
  <aside class="note-panel" aria-label="Cited note">
    <header>
      <div>
        <h2>{{ note?.title ?? citation.title }}</h2>
        <p class="muted small mono">{{ citation.path }} · L{{ citation.line_start }}–{{ citation.line_end }}</p>
      </div>
      <button type="button" aria-label="Close note" @click="emit('close')">✕</button>
    </header>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-else-if="changed && note" class="flag">The cited lines aren't in the note any more: it may have changed.</p>
    <pre v-if="frontmatter" class="frontmatter mono">{{ frontmatter.trim() }}</pre>
    <!-- eslint-disable-next-line vue/no-v-html -- markdown-it with html:false escapes input -->
    <div ref="body" class="md note-body" v-html="html" />
  </aside>
</template>
