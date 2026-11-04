// WebSocket client with auto-reconnect. Subscriptions are remembered with the last event id
// seen per session, so a reconnect replays exactly the missed persisted events (§2.9). `watch`
// adds the feed: session-list events of every session (new MCP sessions, approvals, run status).
import type { SessionEvent } from "../api/types";

type Listener = (event: SessionEvent) => void;

const MAX_BACKOFF_MS = 10_000;

export class SessionSocket {
  private ws: WebSocket | null = null;
  private backoff = 500;
  private closed = false;
  private lastIds = new Map<string, number>();
  private listeners = new Set<Listener>();
  private outbox: string[] = [];
  private watching = false;
  connected = false;
  onStatus: ((connected: boolean) => void) | null = null;

  connect() {
    this.closed = false;
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/ws`);
    this.ws = ws;
    ws.onopen = () => {
      this.backoff = 500;
      this.setConnected(true);
      if (this.watching) this.rawSend({ type: "watch" });
      for (const [sessionId, last] of this.lastIds) this.rawSend({ type: "subscribe", session_id: sessionId, last_event_id: last });
      for (const msg of this.outbox.splice(0)) ws.send(msg);
    };
    ws.onmessage = (e) => {
      const event = JSON.parse(e.data) as SessionEvent;
      if (event.id != null && event.session_id) {
        const last = this.lastIds.get(event.session_id);
        if (last !== undefined && event.id <= last) return; // duplicate after a replay
        if (last !== undefined) this.lastIds.set(event.session_id, event.id);
      }
      for (const l of this.listeners) l(event);
    };
    ws.onclose = () => {
      this.setConnected(false);
      this.ws = null;
      if (this.closed) return;
      setTimeout(() => this.connect(), this.backoff);
      this.backoff = Math.min(this.backoff * 2, MAX_BACKOFF_MS);
    };
  }

  close() {
    this.closed = true;
    this.ws?.close();
  }

  on(listener: Listener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  subscribe(sessionId: string, lastEventId: number) {
    this.lastIds.set(sessionId, lastEventId);
    this.send({ type: "subscribe", session_id: sessionId, last_event_id: lastEventId });
  }

  /** Receive the feed; it is live only, so the listener reloads its lists on `watching`. */
  watch() {
    this.watching = true;
    if (this.ws && this.ws.readyState === WebSocket.OPEN) this.rawSend({ type: "watch" });
  }

  unsubscribe(sessionId: string) {
    if (!this.lastIds.delete(sessionId)) return;
    this.send({ type: "unsubscribe", session_id: sessionId });
  }

  send(message: Record<string, unknown>) {
    const raw = JSON.stringify(message);
    if (this.ws && this.ws.readyState === WebSocket.OPEN) this.ws.send(raw);
    else if (message.type !== "subscribe") this.outbox.push(raw); // subscriptions are replayed on open
  }

  private rawSend(message: Record<string, unknown>) {
    this.ws?.send(JSON.stringify(message));
  }

  private setConnected(value: boolean) {
    this.connected = value;
    this.onStatus?.(value);
  }
}
