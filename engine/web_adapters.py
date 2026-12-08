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
    prefer_enter_submit: bool = False
    composer_selectors: tuple[str, ...] = (
        "textarea[placeholder]",
        "textarea",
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
        "article",
        ".markdown",
        ".prose",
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
        "/sign_in",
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
        prefer_enter_submit=False,
        composer_selectors=(
            "#prompt-textarea",
            'div[contenteditable="true"][id="prompt-textarea"]',
            'textarea[data-id="root"]',
            'textarea[name="prompt-textarea"]',
            '[contenteditable="true"][role="textbox"]',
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
        model_endpoints=(),
        prefer_enter_submit=False,
        composer_selectors=(
            'div.ProseMirror[contenteditable="true"]',
            '[contenteditable="true"][role="textbox"]',
            'fieldset [contenteditable="true"]',
            'div[contenteditable="true"]',
        ),
        send_selectors=(
            'button[aria-label="Send message"]',
            'button[aria-label="Send Message"]',
            'button[data-testid="send-button"]',
            'button[aria-label*="Send" i]',
            'button[type="submit"]',
        ),
        reply_selectors=(
            "[data-is-streaming] .font-claude-response",
            "[data-is-streaming] .standard-markdown",
            "[data-is-streaming] .progressive-markdown",
            '[data-is-streaming] [class*="markdown"]',
            ".font-claude-response",
            ".font-claude-message",
            '[data-testid="assistant-message"]',
            ".prose",
        ),
        stop_selectors=(
            'button[aria-label="Stop response"]',
            'button[aria-label="Stop Response"]',
            'button[aria-label*="Stop generating" i]',
            '[data-is-streaming="true"]',
        ),
        model_button_selectors=('button[data-testid="model-selector-dropdown"]',),
    ),
    "deepseek_web": WebSiteAdapter(
        slug="deepseek_web",
        name="DeepSeek Web",
        origin="https://chat.deepseek.com/",
        model_endpoints=("/api/v0/models",),
        prefer_enter_submit=True,
        composer_selectors=(
            "textarea#chat-input",
            'textarea[placeholder*="DeepSeek" i]',
            "textarea",
        ),
        send_selectors=(
            'button[aria-label*="Send" i]',
            'button[type="submit"]',
            'div[role="button"][aria-disabled="false"]:has(svg)',
        ),
        reply_selectors=(
            ".ds-markdown",
            ".ds-markdown-paragraph",
            '[class*="ds-markdown"]',
            '[class*="ds-message"] [class*="markdown"]',
            ".markdown-body",
            ".prose",
        ),
        stop_selectors=('button[aria-label*="Stop" i]', '[class*="stop-btn"]'),
    ),
    "qwen_web": WebSiteAdapter(
        slug="qwen_web",
        name="Qwen Web",
        origin="https://chat.qwen.ai/",
        model_endpoints=("/api/models", "/api/v2/models"),
        prefer_enter_submit=True,
        composer_selectors=(
            "textarea#chat-input",
            'textarea[placeholder*="Qwen" i]',
            'textarea[placeholder*="Ask" i]',
            '[contenteditable="true"][role="textbox"]',
            "textarea",
        ),
        send_selectors=(
            "button#send-message-button",
            'button[aria-label*="Send" i]',
            'button[type="submit"]',
        ),
        reply_selectors=(
            '[class*="response-message"] [class*="markdown"]',
            ".response-message-content",
            ".markdown-prose",
            '[class*="assistant"] [class*="markdown"]',
            '[data-role="assistant"]',
            "article .markdown",
        ),
        stop_selectors=('button[aria-label*="Stop" i]', 'button[id*="stop"]', '[class*="stop-btn"]'),
    ),
    "kimi_web": WebSiteAdapter(
        slug="kimi_web",
        name="Kimi Web",
        origin="https://www.kimi.ai/en",
        model_endpoints=("/api/models",),
        prefer_enter_submit=False,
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
            '[class*="send-button"]:not(.disabled)',
            'button[type="submit"]',
        ),
        reply_selectors=(
            '[class*="segment-assistant"] [class*="markdown"]',
            '[class*="chat-content-item-assistant"] [class*="markdown"]',
            '[class*="segment-assistant"] .segment-content-box',
            '[class*="assistant"] [class*="markdown"]',
            ".markdown-container",
            ".markdown",
            ".prose",
        ),
        stop_selectors=(
            'button[aria-label*="Stop" i]',
            '[class*="stop-button"]',
            '[class*="stop-btn"]',
        ),
        model_button_selectors=(".current-model", ".chat-editor-action .kimi-menu-trigger-wrapper"),
    ),
    "zai_web": WebSiteAdapter(
        slug="zai_web",
        name="Z.AI Web",
        origin="https://chat.z.ai/",
        model_endpoints=("/api/models", "/api/v1/models"),
        prefer_enter_submit=False,
        composer_selectors=(
            "textarea#chat-input",
            'textarea[placeholder*="Send a Message" i]',
            'textarea[placeholder*="Ask" i]',
            'textarea[placeholder*="Message" i]',
            '[contenteditable="true"][role="textbox"]',
            "textarea",
        ),
        send_selectors=(
            "button#send-message-button",
            'button[aria-label*="Send Message" i]',
            'button[aria-label*="Send" i]',
            'button[type="submit"]',
        ),
        reply_selectors=(
            ".chat-assistant .markdown-prose",
            ".chat-assistant",
            "#response-content-container",
            ".markdown-prose:not(.chat-user)",
            '[class*="response-content"] [class*="markdown"]',
            '[data-role="assistant"]',
        ),
        stop_selectors=('button[aria-label*="Stop" i]', 'button[id*="stop"]', '[class*="stop-btn"]'),
    ),
    "minimax_web": WebSiteAdapter(
        slug="minimax_web",
        name="MiniMax Web",
        origin="https://agent.minimax.io/",
        model_endpoints=("/api/models",),
        prefer_enter_submit=False,
        composer_selectors=(
            'div.tiptap.ProseMirror[contenteditable="true"]',
            '.ProseMirror[contenteditable="true"]',
            '[contenteditable="true"][aria-label*="Enter message" i]',
            '[contenteditable="true"][role="textbox"]',
            "textarea#chat-input",
            "textarea",
        ),
        send_selectors=(
            '[role="button"][aria-label*="Send" i]',
            'button[aria-label*="Send" i]',
            'button[type="submit"]',
            '[class*="send-btn"]',
            '[class*="send-button"]',
        ),
        reply_selectors=(
            '[class*="assistant"] [class*="markdown"]',
            '[class*="message-content"] [class*="markdown"]',
            ".markdown-body",
            ".prose",
            '[data-role="assistant"]',
            "article .markdown",
        ),
        stop_selectors=(
            '[role="button"][aria-label*="Stop" i]',
            'button[aria-label*="Stop" i]',
            '[class*="stop-btn"]',
            '[class*="stop-button"]',
        ),
    ),
    "tencent_web": WebSiteAdapter(
        slug="tencent_web",
        name="Tencent AI Studio",
        origin="https://aistudio.tencent.ai/",
        model_endpoints=(
            "https://api.hy.tencent.ai/api/vision_platform/public/auditOpenAPI/model/list",
        ),
        prefer_enter_submit=False,
        composer_selectors=(
            "div.hy-chat-input-wrapper textarea.t-textarea__inner",
            'textarea[placeholder*="Ask me anything" i]',
            "textarea.t-textarea__inner",
            '[contenteditable="true"][role="textbox"]',
            "textarea",
        ),
        send_selectors=(
            "div.hy-chat-input-send-btn:not(.hy-chat-input-send-btn--disabled)",
            ".hy-chat-input-send-btn:not(.hy-chat-input-send-btn--disabled)",
            '.hy-chat-input__content-bottom--right [class*="send-btn"]:not([class*="disabled"])',
            'button[aria-label*="Send" i]',
            'button[type="submit"]',
        ),
        reply_selectors=(
            ".hyc-content-md",
            ".hyc-component-text",
            '[class*="hyc-content"]',
            '[class*="hy-markdown"]',
            '[class*="speech-markdown"]',
            ".t-chat__text--assistant",
            '[class*="t-chat-item"][class*="assistant"]',
            ".markdown-body",
            ".prose",
        ),
        stop_selectors=(
            ".hy-chat-input-stop-btn",
            '[class*="stop-btn"]',
            '[class*="stop-icon"]',
            'button[aria-label*="Stop" i]',
        ),
    ),
    "freebuff_web": WebSiteAdapter(
        slug="freebuff_web",
        name="Freebuff",
        origin="https://freebuff.com/app",
        model_endpoints=("/api/models",),
        prefer_enter_submit=False,
        composer_selectors=(
            "div.composer-input[data-composer-input]",
            'div.composer-input[contenteditable="true"]',
            'div[role="textbox"][aria-label*="Freebuff" i]',
            '[contenteditable="true"][role="textbox"]',
            "textarea",
        ),
        send_selectors=(
            "button.send-key:not([disabled])",
            'button[aria-label="Send message"]',
            'button[aria-label*="Send" i]',
            'button[type="submit"]',
        ),
        reply_selectors=(
            '[data-role="assistant"] [class*="markdown"]',
            '[data-role="assistant"] .prose',
            '[data-message-author-role="assistant"]',
            '[class*="assistant-message"] [class*="markdown"]',
            '[class*="assistant"] [class*="markdown"]',
            '[class*="assistant"] .prose',
            '[data-role="assistant"]',
            ".prose",
            ".markdown",
        ),
        stop_selectors=(
            "button.stop-key",
            'button[aria-label*="Stop" i]',
            'button[data-tooltip*="Stop" i]',
            '[class*="stop-btn"]',
            '[class*="stop-button"]',
        ),
        model_button_selectors=('button[aria-haspopup="listbox"]', 'button[aria-haspopup="menu"]'),
    ),
    "google_ai_web": WebSiteAdapter(
        slug="google_ai_web",
        name="Google AI Mode",
        origin="https://www.google.com/search?udm=50",
        model_endpoints=(),
        prefer_enter_submit=True,
        composer_selectors=('textarea[aria-label]', "textarea", 'div[contenteditable="true"]'),
        send_selectors=(
            'button[aria-label*="Send" i]',
            'button[aria-label*="Submit" i]',
            'button[aria-label*="Search" i]',
            'button[type="submit"]',
        ),
        reply_selectors=('[data-subtree="aimc"]', '[role="article"]', ".markdown"),
        stop_selectors=('button[aria-label*="Stop" i]',),
    ),
    "arena_web": WebSiteAdapter(
        slug="arena_web",
        name="Arena.ai",
        origin="https://arena.ai/?mode=direct",
        model_endpoints=("/nextjs-api/model-catalog", "/api/v1/model-catalog"),
        prefer_enter_submit=False,
        composer_selectors=(
            'div[contenteditable="true"]',
            '[contenteditable="true"][role="textbox"]',
            'textarea[name="message"]',
            "textarea[placeholder]",
            "textarea",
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
            '[data-message-id]',
        ),
        stop_selectors=('button[aria-label*="Stop" i]', 'button[data-testid*="stop" i]'),
    ),
}


def get_web_adapter(slug: str) -> WebSiteAdapter | None:
    return WEB_ADAPTERS.get((slug or "").strip().lower())


# When a WebKitGTK provider window is hidden on Wayland, requestAnimationFrame stops
# ticking, which stalls React/ProseMirror/Lexical input flush and token streaming.
# Patching rAF to fall back to setTimeout(16ms) during active hidden turns keeps
# every web app responsive without popping the sign-in window open.
_HIDDEN_RAF_SHIM_JS = """
if (!window.__codifyRafPatched) {
  window.__codifyRafPatched = true;
  window.__codifyRafActive = false;
  const origRAF = window.requestAnimationFrame.bind(window);
  const origCAF = window.cancelAnimationFrame.bind(window);
  const timers = new Map();
  let nextId = 900000000;
  window.requestAnimationFrame = function(cb) {
    if (!document.hidden) return origRAF(cb);
    const id = ++nextId;
    const delay = window.__codifyRafActive ? 16 : 250;
    const t = setTimeout(() => {
      timers.delete(id);
      try { cb(performance.now()); } catch (_) {}
    }, delay);
    timers.set(id, t);
    return id;
  };
  window.cancelAnimationFrame = function(id) {
    if (timers.has(id)) {
      clearTimeout(timers.get(id));
      timers.delete(id);
      return;
    }
    return origCAF(id);
  };
}
""".strip()


_CHALLENGE_DETECTOR_JS = """
function isUsableEl(el) {
  if (!el || el.disabled || el.hidden || el.getAttribute("aria-hidden") === "true") return false;
  const elId = String(el.id || "").toLowerCase();
  const elName = String(el.getAttribute ? (el.getAttribute("name") || "") : "").toLowerCase();
  if (elId.includes("recaptcha") || elName.includes("recaptcha")) return false;
  if (el.style && (el.style.display === "none" || el.style.visibility === "hidden")) return false;
  try {
    const st = window.getComputedStyle(el);
    if (st && (st.display === "none" || st.visibility === "hidden")) return false;
  } catch (_) {}
  return true;
}
function hasVisibleComposer() {
  for (const sel of (cfg.composers || [])) {
    try {
      const els = document.querySelectorAll(sel);
      for (const el of els) {
        if (isUsableEl(el)) return true;
      }
    } catch (_) {}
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
    if (cf && isUsableEl(cf)) {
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
  if (cfg.slug === "chatgpt_web" && /reserved_gate|_alpha_model_/i.test(cleanId)) return;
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
    const label = btn ? String(btn.innerText || btn.textContent || "").replace(/\\s+/g, " ").trim() : "";
    if (label && label.length <= 80) {{
      addModel(label.toLowerCase().replace(/[^a-z0-9._-]+/g, "-"), label);
      break;
    }}
  }}
}}

const hasComposer = hasVisibleComposer();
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
            "slug": adapter.slug,
            "name": adapter.name,
            "prompt": prompt,
            "model": model,
            "preferEnter": adapter.prefer_enter_submit,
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
{_HIDDEN_RAF_SHIM_JS}
{_CHALLENGE_DETECTOR_JS}
window.__codifyRafActive = true;
try {{
  const href = String(location.href || "").toLowerCase();
  if (hasBlockingChallenge()) {{
    return {{ ok: false, needs_sign_in: true, error: "Human verification required in " + cfg.name + " window — open it to verify manually." }};
  }}
  if (cfg.signedOutHints.some((h) => href.includes(h))) {{
    return {{ ok: false, needs_sign_in: true, error: "Sign in to " + cfg.name + " in Settings → Providers first." }};
  }}

  function findUsable(selectors) {{
    for (const sel of selectors) {{
      try {{
        const els = document.querySelectorAll(sel);
        for (const el of els) {{
          if (isUsableEl(el)) return el;
        }}
      }} catch (_) {{}}
    }}
    return null;
  }}

  const composer = findUsable(cfg.composers);
  if (!composer) {{
    const foundInputs = Array.from(document.querySelectorAll('textarea, [contenteditable="true"], input[type="text"]'))
      .slice(0, 4)
      .map((e) => e.tagName.toLowerCase() + (e.id ? "#" + e.id : "") + (e.getAttribute("name") ? "[name=" + e.getAttribute("name") + "]" : "") + (e.disabled ? ":disabled" : ""))
      .join(",");
    return {{ ok: false, needs_sign_in: true, error: "Composer not visible in " + cfg.name + " (" + location.href + "; inputs=" + (foundInputs || "none") + ") — open its window and sign in." }};
  }}

  function isChromeOrInput(n) {{
    if (!n || !n.closest) return false;
    return Boolean(n.closest(
      'form, fieldset, nav, aside, header, footer, textarea, input, ' +
      '[contenteditable="true"], .ProseMirror, .hy-chat-input-wrapper, ' +
      '[data-testid="user-message"], [data-message-author-role="user"], ' +
      '.chat-user, [class*="user-message"], [class*="chat-user"], [class*="segment-user"]'
    ));
  }}

  function collectReplies() {{
    for (const sel of cfg.replies) {{
      try {{
        const nodes = Array.from(document.querySelectorAll(sel)).filter((n) => !isChromeOrInput(n) && String(n.innerText || "").trim().length > 0);
        if (nodes.length > 0) return nodes;
      }} catch (_) {{}}
    }}
    try {{
      const fb = Array.from(document.querySelectorAll('main [class*="markdown"], main [class*="prose"], article [class*="markdown"], article')).filter(
        (n) => !isChromeOrInput(n) && String(n.innerText || "").trim().length > 0
      );
      if (fb.length > 0) return fb;
    }} catch (_) {{}}
    return [];
  }}

  function findScopedSend(box) {{
    const scopes = [];
    const form = box.closest ? box.closest("form") : null;
    if (form) scopes.push(form);
    let cur = box.parentElement;
    for (let depth = 0; depth < 7 && cur; depth++) {{
      if (cur.tagName === "BODY" || cur.tagName === "MAIN") break;
      scopes.push(cur);
      cur = cur.parentElement;
    }}
    const skipRe = /(deepthink|search|think|attach|voice|upload|new chat|reason|web|model|add|file|image|mic|close|cancel|expand|collapse|menu|more|plus|tool|mode|direct|battle|record|audio|camera|clip)/;
    function isEnabledSendCandidate(btn) {{
      if (!isUsableEl(btn)) return false;
      if (btn.getAttribute("aria-disabled") === "true") return false;
      if (btn.getAttribute("aria-haspopup")) return false;
      const cls = String(btn.className || "").toLowerCase();
      if (cls.includes("disabled")) return false;
      const lbl = String(
        (btn.getAttribute("aria-label") || "") + " " +
        (btn.getAttribute("title") || "") + " " +
        (btn.innerText || btn.textContent || "")
      ).trim().toLowerCase();
      if (lbl && skipRe.test(lbl) && !lbl.includes("send") && !lbl.includes("submit")) return false;
      return true;
    }}
    // Pass 1: site-specific send selectors inside composer scopes
    for (const scope of scopes) {{
      for (const sel of cfg.sends) {{
        try {{
          const found = Array.from(scope.querySelectorAll(sel)).filter(isEnabledSendCandidate);
          if (found.length) return found[found.length - 1];
        }} catch (_) {{}}
      }}
    }}
    // Pass 2: any explicitly labelled send/submit button near the composer
    for (const scope of scopes) {{
      const btns = Array.from(scope.querySelectorAll('button, [role="button"]')).filter(isEnabledSendCandidate);
      for (const btn of btns) {{
        const lbl = String(
          (btn.getAttribute("aria-label") || "") + " " +
          (btn.getAttribute("title") || "") + " " +
          (btn.getAttribute("data-testid") || "")
        ).toLowerCase();
        if (lbl.includes("send") || lbl.includes("submit")) return btn;
      }}
    }}
    // Pass 3: last enabled icon/submit button in the nearest composer toolbar (Arena-Desktop fallback)
    for (const scope of scopes) {{
      const btns = Array.from(scope.querySelectorAll('button, [role="button"]')).filter((btn) => {{
        if (!isEnabledSendCandidate(btn)) return false;
        return btn.type === "submit" || Boolean(btn.querySelector("svg"));
      }});
      if (btns.length) return btns[btns.length - 1];
    }}
    return findUsable(cfg.sends);
  }}

  function composerText(box) {{
    if (box.tagName === "TEXTAREA" || box.tagName === "INPUT") {{
      return String(box.value || "").trim();
    }}
    return String(box.innerText || box.textContent || "").trim();
  }}

  function normWS(s) {{
    return String(s || "").replace(/\\s+/g, " ").trim();
  }}

  const startHref = String(location.href || "");
  const normPrompt = normWS(cfg.prompt);
  const normPromptHead = normPrompt.slice(0, 60);
  const promptNeedle = normPrompt.slice(0, 24);
  function hasInsertedPrompt(box) {{
    // If the SPA navigated to a new conversation URL or unmounted the old composer,
    // the prompt was already submitted and cleared.
    if (!box || !box.isConnected || String(location.href || "") !== startHref) return false;
    const cur = normWS(composerText(box));
    if (!cur) return false;
    return promptNeedle ? cur.includes(promptNeedle) : cur.length > 0;
  }}

  const beforeNodes = collectReplies();
  const beforeCount = beforeNodes.length;
  const beforeLastText = beforeCount > 0 ? String(beforeNodes[beforeCount - 1].innerText || "").trim() : "";

  // Observation-only fetch tap for sites whose stream protocol is cleaner than DOM scraping
  // (Arena.ai /nextjs-api/stream/ and DeepSeek /api/v0/chat/completion). Never alters any request.
  const obs = {{ active: false, done: false, text: "", status: 0 }};
  const origFetch = window.fetch;
  const tapArena = cfg.slug === "arena_web";
  const tapDeepSeek = cfg.slug === "deepseek_web";
  if ((tapArena || tapDeepSeek) && typeof origFetch === "function") {{
    window.fetch = function(input, init) {{
      const reqUrl = typeof input === "string" ? input : (input && input.url ? String(input.url) : "");
      const p = origFetch.apply(this, arguments);
      const wantArena = tapArena && reqUrl.includes("/nextjs-api/stream/");
      const wantDS = tapDeepSeek && reqUrl.includes("/api/v0/chat/completion");
      if (wantArena || wantDS) {{
        obs.active = true;
        p.then(async (res) => {{
          obs.status = res.status;
          try {{
            const clone = res.clone();
            const reader = clone.body && clone.body.getReader ? clone.body.getReader() : null;
            if (!reader) {{
              obs.done = true;
              return;
            }}
            const dec = new TextDecoder();
            let buf = "";
            let dsPath = "";
            const dsFragTypes = {{}};
            const handleLine = (rawLine) => {{
              const line = rawLine.trim();
              if (!line) return;
              if (wantArena) {{
                let payload = null;
                if (line.startsWith("a0:")) payload = line.slice(3);
                else if (line.startsWith("0:")) payload = line.slice(2);
                if (payload !== null) {{
                  try {{
                    const parsed = JSON.parse(payload);
                    if (typeof parsed === "string") obs.text += parsed;
                  }} catch (_) {{}}
                }}
                return;
              }}
              if (wantDS && line.startsWith("data:")) {{
                const payload = line.slice(5).trim();
                if (!payload || payload === "[DONE]") return;
                try {{
                  const pkt = JSON.parse(payload);
                  if (!pkt || typeof pkt !== "object") return;
                  if (Array.isArray(pkt.choices) && pkt.choices[0] && pkt.choices[0].delta && pkt.choices[0].delta.content) {{
                    obs.text += String(pkt.choices[0].delta.content);
                    return;
                  }}
                  if (typeof pkt.p === "string") dsPath = pkt.p;
                  const val = pkt.v;
                  if (typeof val === "string" && val) {{
                    const fm = dsPath.match(/^response\\/fragments\\/(\\d+)\\/content$/);
                    if (fm) {{
                      const ft = String(dsFragTypes[Number(fm[1])] || "");
                      if (!ft.includes("THINK")) obs.text += val;
                    }} else if (dsPath.includes("content") && !dsPath.includes("think") && !dsPath.includes("reason")) {{
                      obs.text += val;
                    }} else if (!dsPath) {{
                      obs.text += val;
                    }}
                  }} else if (Array.isArray(val) && dsPath.endsWith("fragments")) {{
                    const baseIdx = pkt.o === "SET" ? 0 : Object.keys(dsFragTypes).length;
                    if (pkt.o === "SET") {{ for (const k of Object.keys(dsFragTypes)) delete dsFragTypes[k]; }}
                    val.forEach((item, offset) => {{
                      if (!item || typeof item !== "object") return;
                      const itype = String(item.type || "").toUpperCase();
                      if (itype) dsFragTypes[baseIdx + offset] = itype;
                      if (typeof item.content === "string" && item.content && !itype.includes("THINK")) {{
                        obs.text += item.content;
                      }}
                    }});
                  }}
                }} catch (_) {{}}
              }}
            }};
            while (true) {{
              const chunk = await reader.read();
              if (chunk.done) break;
              buf += dec.decode(chunk.value, {{ stream: true }});
              const lines = buf.split("\\n");
              buf = lines.pop() || "";
              for (const rawLine of lines) handleLine(rawLine);
            }}
            if (buf.trim()) handleLine(buf);
          }} catch (_) {{}}
          obs.done = true;
        }}).catch(() => {{ obs.done = true; }});
      }}
      return p;
    }};
  }}

  composer.click();
  composer.focus();
  await sleep(80);
  let insertMethod = "none";
  if (composer.tagName === "TEXTAREA" || composer.tagName === "INPUT") {{
    try {{
      composer.select();
      if (document.execCommand("insertText", false, cfg.prompt) && hasInsertedPrompt(composer)) {{
        insertMethod = "textarea_execCommand";
      }}
    }} catch (_) {{}}
    if (insertMethod === "none") {{
      const proto = composer.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, "value");
      if (composer._valueTracker && typeof composer._valueTracker.setValue === "function") {{
        try {{ composer._valueTracker.setValue("__codify_reset__"); }} catch (_) {{}}
      }}
      if (setter && setter.set) setter.set.call(composer, cfg.prompt);
      else composer.value = cfg.prompt;
      composer.dispatchEvent(new Event("input", {{ bubbles: true }}));
      composer.dispatchEvent(new InputEvent("input", {{ bubbles: true, data: cfg.prompt, inputType: "insertText" }}));
      composer.dispatchEvent(new Event("change", {{ bubbles: true }}));
      insertMethod = "value_setter";
    }}
  }} else {{
    const isLexical =
      composer.getAttribute("data-lexical-editor") === "true" ||
      Boolean(composer.__lexicalEditor) ||
      (composer.classList && composer.classList.contains("chat-input-editor"));
    try {{
      const sel = window.getSelection();
      if (sel) {{
        const target = composer.querySelector("p") || composer;
        const range = document.createRange();
        range.selectNodeContents(target);
        sel.removeAllRanges();
        sel.addRange(range);
        if (composerText(composer)) {{
          try {{ document.execCommand("selectAll", false, null); document.execCommand("delete", false, null); }} catch (_) {{}}
        }}
        if (isLexical) {{
          const t2 = composer.querySelector("p") || composer;
          const r2 = document.createRange();
          r2.selectNodeContents(t2);
          r2.collapse(false);
          sel.removeAllRanges();
          sel.addRange(r2);
        }}
      }}
      if (document.execCommand("insertText", false, cfg.prompt) && hasInsertedPrompt(composer)) {{
        insertMethod = "execCommand";
      }}
    }} catch (_) {{}}
    if (insertMethod === "none") {{
      try {{
        const dt = new DataTransfer();
        dt.setData("text/plain", cfg.prompt);
        composer.dispatchEvent(new ClipboardEvent("paste", {{ bubbles: true, cancelable: true, clipboardData: dt }}));
        await sleep(60);
        if (hasInsertedPrompt(composer)) insertMethod = "paste";
      }} catch (_) {{}}
    }}
    if (insertMethod === "none") {{
      try {{
        const dt2 = new DataTransfer();
        dt2.setData("text/plain", cfg.prompt);
        composer.dispatchEvent(new InputEvent("beforeinput", {{ bubbles: true, cancelable: true, data: cfg.prompt, dataTransfer: dt2, inputType: "insertFromPaste" }}));
        await sleep(60);
        if (hasInsertedPrompt(composer)) insertMethod = "beforeinput_paste";
      }} catch (_) {{}}
    }}
    if (insertMethod === "none" && !isLexical) {{
      composer.innerHTML = "";
      for (const line of String(cfg.prompt).split("\\n")) {{
        const p = document.createElement("p");
        p.textContent = line;
        composer.appendChild(p);
      }}
      composer.dispatchEvent(new InputEvent("beforeinput", {{ bubbles: true, cancelable: true, data: cfg.prompt, inputType: "insertText" }}));
      composer.dispatchEvent(new Event("input", {{ bubbles: true }}));
      composer.dispatchEvent(new InputEvent("input", {{ bubbles: true, data: cfg.prompt, inputType: "insertText" }}));
      insertMethod = "dom_paragraphs";
    }} else if (!isLexical) {{
      composer.dispatchEvent(new InputEvent("input", {{ bubbles: true, data: cfg.prompt, inputType: "insertText" }}));
    }}
  }}

  function fireEnter(box) {{
    box.focus();
    const opts = {{ key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }};
    box.dispatchEvent(new KeyboardEvent("keydown", opts));
    box.dispatchEvent(new KeyboardEvent("keypress", opts));
    box.dispatchEvent(new KeyboardEvent("keyup", opts));
  }}

  function fullClick(btn) {{
    try {{ btn.dispatchEvent(new PointerEvent("pointerdown", {{ bubbles: true, cancelable: true }})); }} catch (_) {{}}
    try {{ btn.dispatchEvent(new MouseEvent("mousedown", {{ bubbles: true, cancelable: true }})); }} catch (_) {{}}
    try {{ btn.dispatchEvent(new MouseEvent("mouseup", {{ bubbles: true, cancelable: true }})); }} catch (_) {{}}
    btn.click();
  }}

  let submitMethod = "none";
  for (let attempt = 0; attempt < 5; attempt++) {{
    await sleep(attempt === 0 ? 180 : 280);
    if (!hasInsertedPrompt(composer) || Boolean(findUsable(cfg.stops))) {{
      if (submitMethod === "none") submitMethod = "cleared";
      break;
    }}
    if (cfg.preferEnter && attempt === 0) {{
      fireEnter(composer);
      submitMethod = "enter";
      continue;
    }}
    const sendBtn = findScopedSend(composer);
    if (sendBtn && attempt < 3) {{
      fullClick(sendBtn);
      submitMethod = "click";
      await sleep(220);
      if (!hasInsertedPrompt(composer) || Boolean(findUsable(cfg.stops))) break;
    }} else {{
      const form = composer.closest ? composer.closest("form") : null;
      if (attempt === 3 && form && typeof form.requestSubmit === "function") {{
        try {{ form.requestSubmit(); submitMethod = "requestSubmit"; }} catch (_) {{ fireEnter(composer); submitMethod = "enter_fallback"; }}
      }} else {{
        fireEnter(composer);
        submitMethod = "enter_fallback";
      }}
    }}
  }}

  function isEchoOfPrompt(text) {{
    const nc = normWS(text);
    if (!nc) return true;
    if (nc === normPrompt) return true;
    if (normPromptHead.length >= 24 && nc.startsWith(normPromptHead)) return true;
    if (nc.length >= 32 && normPrompt.includes(nc)) return true;
    return false;
  }}

  function hasLoginDialog() {{
    const dialogs = document.querySelectorAll('[role="dialog"], [class*="login-modal"], [class*="auth-modal"], [class*="signin"]');
    for (const d of dialogs) {{
      if (!isUsableEl(d)) continue;
      const t = String(d.innerText || "").slice(0, 400).toLowerCase();
      if (/(sign in|log in|continue with google|create.*account|phone number|verification code)/.test(t)) return true;
    }}
    return false;
  }}

  function isPlaceholderText(text) {{
    const nc = normWS(text).toLowerCase();
    return /^(thinking|thought|reasoning|searching|generating|loading|working|analyzing|planning|one moment|please wait)[\\s.…]*$/.test(nc);
  }}

  let lastText = "";
  let stableSince = 0;
  let sawNew = false;
  let lastDsPoll = 0;
  let beforeDsCount = -1;
  async function pollDeepSeekHistory() {{
    const m = String(location.pathname || "").match(/\\/a\\/chat\\/s\\/([0-9a-fA-F-]{{16,}})/);
    if (!m) return null;
    let tok = "";
    try {{
      const raw = localStorage.getItem("userToken") || "";
      if (raw) {{
        try {{ const p = JSON.parse(raw); tok = String(p.value || p.token || raw); }} catch (_) {{ tok = raw; }}
      }}
    }} catch (_) {{}}
    const hdrs = tok ? {{ Authorization: "Bearer " + tok }} : {{}};
    try {{
      const r = await origFetch("/api/v0/chat/history_messages?chat_session_id=" + encodeURIComponent(m[1]), {{
        credentials: "include",
        headers: hdrs,
      }});
      if (!r.ok) return null;
      const j = await r.json();
      const msgs = (j && j.data && j.data.biz_data && Array.isArray(j.data.biz_data.chat_messages))
        ? j.data.biz_data.chat_messages
        : [];
      const assistants = msgs.filter((x) => x && String(x.role || "").toUpperCase() === "ASSISTANT");
      if (!assistants.length) return {{ count: 0, text: "", streaming: true }};
      const last = assistants[assistants.length - 1];
      let text = String(last.content || "").trim();
      if (!text && Array.isArray(last.fragments)) {{
        text = last.fragments
          .filter((f) => f && !String(f.type || "").toUpperCase().includes("THINK"))
          .map((f) => String(f.content || ""))
          .join("\\n")
          .trim();
      }}
      const st = String(last.status || "").toUpperCase();
      const streaming = ["WIP", "PENDING", "STREAMING", "IN_PROGRESS"].includes(st) || !text;
      return {{ count: assistants.length, text, streaming }};
    }} catch (_) {{
      return null;
    }}
  }}
  if (tapDeepSeek) {{
    const initDs = await pollDeepSeekHistory();
    beforeDsCount = initDs ? initDs.count : 0;
  }}
  const pollStarted = Date.now();
  const deadline = pollStarted + 82000;
  try {{
  while (Date.now() < deadline) {{
    await sleep(350);
    if (obs.active && obs.text.trim()) {{
      const oText = obs.text.trim();
      if (obs.done) {{
        return {{ ok: true, text: oText }};
      }}
      sawNew = true;
      if (oText !== lastText) {{
        lastText = oText;
        stableSince = Date.now();
      }}
      continue;
    }}
    if (tapDeepSeek && Date.now() - lastDsPoll >= 1200) {{
      lastDsPoll = Date.now();
      const ds = await pollDeepSeekHistory();
      if (ds && ds.text && (ds.count > beforeDsCount || String(location.href || "") !== startHref)) {{
        if (!ds.streaming) {{
          return {{ ok: true, text: ds.text }};
        }}
        sawNew = true;
        lastText = ds.text;
        stableSince = Date.now();
      }}
    }}
    const nodes = collectReplies();
    const isStreaming = Boolean(findUsable(cfg.stops)) || (obs.active && !obs.done);
    let candidate = "";
    if (nodes.length > beforeCount) {{
      candidate = String(nodes[nodes.length - 1].innerText || "").trim();
    }} else if (nodes.length > 0) {{
      const cur = String(nodes[nodes.length - 1].innerText || "").trim();
      if (cur && cur !== beforeLastText) candidate = cur;
    }}
    if (candidate && !isEchoOfPrompt(candidate) && !isPlaceholderText(candidate)) {{
      sawNew = true;
      if (candidate !== lastText) {{
        lastText = candidate;
        stableSince = Date.now();
      }} else if (!isStreaming && stableSince > 0 && Date.now() - stableSince >= 1800) {{
        return {{ ok: true, text: lastText }};
      }}
    }}
    // Fail fast if a login modal appeared or the prompt never left the composer after 4.5s.
    if (!sawNew && !isStreaming && Date.now() - pollStarted >= 4500) {{
      if (hasLoginDialog()) {{
        return {{ ok: false, needs_sign_in: true, error: "Sign in to " + cfg.name + " in Settings → Providers → Sign in first." }};
      }}
      if (hasInsertedPrompt(composer)) {{
        let nearScope = composer.parentElement;
        for (let k = 0; k < 4 && nearScope && nearScope.parentElement && nearScope.parentElement.tagName !== "BODY"; k++) {{
          nearScope = nearScope.parentElement;
        }}
        const nearBtns = nearScope
          ? Array.from(nearScope.querySelectorAll('button, [role="button"]'))
              .slice(0, 8)
              .map((b) => (b.tagName.toLowerCase() + (b.getAttribute("aria-disabled") === "true" ? ":dis" : "") + "(" + (b.getAttribute("aria-label") || (b.innerText || "").trim().slice(0, 12) || (b.querySelector("svg") ? "svg" : "")) + ")"))
              .join("|")
          : "";
        return {{
          ok: false,
          error: cfg.name + " could not submit prompt (" + insertMethod + "/" + submitMethod + "; url=" + location.pathname + "; btns=" + nearBtns + ") — open its sign-in window to verify you are signed in.",
        }};
      }}
    }}
  }}
  if (obs.text.trim()) {{
    return {{ ok: true, text: obs.text.trim() }};
  }}
  if (sawNew && lastText) {{
    return {{ ok: true, text: lastText }};
  }}
  const stillInBox = hasInsertedPrompt(composer);
  const scopeBtns = Array.from((composer.closest && composer.closest("form")) ? composer.closest("form").querySelectorAll("button, [role=button]") : [])
    .slice(0, 5)
    .map((b) => (b.id ? "#" + b.id : "") + (b.getAttribute("aria-label") || b.getAttribute("data-testid") || b.className.toString().slice(0, 24)))
    .join("|");
  const detail = stillInBox
    ? "prompt stayed in composer (" + insertMethod + "/" + submitMethod + "; btns=" + scopeBtns + ")"
    : "submitted (" + insertMethod + "/" + submitMethod + ") at " + location.href + " but reply selector matched " + collectReplies().length + " nodes";
  return {{ ok: false, error: cfg.name + " did not produce a reply before timeout — " + detail + "." }};
  }} finally {{
    if ((tapArena || tapDeepSeek) && typeof origFetch === "function") {{
      window.fetch = origFetch;
    }}
  }}
}} finally {{
  window.__codifyRafActive = false;
}}
"""
