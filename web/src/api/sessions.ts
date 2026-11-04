import { api } from "./http";
import type { Message, Note, Session } from "./types";

export const listSessions = (status: Session["status"] = "active") =>
  api<{ sessions: Session[] }>(`/sessions?status=${status}`).then((r) => r.sessions);
export const createSession = () => api<Session>("/sessions", { method: "POST", body: {} });
export const getSession = (id: string) => api<Session>(`/sessions/${id}`);
export const renameSession = (id: string, title: string) =>
  api<Session>(`/sessions/${id}`, { method: "PATCH", body: { title } });
export const archiveSession = (id: string) =>
  api<Session>(`/sessions/${id}`, { method: "PATCH", body: { status: "archived" } });
export const restoreSession = (id: string) =>
  api<Session>(`/sessions/${id}`, { method: "PATCH", body: { status: "active" } });
export const deleteSession = (id: string) => api<null>(`/sessions/${id}`, { method: "DELETE" });
export const listMessages = (id: string) =>
  api<{ messages: Message[] }>(`/sessions/${id}/messages`).then((r) => r.messages);
export const sendMessage = (id: string, text: string) =>
  api<{ message: Message }>(`/sessions/${id}/messages`, { method: "POST", body: { text } });
export const cancelRun = (runId: string) => api(`/runs/${runId}/cancel`, { method: "POST" });

export const getNote = (path: string) =>
  api<Note>(`/notes/${path.split("/").map(encodeURIComponent).join("/")}`);
