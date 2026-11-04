// Markdown rendering for answers and notes. Raw HTML is disabled: note content and model output
// are untrusted, so only markdown-it's own escaped output reaches v-html.
import MarkdownIt from "markdown-it";

import type { Citation } from "./api/types";

const FRONTMATTER = /^---\r?\n[\s\S]*?\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|$)/;

function create(): MarkdownIt {
  const md = new MarkdownIt({ html: false, linkify: true });
  md.renderer.rules.link_open = (tokens, idx, options, _env, self) => {
    tokens[idx].attrSet("target", "_blank");
    tokens[idx].attrSet("rel", "noopener noreferrer");
    return self.renderToken(tokens, idx, options);
  };
  // Block tokens carry their source lines (1-based, inclusive, in file coordinates) so the note
  // panel can highlight and scroll to a citation's line range.
  md.core.ruler.push("source_lines", (state) => {
    const offset = (state.env as { lineOffset?: number }).lineOffset ?? 0;
    for (const token of state.tokens) {
      if (token.map && token.nesting >= 0 && token.level === 0) {
        token.attrSet("data-ls", String(token.map[0] + offset + 1));
        token.attrSet("data-le", String(token.map[1] + offset));
      }
    }
  });
  return md;
}

const md = create();

/** An assistant answer: valid `[n]` markers become citation buttons (handled by delegation). */
export function renderAnswer(content: string, citations: Citation[]): string {
  const byN = new Map(citations.map((c) => [c.n, c]));
  // gpt-oss's native citation style; the server normalizes it too (agent/cite_check.py).
  const normalized = content.replace(/【\s*(\d{1,3})(?:\s*†[^】]*)?\s*】/g, "[$1]");
  return md.render(normalized).replace(/\[(\d{1,3})\]/g, (whole, n: string) => {
    const c = byN.get(Number(n));
    if (!c) return whole;
    const title = escapeAttr(`${c.path} · L${c.line_start}–${c.line_end}`);
    return `<button type="button" class="cite" data-n="${n}" title="${title}">${n}</button>`;
  });
}

/** A whole note. Frontmatter is shown separately; line numbers stay in file coordinates. */
export function renderNote(content: string): { html: string; frontmatter: string | null } {
  const m = FRONTMATTER.exec(content);
  const frontmatter = m ? m[0] : null;
  const body = m ? content.slice(m[0].length) : content;
  const lineOffset = frontmatter ? frontmatter.split("\n").length - (frontmatter.endsWith("\n") ? 1 : 0) : 0;
  return { html: md.render(body, { lineOffset }), frontmatter };
}

function escapeAttr(s: string): string {
  return s.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
}
