<script setup lang="ts">
import { computed, ref } from "vue";

import type { ChangeRef, Citation, Message, Rating } from "../api/types";
import { renderAnswer } from "../markdown";

const props = defineProps<{ message: Message; streamingText?: string; undone?: Set<string> }>();
const emit = defineEmits<{
  cite: [citation: Citation];
  undo: [changeId: string];
  rate: [rating: Rating, comment?: string];
}>();

// 👍/👎 (§3.2 user satisfaction). A 👎 opens an optional comment box.
const commenting = ref(false);
const comment = ref("");
const canRate = computed(
  () => props.streamingText === undefined && props.message.role === "assistant" && !!props.message.run_id,
);

function rate(rating: Rating) {
  emit("rate", rating);
  commenting.value = rating === "down";
}

function sendComment() {
  emit("rate", "down", comment.value.trim());
  commenting.value = false;
  comment.value = "";
}

const changes = computed(() => (props.message.meta?.changes as ChangeRef[] | undefined) ?? []);
const VERBS: Record<string, string> = {
  create_note: "Created",
  edit_note: "Edited",
  move_note: "Moved",
  delete_note: "Trashed",
  undo_change: "Undid change to",
};

const citations = computed(() => props.message.citations ?? []);
const html = computed(() => renderAnswer(props.streamingText ?? props.message.content, citations.value));

const FLAG_LABELS: Record<string, string> = {
  uncited: "No valid citations",
  citation_repaired: "Invalid citations removed",
};
const flags = computed(() =>
  Object.entries(FLAG_LABELS)
    .filter(([key]) => props.message.meta?.[key] === true)
    .map(([, label]) => label),
);
const degraded = computed(() => (props.message.meta?.degraded as string[] | undefined) ?? []);

function onClick(e: MouseEvent) {
  const button = (e.target as HTMLElement).closest<HTMLElement>("button.cite");
  if (!button) return;
  const c = citations.value.find((x) => x.n === Number(button.dataset.n));
  if (c) emit("cite", c);
}

function heading(c: Citation): string {
  return c.heading_path.length ? c.heading_path[c.heading_path.length - 1] : c.title;
}
</script>

<template>
  <article :class="['msg', message.role, message.status]">
    <div v-if="message.role === 'user'" class="bubble">{{ message.content }}</div>
    <template v-else>
      <!-- eslint-disable-next-line vue/no-v-html -- markdown-it with html:false escapes input -->
      <div class="answer md" @click="onClick" v-html="html" />
      <ul v-if="citations.length" class="sources" aria-label="Sources">
        <li v-for="c in citations" :key="c.n">
          <button type="button" class="source" :title="c.path" @click="emit('cite', c)">
            <span class="n">{{ c.n }}</span>
            <span class="where">{{ c.title }}<template v-if="heading(c) !== c.title"> › {{ heading(c) }}</template></span>
            <span class="lines">L{{ c.line_start }}–{{ c.line_end }}</span>
          </button>
        </li>
      </ul>
      <ul v-if="changes.length" class="changes" aria-label="Changes">
        <li v-for="c in changes" :key="c.change_id">
          <span>{{ VERBS[c.tool] ?? c.tool }}</span>
          <span class="mono">{{ c.path }}</span>
          <template v-if="c.new_path">→ <span class="mono">{{ c.new_path }}</span></template>
          <span v-if="undone?.has(c.change_id)" class="muted small">undone</span>
          <button v-else-if="c.tool !== 'undo_change'" type="button" class="link small" @click="emit('undo', c.change_id)">Undo</button>
        </li>
      </ul>
      <p v-if="flags.length || degraded.length" class="flags">
        <span v-for="f in flags" :key="f" class="flag">{{ f }}</span>
        <span v-if="degraded.length" class="flag">Degraded search: {{ degraded.join(", ") }}</span>
      </p>
      <div v-if="canRate" class="feedback">
        <button
          type="button"
          class="link small"
          :class="{ chosen: message.feedback === 'up' }"
          :aria-pressed="message.feedback === 'up'"
          title="Good answer"
          @click="rate('up')"
        >👍</button>
        <button
          type="button"
          class="link small"
          :class="{ chosen: message.feedback === 'down' }"
          :aria-pressed="message.feedback === 'down'"
          title="Bad answer"
          @click="rate('down')"
        >👎</button>
        <form v-if="commenting" class="feedback-comment" @submit.prevent="sendComment">
          <input v-model="comment" type="text" maxlength="2000" placeholder="What was wrong? (optional)" aria-label="Feedback comment" />
          <button type="submit" class="small">Send</button>
          <button type="button" class="link small" @click="commenting = false">Close</button>
        </form>
      </div>
    </template>
    <p v-if="message.status === 'queued'" class="muted small">Queued…</p>
  </article>
</template>
