import { api } from "./http";
import type { ApiClient, ClientInput } from "./types";

export const listClients = () => api<{ clients: ApiClient[] }>("/clients").then((r) => r.clients);

export const createClient = (body: ClientInput) =>
  api<{ client: ApiClient; token: string }>("/clients", { method: "POST", body });

export const updateClient = (id: string, body: Partial<ClientInput>) =>
  api<{ client: ApiClient }>(`/clients/${id}`, { method: "PATCH", body }).then((r) => r.client);

export const revokeClient = (id: string) =>
  api<{ client: ApiClient }>(`/clients/${id}`, { method: "DELETE" }).then((r) => r.client);
