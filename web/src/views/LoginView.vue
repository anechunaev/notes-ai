<script setup lang="ts">
import { computed, ref } from "vue";
import { useRoute, useRouter } from "vue-router";

import { useAuthStore } from "../stores/auth";

const auth = useAuthStore();
const router = useRouter();
const route = useRoute();
const password = ref("");
const confirm = ref("");
const error = ref<string | null>(null);
const pending = ref(false);

const setup = computed(() => auth.setupRequired);

async function submit() {
  error.value = null;
  if (setup.value && password.value !== confirm.value) {
    error.value = "The passwords don't match.";
    return;
  }
  pending.value = true;
  try {
    if (setup.value) await auth.setup(password.value);
    else await auth.login(password.value);
    const next = typeof route.query.next === "string" && route.query.next.startsWith("/") ? route.query.next : "/";
    await router.replace(next);
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    pending.value = false;
  }
}
</script>

<template>
  <section class="panel login">
    <h1>{{ setup ? "Set your password" : "Sign in" }}</h1>
    <p class="muted">
      {{ setup ? "First run: choose the owner password for this Notes AI instance." : "Notes AI is single-user. Enter the owner password." }}
    </p>
    <form @submit.prevent="submit">
      <label>
        Password
        <input v-model="password" type="password" :autocomplete="setup ? 'new-password' : 'current-password'" required :minlength="setup ? 8 : 1" autofocus />
      </label>
      <label v-if="setup">
        Confirm password
        <input v-model="confirm" type="password" autocomplete="new-password" required minlength="8" />
      </label>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <button type="submit" class="primary" :disabled="pending">{{ setup ? "Create owner" : "Sign in" }}</button>
    </form>
  </section>
</template>
