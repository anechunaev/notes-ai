import { defineStore } from "pinia";
import { ref } from "vue";

import * as authApi from "../api/auth";
import { setCsrfToken } from "../api/http";

export const useAuthStore = defineStore("auth", () => {
  const loaded = ref(false);
  const authenticated = ref(false);
  const setupRequired = ref(false);

  function apply(state: authApi.AuthState) {
    authenticated.value = state.authenticated;
    setupRequired.value = state.setup_required;
    setCsrfToken(state.csrf_token ?? null);
    loaded.value = true;
  }

  async function load() {
    apply(await authApi.fetchMe());
  }

  async function setup(password: string) {
    apply(await authApi.setupOwner(password));
  }

  async function login(password: string) {
    apply(await authApi.login(password));
  }

  async function logout() {
    apply(await authApi.logout());
  }

  function expire() {
    authenticated.value = false;
    setCsrfToken(null);
  }

  return { loaded, authenticated, setupRequired, load, setup, login, logout, expire };
});
