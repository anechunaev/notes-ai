// Chat state: the session list, the open session's messages, and the live run (streaming text,
// current step). Persisted events come from the WebSocket; REST is used for loading and sending.
import { defineStore } from "pinia";
import { computed, ref } from "vue";

import { decideApproval, listApprovals } from "../api/approvals";
import { undoChange } from "../api/changes";
import { sendFeedback } from "../api/feedback";
import * as sessionsApi from "../api/sessions";
import type { Approval, Citation, Message, Rating, Session, SessionEvent } from "../api/types";
import { SessionSocket } from "../ws/client";
import { useApprovalsStore } from "./approvals";
import { useSystemStore } from "./system";

export interface Streaming {
  runId: string;
  messageId: string;
  text: string;
}

export const useChatStore = defineStore("chat", () => {
  const sessions = ref<Session[]>([]);
  const archived = ref<Session[] | null>(null); // loaded the first time the archive is shown
  const showArchived = ref(false);
  const currentId = ref<string | null>(null);
  const messages = ref<Message[]>([]);
  const streaming = ref<Streaming | null>(null);
  const activeRunId = ref<string | null>(null);
  const step = ref<string | null>(null);
  const connected = ref(false);
  const error = ref<string | null>(null);
  const openCitation = ref<Citation | null>(null);
  const loading = ref(false);
  const approvals = ref<Approval[]>([]); // the open session's, newest last
  const deciding = ref<string | null>(null);
  const undone = ref(new Set<string>()); // change ids undone from this tab

  const current = computed(() => sessions.value.find((s) => s.id === currentId.value) ?? null);
  const busy = computed(() => activeRunId.value !== null || messages.value.some((m) => m.status === "queued"));

  let socket: SessionSocket | null = null;

  function start() {
    if (socket) return;
    socket = new SessionSocket();
    socket.onStatus = (c) => {
      connected.value = c;
      if (c) useSystemStore().refresh(); // missed `system.degraded` events while away
    };
    socket.on(handle);
    socket.watch();
    socket.connect();
  }

  function stop() {
    socket?.close();
    socket = null;
  }

  async function refreshSessions() {
    sessions.value = await sessionsApi.listSessions();
  }

  async function refreshArchived() {
    archived.value = await sessionsApi.listSessions("archived");
  }

  async function toggleArchived() {
    showArchived.value = !showArchived.value;
    if (showArchived.value && archived.value === null) await guard(refreshArchived);
  }

  /** Forget the open session (it was archived away from view or deleted). */
  function close() {
    if (currentId.value) socket?.unsubscribe(currentId.value);
    currentId.value = null;
    messages.value = [];
    streaming.value = null;
    activeRunId.value = null;
    step.value = null;
    openCitation.value = null;
    approvals.value = [];
  }

  async function archive(id: string) {
    await guard(async () => upsertSession(await sessionsApi.archiveSession(id)));
  }

  async function restore(id: string) {
    await guard(async () => upsertSession(await sessionsApi.restoreSession(id)));
  }

  async function remove(id: string) {
    await guard(async () => {
      await sessionsApi.deleteSession(id);
      forget(id);
    });
  }

  function forget(id: string) {
    sessions.value = sessions.value.filter((s) => s.id !== id);
    if (archived.value) archived.value = archived.value.filter((s) => s.id !== id);
    if (currentId.value === id) close();
  }

  async function guard(fn: () => Promise<void>) {
    error.value = null;
    try {
      await fn();
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
    }
  }

  async function open(id: string) {
    if (currentId.value && currentId.value !== id) socket?.unsubscribe(currentId.value);
    currentId.value = id;
    messages.value = [];
    streaming.value = null;
    activeRunId.value = null;
    step.value = null;
    openCitation.value = null;
    approvals.value = [];
    error.value = null;
    loading.value = true;
    try {
      // Snapshot the event id first: anything after it is replayed, and duplicates are dropped.
      const session = await sessionsApi.getSession(id);
      const [loaded, sessionApprovals] = await Promise.all([
        sessionsApi.listMessages(id),
        listApprovals({ sessionId: id }),
      ]);
      if (currentId.value !== id) return;
      messages.value = loaded;
      approvals.value = sessionApprovals.reverse();
      activeRunId.value = session.active_run_id ?? null;
      socket?.subscribe(id, session.last_event_id ?? 0);
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      loading.value = false;
    }
  }

  async function newSession(): Promise<string> {
    const session = await sessionsApi.createSession();
    sessions.value = [session, ...sessions.value.filter((s) => s.id !== session.id)];
    return session.id;
  }

  async function send(text: string) {
    if (!currentId.value) return;
    error.value = null;
    try {
      const { message } = await sessionsApi.sendMessage(currentId.value, text);
      upsert(message);
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
    }
  }

  async function cancel() {
    if (activeRunId.value) await sessionsApi.cancelRun(activeRunId.value).catch(() => undefined);
  }

  async function decide(approval: Approval, decision: "approve" | "reject", comment = "") {
    deciding.value = approval.id;
    await guard(async () => upsertApproval(await decideApproval(approval.id, decision, comment)));
    deciding.value = null;
    useApprovalsStore().refresh();
  }

  async function undo(changeId: string) {
    await guard(async () => {
      await undoChange(changeId);
      undone.value = new Set([...undone.value, changeId]);
    });
  }

  async function rate(messageId: string, rating: Rating, comment?: string) {
    await guard(async () => {
      await sendFeedback(messageId, rating, comment);
      setFeedback(messageId, rating);
    });
  }

  function setFeedback(messageId: string, rating: Rating) {
    const m = messages.value.find((x) => x.id === messageId);
    if (m) m.feedback = rating;
  }

  function upsertApproval(approval: Approval) {
    if (approval.session_id !== currentId.value) return;
    const i = approvals.value.findIndex((a) => a.id === approval.id);
    if (i >= 0) approvals.value[i] = approval;
    else approvals.value.push(approval);
  }

  function upsert(message: Message) {
    const i = messages.value.findIndex((m) => m.id === message.id);
    if (i >= 0) messages.value[i] = message;
    else messages.value.push(message);
  }

  // Keep each session in the list matching its status (the archive list only once it's loaded).
  function upsertSession(session: Session) {
    const [into, from] =
      session.status === "archived" ? [archived.value, sessions.value] : [sessions.value, archived.value];
    const old = from?.findIndex((s) => s.id === session.id) ?? -1;
    const prev = old >= 0 ? from!.splice(old, 1)[0] : undefined;
    if (!into) return;
    const i = into.findIndex((s) => s.id === session.id);
    if (i >= 0) into[i] = { ...into[i], ...session };
    else into.unshift({ ...prev, ...session });
  }

  function handle(event: SessionEvent) {
    const p = event.payload ?? {};
    if (event.type === "system.degraded") {
      useSystemStore().apply(p.deps);
      return;
    }
    if (event.type === "error") {
      error.value = p.message ?? "error";
      return;
    }
    if (event.type === "watching" || (event.type === "bus.resync" && !event.session_id)) {
      // (Re)joined the feed: it has no replay, so reload what it keeps fresh.
      refreshSessions().catch(() => undefined);
      useApprovalsStore().refresh();
      return;
    }
    if (event.session_id !== currentId.value) {
      handleFeed(event);
      return;
    }
    switch (event.type) {
      case "subscribed":
        if (p.partial) streaming.value = { runId: p.partial.run_id, messageId: p.partial.message_id, text: p.partial.text };
        break;
      case "session.created":
      case "session.updated":
        upsertSession(p.session);
        break;
      case "session.deleted":
        forget(event.session_id);
        break;
      case "message.created":
        upsert(p.message);
        break;
      case "run.started": {
        activeRunId.value = p.run_id;
        step.value = "route";
        const m = messages.value.find((x) => x.id === p.message_id);
        if (m) m.status = "done";
        break;
      }
      case "run.step":
        step.value = p.node;
        break;
      case "tool.started":
        step.value = `tool:${p.tool}`;
        break;
      case "run.waiting":
        step.value = "approval";
        break;
      case "run.interrupted":
        // The server restarted mid-run; the next process resumes it from its checkpoint.
        streaming.value = null;
        step.value = "interrupted";
        break;
      case "approval.requested":
      case "approval.resolved":
        upsertApproval(p.approval);
        useApprovalsStore().refresh();
        break;
      case "message.delta":
        if (messages.value.some((m) => m.id === p.message_id)) break; // late delta: already completed
        if (!streaming.value || streaming.value.messageId !== p.message_id) {
          streaming.value = { runId: p.run_id, messageId: p.message_id, text: "" };
        }
        streaming.value.text += p.delta;
        break;
      case "message.reset":
        if (streaming.value) streaming.value.text = "";
        break;
      case "message.feedback":
        setFeedback(p.message_id, p.rating);
        break;
      case "message.completed":
        upsert(p.message);
        if (streaming.value?.messageId === p.message.id) streaming.value = null;
        break;
      case "run.completed":
      case "run.failed":
      case "run.cancelled":
        if (activeRunId.value === p.run_id) activeRunId.value = null;
        streaming.value = null;
        step.value = null;
        refreshSessions().catch(() => undefined); // the first message titles the session
        break;
    }
  }

  /** Feed events of sessions other than the open one (e.g. an MCP `ask_notes` session). */
  function handleFeed(event: SessionEvent) {
    const p = event.payload ?? {};
    const s = sessions.value.find((x) => x.id === event.session_id);
    switch (event.type) {
      case "session.created":
      case "session.updated":
        upsertSession(p.session);
        break;
      case "approval.requested":
      case "approval.resolved":
        useApprovalsStore().refresh();
        break;
      case "run.started":
        if (s) s.active_run_id = p.run_id;
        break;
      case "run.waiting":
        if (s) s.active_run_id = p.run_id;
        break;
      case "run.completed":
      case "run.failed":
      case "run.cancelled":
        if (s) s.active_run_id = null;
        refreshSessions().catch(() => undefined); // its first message may have titled it
        break;
    }
  }

  return {
    sessions, archived, showArchived, currentId, current, messages, streaming, activeRunId, step,
    connected, error, openCitation, loading, busy, approvals, deciding, undone,
    start, stop, refreshSessions, refreshArchived, toggleArchived, open, close, newSession, send,
    cancel, archive, restore, remove, decide, undo, rate,
  };
});
