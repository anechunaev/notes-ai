<script setup lang="ts">
// Clients and tokens (§2.10, §2.13 Settings): the web UI client and one client per MCP token,
// each with scopes, folder globs and an approval policy. A token is shown once, on create.
import { computed, onMounted, reactive, ref } from "vue";

import { createClient, listClients, revokeClient, updateClient } from "../api/clients";
import { SCOPES, type ApiClient, type ClientInput, type ScopeName } from "../api/types";

const SCOPE_HELP: Record<ScopeName, string> = {
  read: "search and read notes",
  create: "create notes",
  modify: "edit and move notes",
  delete: "delete notes (always approved)",
  approve: "approve changes (also via elicitation)",
  sessions: "see sessions and use ask_notes",
  admin: "manage clients",
};
const MCP_URL = "http://127.0.0.1:8765/mcp";

const clients = ref<ApiClient[]>([]);
const error = ref<string | null>(null);
const working = ref(false);
const showRevoked = ref(false);
const editing = ref<string | null>(null); // client id, or "new"
const newToken = ref<{ name: string; token: string } | null>(null);
const copied = ref(false);

interface Form {
  name: string;
  scopes: ScopeName[];
  allow: string;
  deny: string;
  create: "" | "auto" | "approve";
  modify: "" | "auto" | "approve";
}
const form = reactive<Form>(blank());

function blank(): Form {
  return { name: "", scopes: ["read", "create", "sessions"], allow: "**", deny: "", create: "", modify: "" };
}

const listed = computed(() => clients.value.filter((c) => showRevoked.value || !c.revoked_at));
const snippet = computed(() =>
  newToken.value
    ? `claude mcp add --transport http notes-ai ${MCP_URL} --header "Authorization: Bearer ${newToken.value.token}"`
    : "",
);

function lines(text: string): string[] {
  return text.split("\n").map((l) => l.trim()).filter(Boolean);
}

function toInput(): ClientInput {
  const overrides: ClientInput["policy_overrides"] = {};
  if (form.create) overrides.create = form.create;
  if (form.modify) overrides.modify = form.modify;
  return {
    name: form.name.trim(),
    scopes: [...form.scopes],
    path_allow: lines(form.allow).length ? lines(form.allow) : ["**"],
    path_deny: lines(form.deny),
    policy_overrides: overrides,
  };
}

async function guard(fn: () => Promise<void>) {
  working.value = true;
  error.value = null;
  try {
    await fn();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    working.value = false;
  }
}

const load = () => guard(async () => void (clients.value = await listClients()));

function startNew() {
  Object.assign(form, blank());
  newToken.value = null;
  editing.value = "new";
}

function startEdit(c: ApiClient) {
  Object.assign(form, {
    name: c.name,
    scopes: [...c.scopes],
    allow: c.path_allow.join("\n"),
    deny: c.path_deny.join("\n"),
    create: c.policy_overrides.create ?? "",
    modify: c.policy_overrides.modify ?? "",
  });
  newToken.value = null;
  editing.value = c.id;
}

function save() {
  return guard(async () => {
    if (editing.value === "new") {
      const { client, token } = await createClient(toInput());
      newToken.value = { name: client.name, token };
      copied.value = false;
    } else if (editing.value) {
      await updateClient(editing.value, toInput());
    }
    editing.value = null;
    clients.value = await listClients();
  });
}

function revoke(c: ApiClient) {
  if (!confirm(`Revoke "${c.name}"? Its token stops working immediately.`)) return;
  return guard(async () => {
    await revokeClient(c.id);
    clients.value = await listClients();
  });
}

async function copy() {
  await navigator.clipboard.writeText(snippet.value).catch(() => undefined);
  copied.value = true;
}

onMounted(load);
</script>

<template>
  <section class="panel settings">
    <div class="panel-head">
      <h1>Clients and tokens</h1>
      <button type="button" class="primary" :disabled="editing === 'new'" @click="startNew">New MCP token</button>
    </div>
    <p class="muted small">
      Each MCP token is a client with its own scopes and folders. Search results and every tool call are limited to them.
      Deleting notes always needs your approval, whatever the policy says.
    </p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>

    <div v-if="newToken" class="token-box" role="status">
      <p><strong>Token for “{{ newToken.name }}”.</strong> Copy it now; it won't be shown again.</p>
      <pre class="mono">{{ snippet }}</pre>
      <button type="button" @click="copy">{{ copied ? "Copied" : "Copy command" }}</button>
      <button type="button" class="link" @click="newToken = null">Done</button>
    </div>

    <form v-if="editing" class="client-form" @submit.prevent="save">
      <h2>{{ editing === "new" ? "New MCP token" : `Edit ${form.name}` }}</h2>
      <label>Name <input v-model="form.name" required maxlength="100" placeholder="claude-code" /></label>
      <fieldset>
        <legend>Scopes</legend>
        <label v-for="s in SCOPES" :key="s" class="check">
          <input v-model="form.scopes" type="checkbox" :value="s" />
          <span class="mono">{{ s }}</span> <span class="muted small">{{ SCOPE_HELP[s] }}</span>
        </label>
      </fieldset>
      <div class="globs">
        <label>Allowed paths <span class="muted small">(globs, one per line)</span>
          <textarea v-model="form.allow" rows="3" class="mono" />
        </label>
        <label>Denied paths
          <textarea v-model="form.deny" rows="3" class="mono" placeholder="Private/**" />
        </label>
      </div>
      <div class="globs">
        <label>New notes
          <select v-model="form.create">
            <option value="">default</option>
            <option value="auto">create without asking</option>
            <option value="approve">ask for approval</option>
          </select>
        </label>
        <label>Edits and moves
          <select v-model="form.modify">
            <option value="">default (ask for approval)</option>
            <option value="approve">ask for approval</option>
            <option value="auto">apply without asking</option>
          </select>
        </label>
      </div>
      <div class="actions">
        <button type="submit" class="primary" :disabled="working || !form.name.trim()">
          {{ editing === "new" ? "Create token" : "Save" }}
        </button>
        <button type="button" @click="editing = null">Cancel</button>
      </div>
    </form>

    <table v-if="listed.length">
      <thead>
        <tr><th>Name</th><th>Scopes</th><th>Paths</th><th>Policy</th><th>Created</th><th /></tr>
      </thead>
      <tbody>
        <tr v-for="c in listed" :key="c.id" :class="{ revoked: c.revoked_at }">
          <td>{{ c.name }} <span class="tag">{{ c.kind }}</span></td>
          <td class="small mono">{{ c.scopes.join(", ") }}</td>
          <td class="small mono">
            {{ c.path_allow.join(", ") }}<template v-if="c.path_deny.length"><br />not {{ c.path_deny.join(", ") }}</template>
          </td>
          <td class="small">
            <template v-for="(v, k) in c.policy_overrides" :key="k">{{ k }}: {{ v }}<br /></template>
            <span v-if="!Object.keys(c.policy_overrides).length" class="muted">default</span>
          </td>
          <td class="small">{{ new Date(c.created_at).toLocaleDateString() }}</td>
          <td class="row-buttons">
            <span v-if="c.revoked_at" class="small muted">revoked</span>
            <template v-else-if="c.kind !== 'web'">
              <button type="button" @click="startEdit(c)">Edit</button>
              <button type="button" class="danger" @click="revoke(c)">Revoke</button>
            </template>
          </td>
        </tr>
      </tbody>
    </table>
    <button type="button" class="link" @click="showRevoked = !showRevoked">
      {{ showRevoked ? "Hide revoked" : "Show revoked" }}
    </button>
  </section>
</template>
