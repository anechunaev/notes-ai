import { api } from "./http";

export interface AuthState {
  authenticated: boolean;
  setup_required: boolean;
  csrf_token?: string;
}

export const fetchMe = () => api<AuthState>("/auth/me");
export const setupOwner = (password: string) =>
  api<AuthState>("/auth/setup", { method: "POST", body: { password } });
export const login = (password: string) =>
  api<AuthState>("/auth/login", { method: "POST", body: { password } });
export const logout = () => api<AuthState>("/auth/logout", { method: "POST" });
