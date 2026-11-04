import { createRouter, createWebHistory } from "vue-router";

import { useAuthStore } from "./stores/auth";
import ActivityView from "./views/ActivityView.vue";
import ChatView from "./views/ChatView.vue";
import LoginView from "./views/LoginView.vue";
import MetricsView from "./views/MetricsView.vue";
import SettingsView from "./views/SettingsView.vue";
import StatusView from "./views/StatusView.vue";

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: "/", name: "chat", component: ChatView },
    { path: "/s/:id", name: "session", component: ChatView },
    { path: "/activity", name: "activity", component: ActivityView },
    { path: "/metrics", name: "metrics", component: MetricsView },
    { path: "/settings", name: "settings", component: SettingsView },
    { path: "/status", name: "status", component: StatusView, meta: { public: true } },
    { path: "/login", name: "login", component: LoginView, meta: { public: true } },
  ],
});

router.beforeEach(async (to) => {
  const auth = useAuthStore();
  if (!auth.loaded) await auth.load().catch(() => undefined);
  if (!to.meta.public && !auth.authenticated) return { name: "login", query: { next: to.fullPath } };
  if (to.name === "login" && auth.authenticated) return { name: "chat" };
  return true;
});
