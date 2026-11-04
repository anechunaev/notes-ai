<script setup lang="ts">
// An approval request inline in the chat. Everything shown comes from the server's preview (the
// real diff, path and content), not from the model's description of the change.
import { computed, ref } from "vue";

import type { Approval } from "../api/types";
import DiffView from "./DiffView.vue";

const props = defineProps<{ approval: Approval; busy?: boolean }>();
const emit = defineEmits<{ decide: [decision: "approve" | "reject", comment: string] }>();

const comment = ref("");
const p = computed(() => props.approval.preview);
const pending = computed(() => props.approval.status === "pending");

const TITLES: Record<string, string> = {
  create_note: "Create note",
  edit_note: "Edit note",
  move_note: "Move note",
  delete_note: "Delete note",
  undo_change: "Undo a change",
};
const STATUS: Record<string, string> = {
  approved: "Approved",
  rejected: "Rejected",
  expired: "Expired",
  stale: "Stale: the note changed, nothing was applied",
};
const title = computed(() => TITLES[props.approval.tool] ?? props.approval.tool);
const expires = computed(() => new Date(props.approval.expires_at).toLocaleString());
</script>

<template>
  <section :class="['approval', approval.status, approval.tool]" :aria-label="title">
    <header>
      <strong>{{ title }}</strong>
      <span class="mono path">{{ p.path }}</span>
      <template v-if="p.new_path"><span aria-hidden="true">→</span><span class="mono path">{{ p.new_path }}</span></template>
      <span v-if="!pending" :class="['state', approval.status]">{{ STATUS[approval.status] ?? approval.status }}</span>
    </header>

    <p v-if="approval.tool === 'delete_note'" class="small warn">
      The note moves to the trash ({{ p.lines }} lines). You can restore it from Activity.
    </p>
    <p v-if="p.diff" class="small muted">+{{ p.added }} −{{ p.removed }} lines</p>
    <DiffView v-if="p.diff" :diff="p.diff" />
    <pre v-else-if="p.content !== undefined" class="content mono">{{ p.content }}<template v-if="p.truncated">
…</template></pre>
    <div v-if="p.backlinks?.length" class="small">
      <p class="muted">These notes link to it and won't be updated:</p>
      <ul class="mono">
        <li v-for="b in p.backlinks" :key="b">{{ b }}</li>
      </ul>
    </div>

    <form v-if="pending" class="decide" @submit.prevent="emit('decide', 'approve', comment)">
      <input v-model="comment" class="small" maxlength="2000" placeholder="Comment for the assistant (optional)" aria-label="Comment" />
      <button type="button" :disabled="busy" @click="emit('decide', 'reject', comment)">Reject</button>
      <button type="submit" class="primary" :disabled="busy">Approve</button>
    </form>
    <p v-if="pending" class="small muted">Expires {{ expires }}</p>
    <p v-else-if="approval.comment" class="small muted">“{{ approval.comment }}”</p>
  </section>
</template>
