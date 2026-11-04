<script setup lang="ts">
// A unified diff (as computed by the server with difflib), one line per row, colored by kind.
import { computed } from "vue";

const props = defineProps<{ diff: string }>();

const lines = computed(() =>
  props.diff
    .replace(/\n$/, "")
    .split("\n")
    .filter((l) => !l.startsWith("--- ") && !l.startsWith("+++ "))
    .map((text) => ({
      text,
      kind: text.startsWith("@@") ? "hunk" : text.startsWith("+") ? "add" : text.startsWith("-") ? "del" : "ctx",
    })),
);
</script>

<template>
  <pre class="diff mono" aria-label="Changes"><code><span
    v-for="(l, i) in lines"
    :key="i"
    :class="['line', l.kind]"
  >{{ l.text || " " }}
</span></code></pre>
</template>
