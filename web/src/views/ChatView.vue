<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

import type { Approval, Message } from "../api/types";
import ApprovalCard from "../components/ApprovalCard.vue";
import MessageItem from "../components/MessageItem.vue";
import NotePanel from "../components/NotePanel.vue";
import { useChatStore } from "../stores/chat";

const chat = useChatStore();
const route = useRoute();
const router = useRouter();
const draft = ref("");
const scroller = ref<HTMLElement | null>(null);

const STEP_LABELS: Record<string, string> = {
  route: "Thinking…",
  retrieve: "Searching your notes…",
  respond: "Writing…",
  cite_check: "Checking citations…",
  act: "Thinking…",
  tools: "Working on your notes…",
  approval: "Waiting for your approval…",
  interrupted: "Interrupted by a restart; resuming…",
  resolve: "Applying the change…",
  "tool:search_notes": "Searching your notes…",
  "tool:read_note": "Reading a note…",
  "tool:list_notes": "Listing notes…",
  "tool:create_note": "Creating a note…",
  "tool:edit_note": "Preparing an edit…",
  "tool:move_note": "Preparing a move…",
  "tool:delete_note": "Preparing a delete…",
  "tool:undo_change": "Preparing an undo…",
};

// Approval cards go right after the user message whose run requested them.
const approvalsByRun = computed(() => {
  const out = new Map<string, Approval[]>();
  for (const a of chat.approvals) out.set(a.run_id, [...(out.get(a.run_id) ?? []), a]);
  return out;
});
const orphanApprovals = computed(() => {
  const runs = new Set(chat.messages.filter((m) => m.role === "user" && m.run_id).map((m) => m.run_id));
  return chat.approvals.filter((a) => !runs.has(a.run_id));
});

const sessionId = computed(() => (typeof route.params.id === "string" ? route.params.id : null));

// The answer being streamed, shown as a provisional assistant message.
const streamingMessage = computed<Message | null>(() =>
  chat.streaming
    ? {
        id: chat.streaming.messageId,
        session_id: chat.currentId ?? "",
        role: "assistant",
        content: chat.streaming.text,
        citations: null,
        meta: {},
        status: "done",
        run_id: chat.streaming.runId,
        created_at: "",
      }
    : null,
);

onMounted(async () => {
  chat.start();
  await chat.refreshSessions().catch(() => undefined);
  if (sessionId.value) await chat.open(sessionId.value);
});
onUnmounted(() => chat.stop());

watch(sessionId, async (id) => {
  if (id && id !== chat.currentId) await chat.open(id);
  else if (!id && chat.currentId) chat.close();
});

// The open session was deleted (here or in another tab): leave its URL.
watch(
  () => chat.currentId,
  (id) => {
    if (!id && sessionId.value) router.push({ name: "chat" });
  },
);

const listed = computed(() => (chat.showArchived ? (chat.archived ?? []) : chat.sessions));

async function archive(id: string) {
  await chat.archive(id);
  if (id === chat.currentId && !chat.error) await router.push({ name: "chat" });
}

async function remove(id: string) {
  if (window.confirm("Delete this chat permanently? This cannot be undone.")) await chat.remove(id);
}

watch(
  () => [chat.messages.length, chat.streaming?.text.length],
  async () => {
    await nextTick();
    const el = scroller.value;
    if (el && el.scrollHeight - el.scrollTop - el.clientHeight < 160) el.scrollTop = el.scrollHeight;
  },
);

async function newChat() {
  const id = await chat.newSession();
  await router.push({ name: "session", params: { id } });
}

async function submit() {
  const text = draft.value.trim();
  if (!text) return;
  if (!chat.currentId) {
    const id = await chat.newSession();
    await router.push({ name: "session", params: { id } });
    await chat.open(id);
  }
  draft.value = "";
  await chat.send(text);
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    submit();
  }
}
</script>

<template>
  <div :class="['chat-layout', { 'with-panel': chat.openCitation }]">
    <nav class="sessions" aria-label="Sessions">
      <button type="button" class="primary new-chat" @click="newChat">New chat</button>
      <h2 v-if="chat.showArchived" class="small muted list-heading">Archived</h2>
      <p v-if="!listed.length" class="muted small">
        {{ chat.showArchived ? "Nothing archived." : "No conversations yet." }}
      </p>
      <ul>
        <li v-for="s in listed" :key="s.id" class="session-row">
          <RouterLink :to="{ name: 'session', params: { id: s.id } }" :class="{ active: s.id === chat.currentId }">
            <span v-if="s.active_run_id" class="live-dot" title="Running now" aria-label="running" />
            <span class="title">{{ s.title || "New chat" }}</span>
            <span v-if="s.origin_kind && s.origin_kind !== 'web'" class="origin">
              {{ s.kind === "tools" ? `${s.origin_kind} tools` : s.origin_kind }}
            </span>
          </RouterLink>
          <span class="row-actions">
            <template v-if="chat.showArchived">
              <button type="button" class="icon" title="Restore" aria-label="Restore chat" @click="chat.restore(s.id)">↩</button>
              <button type="button" class="icon danger" title="Delete permanently" aria-label="Delete chat permanently" @click="remove(s.id)">🗑</button>
            </template>
            <button v-else type="button" class="icon" title="Archive" aria-label="Archive chat" @click="archive(s.id)">🗄</button>
          </span>
        </li>
      </ul>
      <button type="button" class="link archive-toggle" @click="chat.toggleArchived()">
        {{ chat.showArchived ? "← Back to chats" : "Archived chats" }}
      </button>
    </nav>

    <section class="conversation">
      <div ref="scroller" class="messages" aria-live="polite">
        <div v-if="!chat.currentId" class="empty">
          <h1>Ask your notes</h1>
          <p class="muted">Answers cite the notes they come from. Click a citation to open the note at those lines.</p>
          <p class="muted">You can also ask to create, edit, move or delete notes. Edits, moves and deletes wait for your approval, and every change can be undone from Activity.</p>
        </div>
        <p v-else-if="chat.loading" class="muted">Loading…</p>
        <template v-for="m in chat.messages" :key="m.id">
          <MessageItem :message="m" :undone="chat.undone" @cite="chat.openCitation = $event" @undo="chat.undo" @rate="(r, c) => chat.rate(m.id, r, c)" />
          <template v-if="m.role === 'user' && m.run_id">
            <ApprovalCard
              v-for="a in approvalsByRun.get(m.run_id) ?? []"
              :key="a.id"
              :approval="a"
              :busy="chat.deciding === a.id"
              @decide="(d, c) => chat.decide(a, d, c)"
            />
          </template>
        </template>
        <ApprovalCard
          v-for="a in orphanApprovals"
          :key="a.id"
          :approval="a"
          :busy="chat.deciding === a.id"
          @decide="(d, c) => chat.decide(a, d, c)"
        />
        <MessageItem v-if="streamingMessage" :key="streamingMessage.id" :message="streamingMessage" :streaming-text="streamingMessage.content" />
        <p v-if="chat.activeRunId && chat.step && !chat.streaming?.text" class="muted small step">{{ STEP_LABELS[chat.step] ?? "Working…" }}</p>
      </div>

      <p v-if="chat.error" class="error banner" role="alert">{{ chat.error }}</p>
      <p v-if="!chat.connected" class="muted small banner">Reconnecting…</p>

      <form class="composer" @submit.prevent="submit">
        <textarea
          v-model="draft"
          rows="2"
          placeholder="Ask about your notes, or ask to change them…  (Enter to send, Shift+Enter for a new line)"
          aria-label="Message"
          maxlength="20000"
          @keydown="onKeydown"
        />
        <button v-if="chat.activeRunId" type="button" @click="chat.cancel()">Stop</button>
        <button type="submit" class="primary" :disabled="!draft.trim()">Send</button>
      </form>
    </section>

    <NotePanel v-if="chat.openCitation" :citation="chat.openCitation" @close="chat.openCitation = null" />
  </div>
</template>
