"""Signed-in web-chat provider adapter definitions for `protocol: "web_session"`.

Adapts the 11 web-chat provider tracks from Arena-Desktop cleanly to Codify's
Tauri WebKitGTK bridge (`src-tauri/src/provider_webview.rs` + `engine/web_session.py`).

Security & policy invariants:
- 100% manual sign-in and manual human verification: adapters detect login or
  verification pages and return `needs_sign_in: true` rather than attempting to
  bypass challenges or scrape external browser cookies.
- No hardcoded model lists: models are discovered live from each signed-in page's
  same-origin API or active DOM selector.
- Zero filesystem or shell access: every script runs inside a zero-capability
  `provider-*` Tauri webview (`src-tauri/capabilities/provider.json`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass


@dataclass(frozen=True)
class WebSiteAdapter:
    """Declarative specification for one signed-in web-chat provider."""

    slug: str
    name: str
    origin: str
    model_endpoints: tuple[str, ...] = ()
    composer_selectors: tuple[str, ...] = (
        'textarea[placeholder]',
        'textarea',
        '[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
    )
    send_selectors: tuple[str, ...] = (
        'button[data-testid="send-button"]',
        'button[aria-label*="Send" i]',
        'button[type="submit"]',
    )
    reply_selectors: tuple[str, ...] = (
        '[data-message-author-role="assistant"]',
        'article',
        '.markdown',
        '.prose',
    )
    stop_selectors: tuple[str, ...] = (
        'button[data-testid="stop-button"]',
        'button[aria-label*="Stop" i]',
    )
    model_button_selectors: tuple[str, ...] = (
        'button[data-testid*="model" i]',
        'button[aria-label*="model" i]',
    )
    signed_out_url_hints: tuple[str, ...] = (
        "/login",
        "/signin",
        "/sign-in",
        "/auth",
        "accounts.google.",
        "auth.openai.com",
    )


WEB_ADAPTERS: dict[str, WebSiteAdapter] = {
    "chatgpt_web": WebSiteAdapter(
        slug="chatgpt_web",
        name="ChatGPT Web",
        origin="https://chatgpt.com/",
        model_endpoints=("/backend-api/models",),
        composer_selectors=(
            "#prompt-textarea",
            'div[contenteditable="true"][id="prompt-textarea"]',
            'textarea[name="prompt-textarea"]',
            'div[contenteditable="true"]',
        ),
        send_selectors=(
            "button#composer-submit-button",
            'button[data-testid="send-button"]',
            'button[aria-label*="Send" i]',
            'button[type="submit"]',
        ),
        reply_selectors=(
            '[data-message-author-role="assistant"] .markdown',
            '[data-message-author-role="assistant"]',
            "article .markdown",
        ),
        stop_selectors=('button[data-testid="stop-button"]', 'button[aria-label*="Stop" i]'),
        model_button_selectors=('button[data-testid="model-switcher-dropdown-button"]',),
    ),
    "claude_web": WebSiteAdapter(
        slug="claude_web",
        name="Claude Web",
        origin="https://claude.ai/new",
        model_endpoints=("/api/organizations",),
        composer_selectors=('div.ProseMirror[contenteditable="true"]', 'div[contenteditable="true"]'),
        send_selectors=('button[aria-label*="Send" i]', 'button[type="submit"]'),
        reply_selectors=('[data-is-streaming] .font-claude-response', '.font-claude-message', '.prose'),
        stop_selectors=('button[aria-label*="Stop" i]', '[data-is-streaming="true"]'),
        model_button_selectors=('button[data-testid="model-selector-dropdown"]',),
    ),
    "deepseek_web": WebSiteAdapter(
        slug="deepseek_web",
        name="DeepSeek Web",
        origin="https://chat.deepseek.com/",
        model_endpoints=("/api/v0/models",),
        composer_selectors=("textarea#chat-input", "textarea"),
        send_selectors=('div[role="button"][aria-disabled="false"]', 'button[type="submit"]'),
        reply_selectors=(".ds-markdown", ".markdown-body", ".prose"),
        stop_selectors=('button[aria-label*="Stop" i]',),
    ),
    "qwen_web": WebSiteAdapter(
        slug="qwen_web",
        name="Qwen Web",
        origin="https://chat.qwen.ai/",
        model_endpoints=("/api/models", "/api/v2/models"),
        composer_selectors=("textarea#chat-input", "textarea", 'div[contenteditable="true"]'),
        send_selectors=('button[type="submit"]', 'button[aria-label*="Send" i]'),
        reply_selectors=(".response-message-content", ".markdown-body", ".prose"),
        stop_selectors=('button[aria-label*="Stop" i]',),
    ),
    "kimi_web": WebSiteAdapter(
        slug="kimi_web",
        name="Kimi Web",
        origin="https://www.kimi.ai/en",
        model_endpoints=("/api/models",),
        composer_selectors=(
            'div.chat-input-editor[contenteditable="true"]',
            '[contenteditable="true"][data-lexical-editor="true"]',
            '[contenteditable="true"][role="textbox"]',
            'div[contenteditable="true"]',
            "textarea",
        ),
        send_selectors=(
            ".send-button-container:not(.disabled)",
            'button[aria-label*="Send" i]',
            "div.send-button",
            'button[type="submit"]',
        ),
        reply_selectors=(
            '[class*="segment-assistant"] [class*="markdown"]',
            '[class*="chat-content-item-assistant"] [class*="markdown"]',
            '[class*="segment-assistant"] .segment-content-box',
            ".markdown-container",
            ".markdown",
            ".prose",
        ),
        stop_selectors=('button[aria-label*="Stop" i]', '[class*="stop-button"]', '[class*="stop-btn"]'),
        model_button_selectors=(".current-model", ".chat-editor-action .kimi-menu-trigger-wrapper"),
    ),
    "zai_web": WebSiteAdapter(
        slug="zai_web",
        name="Z.AI Web",
        origin="https://chat.z.ai/",
        model_endpoints=("/api/models", "/api/v1/models"),
        composer_selectors=("textarea#chat-input", "textarea", 'div[contenteditable="true"]'),
        send_selectors=('button#send-message-button', 'button[type="submit"]', 'button[aria-label*="Send" i]'),
        reply_selectors=(".markdown-prose", ".markdown", ".prose"),
        stop_selectors=('button[aria-label*="Stop" i]',),
    ),
    "minimax_web": WebSiteAdapter(
        slug="minimax_web",
        name="MiniMax Web",
        origin="https://agent.minimax.io/",
        model_endpoints=("/api/models",),
        composer_selectors=("textarea", 'div[contenteditable="true"]'),
        send_selectors=('button[type="submit"]', 'button[aria-label*="Send" i]'),
        reply_selectors=(".markdown-body", ".markdown", ".prose"),
        stop_selectors=('button[aria-label*="Stop" i]',),
    ),
    "tencent_web": WebSiteAdapter(
        slug="tencent_web",
        name="Tencent AI Studio",
        origin="https://aistudio.tencent.ai/",
        model_endpoints=(
            "https://api.hy.tencent.ai/api/vision_platform/public/auditOpenAPI/model/list",
        ),
        composer_selectors=("textarea", 'div[contenteditable="true"]'),
        send_selectors=('button[type="submit"]', 'button[aria-label*="Send" i]'),
        reply_selectors=(".markdown-body", ".markdown", ".prose"),
        stop_selectors=('button[aria-label*="Stop" i]',),
    ),
    "freebuff_web": WebSiteAdapter(
        slug="freebuff_web",
        name="Freebuff",
        origin="https://freebuff.com/chat",
        model_endpoints=("/api/models",),
        composer_selectors=("textarea", 'div[contenteditable="true"]'),
        send_selectors=('button[type="submit"]', 'button[aria-label*="Send" i]'),
        reply_selectors=('[data-role="assistant"]', ".prose", ".markdown"),
        stop_selectors=('button[aria-label*="Stop" i]',),
        model_button_selectors=('button[aria-haspopup="listbox"]', 'button[aria-haspopup="menu"]'),
    ),
    "google_ai_web": WebSiteAdapter(
        slug="google_ai_web",
        name="Google AI Mode",
        origin="https://www.google.com/search?udm=50",
        model_endpoints=(),
        composer_selectors=('textarea[aria-label]', "textarea", 'div[contenteditable="true"]'),
        send_selectors=('button[aria-label*="Send" i]', 'button[aria-label*="Submit" i]', 'button[type="submit"]'),
        reply_selectors=('[data-subtree="aimc"]', '[role="article"]', ".markdown"),
        stop_selectors=('button[aria-label*="Stop" i]',),
    ),
    "arena_web": WebSiteAdapter(
        slug="arena_web",
        name="Arena.ai",
        origin="https://arena.ai/?mode=direct",
        model_endpoints=("/nextjs-api/model-catalog", "/api/v1/model-catalog"),
        composer_selectors=(
            'textarea[name="message"]',
            'textarea[placeholder]',
            "textarea",
            '[contenteditable="true"][role="textbox"]',
        ),
        send_selectors=(
            'button[type="submit"]',
            'button[aria-label*="Send" i]',
            'button[data-testid*="send" i]',
        ),
        reply_selectors=(
            '[data-testid="assistant-message"]',
            '[data-message-author-role="assistant"]',
            ".prose",
            'div[class*="prose"]',
            ".markdown",
        ),
        stop_selectors=('button[aria-label*="Stop" i]', 'button[data-testid*="stop" i]'),
    ),
}


def get_web_adapter(slug: str) -> WebSiteAdapter | None:
    return WEB_ADAPTERS.get((slug or "").strip().lower())


_CHALLENGE_DETECTOR_JS = """
function hasVisibleComposer() {
  for (const sel of (cfg.composers || [])) {
    const el = document.querySelector(sel);
    if (el && el.offsetParent !== null) return true;
  }
  return false;
}
function hasBlockingChallenge() {
  const t = String(document.title || "").toLowerCase();
  if (t.includes("just a moment") || t.includes("attention required")) return true;
  const bodyTxt = String((document.body && document.body.innerText) || "").slice(0, 1200).toLowerCase();
  if (bodyTxt.includes("verify you are human")) return true;
  // Ignore invisible reCAPTCHA v3 background anchor/badge iframes (e.g. on arena.ai);
  // only flag a visible interactive reCAPTCHA v2 bframe challenge dialog.
  const bframes = document.querySelectorAll('iframe[src*="recaptcha"][src*="bframe"]');
  for (const fr of bframes) {
    const st = window.getComputedStyle(fr);
    const r = fr.getBoundingClientRect();
    if (st.display !== "none" && st.visibility !== "hidden" && parseFloat(st.opacity || "1") > 0 && r.width >= 200 && r.height >= 200) {
      return true;
    }
  }
  if (!hasVisibleComposer()) {
    const cf = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
    if (cf && cf.offsetParent !== null) {
      const r = cf.getBoundingClientRect();
      if (r.width > 0 && r.height > 0) return true;
    }
  }
  return false;
}
""".strip()


def build_auth_check_js(adapter: WebSiteAdapter) -> str:
    """Build an inspection script that detects signed-in state or manual login/verification gates."""
    cfg = json.dumps(
        {
            "composers": list(adapter.composer_selectors),
            "signedOutHints": list(adapter.signed_out_url_hints),
        }
    )
    return f"""
const cfg = {cfg};
const href = String(location.href || "");
const lowHref = href.toLowerCase();
{_CHALLENGE_DETECTOR_JS}
if (hasBlockingChallenge()) {{
  return {{ ok: true, signed_in: false, needs_sign_in: true, url: href, reason: "Human verification required — open the sign-in window to complete it manually." }};
}}
const onLoginUrl = cfg.signedOutHints.some((h) => lowHref.includes(h));
const hasComposer = hasVisibleComposer();
const signedIn = !onLoginUrl && hasComposer;
return {{
  ok: true,
  signed_in: signedIn,
  needs_sign_in: !signedIn,
  url: href,
  reason: signedIn ? "" : "Sign in to this provider in its window first."
}};
"""


def build_list_models_js(adapter: WebSiteAdapter) -> str:
    """Build a live model-discovery script for the signed-in provider page."""
    cfg = json.dumps(
        {
            "slug": adapter.slug,
            "name": adapter.name,
            "endpoints": list(adapter.model_endpoints),
            "composers": list(adapter.composer_selectors),
            "modelButtons": list(adapter.model_button_selectors),
            "signedOutHints": list(adapter.signed_out_url_hints),
        }
    )
    return f"""
const cfg = {cfg};
const href = String(location.href || "");
const lowHref = href.toLowerCase();
{_CHALLENGE_DETECTOR_JS}
if (hasBlockingChallenge()) {{
  return {{ ok: false, signed_in: false, needs_sign_in: true, error: "Complete verification manually in the provider window.", models: [] }};
}}
if (cfg.signedOutHints.some((h) => lowHref.includes(h))) {{
  return {{ ok: false, signed_in: false, needs_sign_in: true, error: "Not signed in — click Sign in to open the provider window.", models: [] }};
}}

const seen = new Set();
const models = [];
function addModel(id, name) {{
  const cleanId = String(id || "").trim();
  if (!cleanId || cleanId.length > 160 || seen.has(cleanId)) return;
  seen.add(cleanId);
  const cleanName = String(name || cleanId).trim();
  models.push({{ id: cleanId, name: cleanName }});
}}
function harvest(obj) {{
  if (!obj) return;
  if (Array.isArray(obj)) {{
    for (const item of obj) {{
      if (typeof item === "string") addModel(item, item);
      else if (item && typeof item === "object") {{
        if (Array.isArray(item.models)) {{
          if (cfg.slug === "arena_web" && item.arena) {{
            const arenaName = String(item.arena).toLowerCase();
            if (!["text", "chat", "code", "webdev", "search"].includes(arenaName)) continue;
          }}
          harvest(item.models);
          continue;
        }}
        if (item.is_hidden) continue;
        if (cfg.slug === "arena_web" && ("userSelectable" in item || "user_selectable" in item)) {{
          const sel = item.userSelectable ?? item.user_selectable;
          if (!(sel === true || sel === 1 || String(sel).toLowerCase() === "true")) continue;
        }}
        const id = cfg.slug === "arena_web"
          ? (item.publicName || item.displayName || item.slug || item.id || item.name)
          : (item.slug || item.id || item.modelId || item.model_id || item.model || item.name);
        const label = item.displayName || item.title || item.publicName || item.name || id;
        if (id) addModel(id, label);
      }}
    }}
    return;
  }}
  if (typeof obj === "object") {{
    for (const key of ["models", "data", "items", "list", "arenas", "catalog", "blocks"]) {{
      if (obj[key]) harvest(obj[key]);
    }}
  }}
}}

let extraHeaders = {{}};
if (cfg.slug === "chatgpt_web") {{
  try {{
    const sRes = await fetch("/api/auth/session", {{ credentials: "include" }});
    if (sRes.ok) {{
      const sData = await sRes.json();
      if (sData && sData.accessToken) {{
        extraHeaders["Authorization"] = "Bearer " + sData.accessToken;
      }} else if (!sData || !sData.user) {{
        return {{ ok: false, signed_in: false, needs_sign_in: true, error: "Sign in to ChatGPT Web first.", models: [] }};
      }}
    }}
  }} catch (_) {{}}
}}

let sawAuthFail = false;
for (const ep of cfg.endpoints) {{
  try {{
    const res = await fetch(ep, {{ credentials: "include", headers: extraHeaders }});
    if (res.status === 401 || res.status === 403) {{
      sawAuthFail = true;
      continue;
    }}
    if (res.ok) {{
      const body = await res.json();
      harvest(body);
      if (models.length > 0) break;
    }}
  }} catch (_) {{}}
}}

if (models.length === 0) {{
  for (const sel of cfg.modelButtons) {{
    const btn = document.querySelector(sel);
    const label = btn ? String(btn.innerText || btn.textContent || "").trim() : "";
    if (label && label.length <= 80) {{
      addModel(label.toLowerCase().replace(/[^a-z0-9._-]+/g, "-"), label);
      break;
    }}
  }}
}}

let hasComposer = false;
for (const sel of cfg.composers) {{
  const el = document.querySelector(sel);
  if (el && el.offsetParent !== null) {{ hasComposer = true; break; }}
}}
if (models.length === 0 && hasComposer) {{
  addModel("default", cfg.name + " (active session)");
}}
if (models.length === 0) {{
  const msg = sawAuthFail
    ? "Sign in to " + cfg.name + " first."
    : "Open the " + cfg.name + " window and sign in to discover models.";
  return {{ ok: false, signed_in: false, needs_sign_in: true, error: msg, models: [] }};
}}
return {{ ok: true, signed_in: true, models: models.slice(0, 200) }};
"""


def build_send_turn_js(adapter: WebSiteAdapter, prompt: str, model: str) -> str:
    """Build a DOM-scoped prompt submission and reply capture script for a signed-in provider page."""
    cfg = json.dumps(
        {
            "name": adapter.name,
            "prompt": prompt,
            "model": model,
            "composers": list(adapter.composer_selectors),
            "sends": list(adapter.send_selectors),
            "replies": list(adapter.reply_selectors),
            "stops": list(adapter.stop_selectors),
            "signedOutHints": list(adapter.signed_out_url_hints),
        }
    )
    return f"""
const cfg = {cfg};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const href = String(location.href || "").toLowerCase();
{_CHALLENGE_DETECTOR_JS}
if (hasBlockingChallenge()) {{
  return {{ ok: false, needs_sign_in: true, error: "Human verification required in " + cfg.name + " window — open it to verify manually." }};
}}
if (cfg.signedOutHints.some((h) => href.includes(h))) {{
  return {{ ok: false, needs_sign_in: true, error: "Sign in to " + cfg.name + " in Settings → Providers first." }};
}}

function findVisible(selectors) {{
  for (const sel of selectors) {{
    const els = document.querySelectorAll(sel);
    for (const el of els) {{
      if (el && el.offsetParent !== null && !el.disabled) return el;
    }}
  }}
  return null;
}}

const composer = findVisible(cfg.composers);
if (!composer) {{
  return {{ ok: false, needs_sign_in: true, error: "Composer not visible in " + cfg.name + " — open its window and sign in." }};
}}

function collectReplies() {{
  for (const sel of cfg.replies) {{
    const nodes = Array.from(document.querySelectorAll(sel));
    if (nodes.length > 0) return nodes;
  }}
  return [];
}}

const beforeNodes = collectReplies();
const beforeCount = beforeNodes.length;
const beforeLastText = beforeCount > 0 ? String(beforeNodes[beforeCount - 1].innerText || "").trim() : "";

composer.click();
composer.focus();
if (composer.tagName === "TEXTAREA" || composer.tagName === "INPUT") {{
  const proto = composer.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value");
  if (setter && setter.set) setter.set.call(composer, cfg.prompt);
  else composer.value = cfg.prompt;
  composer.dispatchEvent(new InputEvent("input", {{ bubbles: true, data: cfg.prompt, inputType: "insertText" }}));
  composer.dispatchEvent(new Event("change", {{ bubbles: true }}));
}} else {{
  let inserted = false;
  try {{
    const sel = window.getSelection();
    if (sel) {{
      const target = composer.querySelector("p") || composer;
      const range = document.createRange();
      range.selectNodeContents(target);
      sel.removeAllRanges();
      sel.addRange(range);
      if ((composer.innerText || composer.textContent || "").trim()) {{
        try {{ document.execCommand("selectAll", false, null); document.execCommand("delete", false, null); }} catch (_) {{}}
      }}
    }}
    if (document.execCommand("insertText", false, cfg.prompt) && (composer.innerText || composer.textContent || "").trim()) {{
      inserted = true;
    }}
  }} catch (_) {{}}
  if (!inserted) {{
    try {{
      const dt = new DataTransfer();
      dt.setData("text/plain", cfg.prompt);
      composer.dispatchEvent(new ClipboardEvent("paste", {{ bubbles: true, cancelable: true, clipboardData: dt }}));
      if ((composer.innerText || composer.textContent || "").trim()) inserted = true;
    }} catch (_) {{}}
  }}
  if (!inserted) {{
    composer.textContent = cfg.prompt;
    composer.dispatchEvent(new InputEvent("input", {{ bubbles: true, data: cfg.prompt, inputType: "insertText" }}));
  }}
}}

await sleep(250);
let sendBtn = findVisible(cfg.sends);
if (!sendBtn) {{
  await sleep(250);
  sendBtn = findVisible(cfg.sends);
}}
if (sendBtn) {{
  sendBtn.click();
}} else {{
  composer.dispatchEvent(new KeyboardEvent("keydown", {{ key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }}));
}}

let lastText = "";
let stableSince = 0;
let sawNew = false;
const deadline = Date.now() + 85000;
while (Date.now() < deadline) {{
  await sleep(350);
  const nodes = collectReplies();
  const isStreaming = Boolean(findVisible(cfg.stops));
  let candidate = "";
  if (nodes.length > beforeCount) {{
    candidate = String(nodes[nodes.length - 1].innerText || "").trim();
  }} else if (nodes.length > 0) {{
    const cur = String(nodes[nodes.length - 1].innerText || "").trim();
    if (cur && cur !== beforeLastText) candidate = cur;
  }}
  if (candidate && candidate !== cfg.prompt.trim()) {{
    sawNew = true;
    if (candidate !== lastText) {{
      lastText = candidate;
      stableSince = Date.now();
    }} else if (!isStreaming && stableSince > 0 && Date.now() - stableSince >= 1800) {{
      return {{ ok: true, text: lastText }};
    }}
  }}
}}
if (sawNew && lastText) {{
  return {{ ok: true, text: lastText }};
}}
return {{ ok: false, error: cfg.name + " did not produce a reply before timeout — check its sign-in window." }};
"""
