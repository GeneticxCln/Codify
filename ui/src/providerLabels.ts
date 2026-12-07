import type { ProviderProtocol } from "./types.ts";

/**
 * How a provider and a protocol are named on screen. Display only.
 *
 * A provider's *slug* (`openai`, `nvidia`, a custom `my-gateway`) is an identifier: it is what the
 * engine stores, what a role's `provider` field holds and what every request carries, and none of
 * that changes here. What this module owns is the words a person reads. The row used to print the
 * slug through CSS `capitalize`, which made `openai` read "Openai" and `nvidia` "Nvidia", and printed
 * the protocol as the raw tag `openai_compat`; the provider select printed every slug in capitals.
 *
 * **This is not a catalogue.** The brand spellings below are a table of how twelve names are written,
 * so that a provider is called what it calls itself. It never decides what a provider is, whether it
 * exists, or what it serves: the providers in Settings, and every model, still come from the engine
 * and from live discovery (`docs/06`), and a slug this table has never heard of is shown as written,
 * title-cased. A provider missing here is shown correctly enough; a provider listed here that the
 * engine does not have is simply never drawn.
 */
const BRANDS: Readonly<Record<string, string>> = {
  openai: "OpenAI",
  openrouter: "OpenRouter",
  deepseek: "DeepSeek",
  nvidia: "NVIDIA",
  opencode: "OpenCode",
  kilo: "Kilo Gateway",
  axforge: "AxForge",
  runcrate: "Runcrate",
  groq: "Groq",
  google: "Google",
  anthropic: "Anthropic",
  ollama: "Ollama",
  antigravity: "Antigravity",
  opencode_cli: "OpenCode CLI",
  claude_cli: "Claude Code CLI",
  qwen: "Qwen",
  kimi: "Kimi",
  zai: "Z.AI",
  minimax: "MiniMax",
  tencent: "Tencent Hunyuan",
  chatgpt_web: "ChatGPT Web",
  claude_web: "Claude Web",
  deepseek_web: "DeepSeek Web",
  qwen_web: "Qwen Web",
  kimi_web: "Kimi Web",
  zai_web: "Z.AI Web",
  minimax_web: "MiniMax Web",
  tencent_web: "Tencent AI Studio",
  freebuff_web: "Freebuff",
  google_ai_web: "Google AI Mode",
  arena_web: "Arena.ai",
};

/** `my-gateway` → "My Gateway": a slug nobody told this module about, made readable and no more. */
function titleCase(slug: string): string {
  return slug
    .split(/[-_\s]+/)
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

/** The name a person reads for a provider slug. Empty in, empty out: an unset field is not a name. */
export function providerLabel(slug: string): string {
  const key = slug.trim().toLowerCase();
  if (!key) return "";
  return BRANDS[key] ?? titleCase(slug.trim());
}

/** A protocol's two spellings: a word for a row, and the word plus its endpoint for the choice list. */
export const PROTOCOL_LABELS: Readonly<Record<ProviderProtocol, { short: string; long: string }>> = {
  openai_compat: { short: "OpenAI-compatible", long: "OpenAI Compatible (chat/completions)" },
  anthropic: { short: "Anthropic", long: "Anthropic (v1/messages)" },
  ollama: { short: "Ollama", long: "Ollama (api/generate)" },
  google: { short: "Google Gemini", long: "Google Gemini (v1beta)" },
  antigravity: { short: "Antigravity CLI", long: "Antigravity CLI (local agy login)" },
  opencode_cli: { short: "OpenCode CLI", long: "OpenCode CLI (local opencode runtime)" },
  claude_cli: { short: "Claude Code CLI", long: "Claude Code CLI (local claude login)" },
  web_session: { short: "Web session", long: "Web session (signed-in desktop window)" },
};

/** Whether a wire protocol authenticates locally without a Codify API key. */
export function isKeylessProtocol(protocol: string | null | undefined): boolean {
  return (
    protocol === "ollama" ||
    protocol === "antigravity" ||
    protocol === "opencode_cli" ||
    protocol === "claude_cli" ||
    protocol === "web_session"
  );
}

/**
 * The four source categories every model or provider belongs to.
 *
 * Displayed as compact pills in model/provider pickers and searchable by tag
 * (`local`, `cli`, `web`, `api`).
 */
export type ModelSourceTag = "local" | "cli" | "web" | "api";

export interface ModelSourceMeta {
  id: ModelSourceTag;
  label: string;
  title: string;
  tone: "success" | "info" | "warning" | "neutral";
}

export const MODEL_SOURCE_TAGS: readonly ModelSourceMeta[] = [
  { id: "local", label: "Local", title: "Local model running on this machine", tone: "success" },
  { id: "cli", label: "CLI", title: "Local signed-in CLI provider", tone: "info" },
  { id: "web", label: "Web", title: "Signed-in desktop WebView provider", tone: "warning" },
  { id: "api", label: "API", title: "Hosted API provider", tone: "neutral" },
];

const SOURCE_META_BY_ID: Readonly<Record<ModelSourceTag, ModelSourceMeta>> = {
  local: MODEL_SOURCE_TAGS[0],
  cli: MODEL_SOURCE_TAGS[1],
  web: MODEL_SOURCE_TAGS[2],
  api: MODEL_SOURCE_TAGS[3],
};

/** Classify a model or provider into its source tag (`local`, `cli`, `web`, or `api`). */
export function modelSourceTag(input: {
  provider?: string | null;
  protocol?: string | null;
}): ModelSourceTag {
  const protocol = (input.protocol ?? "").trim().toLowerCase();
  const provider = (input.provider ?? "").trim().toLowerCase();

  if (
    protocol === "ollama" ||
    provider === "ollama" ||
    provider === "local" ||
    provider === "lmstudio"
  ) {
    return "local";
  }
  if (
    protocol === "antigravity" ||
    protocol === "opencode_cli" ||
    protocol === "claude_cli" ||
    provider === "antigravity" ||
    provider === "opencode_cli" ||
    provider === "claude_cli"
  ) {
    return "cli";
  }
  if (protocol === "web_session" || provider.endsWith("_web")) {
    return "web";
  }
  return "api";
}

/** Display metadata (label, tooltip, badge tone) for a model or provider's source tag. */
export function modelSourceMeta(
  input: ModelSourceTag | { provider?: string | null; protocol?: string | null },
): ModelSourceMeta {
  const tag = typeof input === "string" ? input : modelSourceTag(input);
  return SOURCE_META_BY_ID[tag];
}

/** The words for a protocol tag. A tag this module does not know is shown as the engine sent it. */
export function protocolLabel(protocol: string, form: "short" | "long" = "short"): string {
  const known = (PROTOCOL_LABELS as Readonly<Record<string, { short: string; long: string }>>)[protocol];
  return known ? known[form] : protocol;
}
