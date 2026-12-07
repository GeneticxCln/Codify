//! Tauri-native WebKitGTK host for signed-in web-chat AI providers (`protocol: "web_session"`).
//!
//! Architecture & security boundaries:
//! - Every provider window uses label `provider-<slug>` and holds an **empty** Tauri
//!   capability set (`src-tauri/capabilities/provider.json`): no `invoke`, no event
//!   listeners, no filesystem, no shell.
//! - Sessions live in persistent WebKit storage under `<CODIFY_HOME>/provider-webviews/<slug>`
//!   so manual logins survive restarts. External browser cookies are never scraped.
//! - Sign-in and human verification challenges are strictly manual: `open` shows and
//!   focuses the real WebKitGTK window for the user, and HTTPS OAuth popups (e.g.
//!   Google Sign-In on Kimi/ChatGPT/Claude) are allowed within the same WebKit session.
//! - Closing a provider window hides it instead of destroying the signed-in session.
//! - On Linux, replies arrive directly over WebKitGTK's native `UserContentManager`
//!   script message handler (`codifyProvider`), which is immune to strict site CSPs
//!   (ChatGPT, Arena.ai, Claude) while carrying bounded JSON text only. Non-Linux
//!   targets fall back to `codify-bridge://reply/...`.

use std::collections::HashMap;
use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::Duration;

use serde::Deserialize;
use tauri::{
    AppHandle, Manager, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
};
use tokio::sync::{mpsc, oneshot};

use crate::webview_bridge::{self, BridgeRequest, BRIDGE_SCHEME, CHUNK_CHARS, MAX_REPLY_CHARS};

/// Prefix for every provider webview window label.
pub const PROVIDER_LABEL_PREFIX: &str = "provider-";

/// Native WebKitGTK script message handler name registered on provider webviews.
const NATIVE_HANDLER_NAME: &str = "codifyProvider";

/// Minimum and maximum wall-clock timeouts accepted for a provider JS evaluation.
const MIN_EVAL_TIMEOUT_MS: u64 = 5_000;
const MAX_EVAL_TIMEOUT_MS: u64 = 180_000;
const DEFAULT_EVAL_TIMEOUT_MS: u64 = 90_000;

/// Maximum JS payload accepted from the local authenticated engine.
const MAX_SCRIPT_CHARS: usize = 256 * 1024;

static NATIVE_PENDING: Mutex<Option<HashMap<String, oneshot::Sender<String>>>> = Mutex::new(None);

fn with_native_pending<T>(f: impl FnOnce(&mut HashMap<String, oneshot::Sender<String>>) -> T) -> T {
    let mut guard = NATIVE_PENDING.lock().unwrap_or_else(|e| e.into_inner());
    let map = guard.get_or_insert_with(HashMap::new);
    f(map)
}

fn begin_native(id: &str) -> oneshot::Receiver<String> {
    let (tx, rx) = oneshot::channel();
    with_native_pending(|map| {
        map.insert(id.to_string(), tx);
    });
    rx
}

fn abandon_native(id: &str) {
    with_native_pending(|map| {
        map.remove(id);
    });
}

/// Deliver a JSON envelope `{"id":"<req_id>","payload":<value>}` posted by WebKitGTK's
/// native `window.webkit.messageHandlers.codifyProvider.postMessage(...)`.
pub fn deliver_native_reply(raw: &str) -> bool {
    if raw.len() > MAX_REPLY_CHARS {
        return false;
    }
    let Ok(parsed) = serde_json::from_str::<serde_json::Value>(raw) else {
        return false;
    };
    let Some(id) = parsed.get("id").and_then(|v| v.as_str()) else {
        return false;
    };
    if id.is_empty() || id.len() > 128 || !id.chars().all(|c| c.is_ascii_alphanumeric()) {
        return false;
    }
    let payload = parsed
        .get("payload")
        .cloned()
        .unwrap_or(serde_json::Value::Null);
    let sender = with_native_pending(|map| map.remove(id));
    match sender {
        Some(tx) => tx.send(payload.to_string()).is_ok(),
        None => false,
    }
}

/// One bridge request polled from `GET /web-providers/bridge/next`.
#[derive(Debug, Clone, Deserialize)]
pub struct ProviderBridgeRequest {
    pub id: String,
    pub op: String,
    pub slug: String,
    #[serde(default)]
    pub url: Option<String>,
    #[serde(default)]
    pub title: Option<String>,
    #[serde(default)]
    pub script: Option<String>,
    #[serde(default)]
    pub timeout_ms: Option<u64>,
}

/// Validate a provider slug (`^[a-z][a-z0-9_-]{0,48}$`) and return its window label.
pub fn provider_label(slug: &str) -> Result<String, String> {
    let clean = slug.trim();
    if clean.is_empty() || clean.len() > 48 {
        return Err("invalid provider slug length".to_string());
    }
    let mut chars = clean.chars();
    let first = chars.next().ok_or_else(|| "empty slug".to_string())?;
    if !first.is_ascii_lowercase() {
        return Err("provider slug must start with a lowercase letter".to_string());
    }
    if !chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '-') {
        return Err("provider slug contains invalid characters".to_string());
    }
    Ok(format!("{PROVIDER_LABEL_PREFIX}{clean}"))
}

/// Validate an origin URL for a signed-in web provider window.
///
/// Only public `https://` URLs are allowed; `http://`, `file://`, `javascript:`,
/// `data:`, `localhost`, loopback, and private/link-local IPs are refused.
pub fn parse_provider_url(raw: &str) -> Result<Url, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.len() > 2_000 {
        return Err("provider URL is empty or too long".to_string());
    }
    let url = Url::parse(trimmed).map_err(|e| format!("invalid provider URL: {e}"))?;
    if url.scheme() != "https" {
        return Err(format!(
            "provider URL must use https (got {})",
            url.scheme()
        ));
    }
    let Some(host) = url.host_str() else {
        return Err("provider URL has no host".to_string());
    };
    let low = host.to_ascii_lowercase();
    if low == "localhost" || low.ends_with(".localhost") || low.ends_with(".local") {
        return Err("provider URL cannot target localhost".to_string());
    }
    if let Ok(ip) = low.trim_matches(['[', ']']).parse::<IpAddr>() {
        let forbidden = match ip {
            IpAddr::V4(v4) => {
                v4.is_loopback()
                    || v4.is_private()
                    || v4.is_link_local()
                    || v4.is_unspecified()
                    || v4.is_broadcast()
            }
            IpAddr::V6(v6) => {
                v6.is_loopback()
                    || v6.is_unspecified()
                    || (v6.segments()[0] & 0xfe00) == 0xfc00
                    || (v6.segments()[0] & 0xffc0) == 0xfe80
            }
        };
        if forbidden {
            return Err("provider URL cannot target a local or private IP".to_string());
        }
    }
    Ok(url)
}

/// Persistent WebKit data directory for one provider (`<CODIFY_HOME>/provider-webviews/<slug>`).
fn provider_data_dir(slug: &str) -> PathBuf {
    let base = std::env::var_os("CODIFY_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".codify")))
        .unwrap_or_else(|| PathBuf::from("/tmp/codify"));
    base.join("provider-webviews").join(slug)
}

/// Wrap an async JS snippet so its resolved JSON object travels back over
/// WebKitGTK's CSP-proof native `codifyProvider` message handler (falling back
/// to `codify-bridge://reply/...` when unavailable).
pub fn wrap_eval_script(request_id: &str, body_js: &str) -> Result<String, String> {
    if request_id.is_empty()
        || request_id.len() > 128
        || !request_id.chars().all(|c| c.is_ascii_alphanumeric())
    {
        return Err("invalid request id".to_string());
    }
    if body_js.is_empty() || body_js.len() > MAX_SCRIPT_CHARS {
        return Err("provider script is empty or exceeds size limit".to_string());
    }
    let id_lit = serde_json::to_string(request_id)
        .map_err(|e| format!("failed to encode request id: {e}"))?;
    let scheme_lit = serde_json::to_string(BRIDGE_SCHEME)
        .map_err(|e| format!("failed to encode bridge scheme: {e}"))?;
    let handler_lit = serde_json::to_string(NATIVE_HANDLER_NAME)
        .map_err(|e| format!("failed to encode handler name: {e}"))?;
    Ok(format!(
        r#"(function() {{
  const __id = {id_lit};
  const __scheme = {scheme_lit};
  const __handler = {handler_lit};
  const __chunkSize = {CHUNK_CHARS};
  let __sent = false;
  function __sendChunk(url) {{
    try {{ fetch(url, {{ mode: "no-cors" }}).catch(function() {{}}); }} catch (_) {{}}
    try {{ const img = new Image(); img.src = url; }} catch (_) {{}}
    try {{ if (navigator.sendBeacon) navigator.sendBeacon(url); }} catch (_) {{}}
  }}
  function __reply(obj) {{
    if (__sent) return;
    __sent = true;
    const safeObj = obj === undefined ? null : obj;
    try {{
      const mh = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers[__handler];
      if (mh && typeof mh.postMessage === "function") {{
        mh.postMessage(JSON.stringify({{ id: __id, payload: safeObj }}));
        return;
      }}
    }} catch (_) {{}}
    let payload = "";
    try {{
      payload = encodeURIComponent(JSON.stringify(safeObj));
    }} catch (err) {{
      payload = encodeURIComponent(JSON.stringify({{ ok: false, error: String(err) }}));
    }}
    const total = Math.max(1, Math.ceil(payload.length / __chunkSize));
    for (let i = 0; i < total; i++) {{
      const slice = payload.slice(i * __chunkSize, (i + 1) * __chunkSize);
      const last = i === total - 1 ? "1" : "0";
      __sendChunk(__scheme + "://reply/" + __id + "/" + i + "/" + last + "/" + slice);
    }}
  }}
  Promise.resolve()
    .then(async function() {{
{body_js}
    }})
    .then(function(val) {{ __reply(val === undefined ? {{ ok: true }} : val); }})
    .catch(function(err) {{
      __reply({{ ok: false, error: (err && err.message) ? String(err.message) : String(err) }});
    }});
}})();"#
    ))
}

#[cfg(target_os = "linux")]
fn configure_linux_provider_webview(win: &WebviewWindow, title: &str) {
    use std::cell::Cell;
    use std::rc::Rc;

    use gtk::prelude::{Cast, ContainerExt, GtkWindowExt, WidgetExt};
    use webkit2gtk::{
        NavigationPolicyDecision, NavigationPolicyDecisionExt, PolicyDecisionExt,
        PolicyDecisionType, SettingsExt, URIRequestExt, UserContentInjectedFrames,
        UserContentManagerExt, UserScript, UserScriptInjectionTime, WebView, WebViewExt,
    };

    const HIDDEN_RAF_SHIM_JS: &str = r#"(function() {
  if (window.__codifyRafPatched) return;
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
    const t = setTimeout(function() {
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
})();"#;

    let win_for_visible = win.clone();
    let popup_title = format!("{title} — Sign In");
    let _ = win.with_webview(move |wv| {
        let inner = wv.inner();
        if let Some(settings) = WebViewExt::settings(&inner) {
            // Allow OAuth sign-in popups triggered by JS click handlers (e.g. Google Sign-In on Kimi).
            settings.set_javascript_can_open_windows_automatically(true);
        }
        if let Some(ucm) = inner.user_content_manager() {
            let raf_script = UserScript::new(
                HIDDEN_RAF_SHIM_JS,
                UserContentInjectedFrames::TopFrame,
                UserScriptInjectionTime::Start,
                &[],
                &[],
            );
            ucm.add_script(&raf_script);
            let _ = ucm.register_script_message_handler(NATIVE_HANDLER_NAME);
            ucm.connect_script_message_received(Some(NATIVE_HANDLER_NAME), |_ucm, js_result| {
                if let Some(js_val) = js_result.js_value() {
                    let raw = js_val.to_string();
                    deliver_native_reply(raw.as_str());
                }
            });
        }

        // Handle window.open() OAuth popups (including window.open("") / about:blank
        // followed by popup.location.href = "https://accounts.google.com/...", which
        // Tauri's default URL-parsed on_new_window drops). Popups share the exact same
        // WebKit WebContext / persistent cookies / window.opener and are capped to 2.
        let open_popups = Rc::new(Cell::new(0usize));
        inner.connect_create(move |parent_wv, nav_action| {
            if !win_for_visible.is_visible().unwrap_or(false) || open_popups.get() >= 2 {
                return None;
            }
            let initial_uri = nav_action
                .clone()
                .request()
                .and_then(|req| req.uri())
                .map(|u| u.to_string())
                .unwrap_or_default();
            if !initial_uri.is_empty()
                && !initial_uri.starts_with("https://")
                && !initial_uri.starts_with("about:")
            {
                return None;
            }

            let popup_wv = WebView::with_related_view(parent_wv);
            if let Some(settings) = WebViewExt::settings(&popup_wv) {
                settings.set_javascript_can_open_windows_automatically(true);
            }
            popup_wv.connect_decide_policy(|_wv, decision, policy_type| {
                if policy_type == PolicyDecisionType::NavigationAction {
                    if let Some(nav_dec) = decision.downcast_ref::<NavigationPolicyDecision>() {
                        if let Some(act) = nav_dec.navigation_action() {
                            if let Some(uri) = act.request().and_then(|r| r.uri()) {
                                let u = uri.as_str();
                                if !u.starts_with("https://") && !u.starts_with("about:") {
                                    decision.ignore();
                                    return true;
                                }
                            }
                        }
                    }
                }
                false
            });

            let popup_win = gtk::Window::new(gtk::WindowType::Toplevel);
            popup_win.set_title(&popup_title);
            popup_win.set_default_size(560, 720);
            popup_win.set_position(gtk::WindowPosition::Center);
            popup_win.add(&popup_wv);

            open_popups.set(open_popups.get() + 1);
            let count_dec = Rc::clone(&open_popups);
            popup_win.connect_destroy(move |_| {
                count_dec.set(count_dec.get().saturating_sub(1));
            });

            let win_show = popup_win.clone();
            popup_wv.connect_ready_to_show(move |_| {
                win_show.show_all();
                win_show.present();
            });
            let win_close = popup_win.clone();
            popup_wv.connect_close(move |_| {
                win_close.close();
            });

            Some(popup_wv.upcast::<gtk::Widget>())
        });
    });
}

#[cfg(not(target_os = "linux"))]
fn configure_linux_provider_webview(_win: &WebviewWindow, _title: &str) {}

/// Ensure the `provider-<slug>` window exists, creating it with persistent storage if needed.
fn ensure_window(
    app: &AppHandle,
    slug: &str,
    url: &Url,
    title: &str,
    visible: bool,
) -> Result<WebviewWindow, String> {
    let label = provider_label(slug)?;
    if let Some(existing) = app.get_webview_window(&label) {
        if visible {
            let _ = existing.show();
            let _ = existing.unminimize();
            let _ = existing.set_focus();
        }
        return Ok(existing);
    }

    let data_dir = provider_data_dir(slug);
    let _ = std::fs::create_dir_all(&data_dir);

    let win = WebviewWindowBuilder::new(app, &label, WebviewUrl::External(url.clone()))
        .title(title)
        .inner_size(1100.0, 780.0)
        .visible(visible)
        .data_directory(data_dir)
        .on_navigation(|next_url| {
            // Allow normal HTTPS navigations (including vendor OAuth sign-in hops) and
            // refuse local/non-HTTP(S) schemes so a provider page can never open file://.
            matches!(next_url.scheme(), "https" | "about")
        })
        .build()
        .map_err(|e| format!("failed to open provider window {label}: {e}"))?;

    configure_linux_provider_webview(&win, title);

    // Hide on close so the user's signed-in WebKit session remains active.
    let win_for_close = win.clone();
    win.on_window_event(move |event| {
        if let WindowEvent::CloseRequested { api, .. } = event {
            api.prevent_close();
            let _ = win_for_close.hide();
        }
    });

    if visible {
        let _ = win.show();
        let _ = win.set_focus();
    }
    Ok(win)
}

/// Dispatch one engine request to a provider webview window.
pub async fn serve(
    app: &AppHandle,
    request: ProviderBridgeRequest,
) -> Result<serde_json::Value, String> {
    let label = provider_label(&request.slug)?;
    match request.op.as_str() {
        "open" => {
            let raw_url = request
                .url
                .as_deref()
                .ok_or_else(|| "open requires url".to_string())?;
            let url = parse_provider_url(raw_url)?;
            let title = request
                .title
                .unwrap_or_else(|| format!("Codify — {} Sign In", request.slug));
            let win = ensure_window(app, &request.slug, &url, &title, true)?;
            let current = win.url().map(|u| u.to_string()).unwrap_or_default();
            Ok(serde_json::json!({
                "open": true,
                "visible": true,
                "url": current,
            }))
        }
        "hide" => {
            if let Some(win) = app.get_webview_window(&label) {
                let _ = win.hide();
                let current = win.url().map(|u| u.to_string()).unwrap_or_default();
                Ok(serde_json::json!({
                    "open": true,
                    "visible": false,
                    "url": current,
                }))
            } else {
                Ok(serde_json::json!({
                    "open": false,
                    "visible": false,
                    "url": "",
                }))
            }
        }
        "status" => {
            if let Some(win) = app.get_webview_window(&label) {
                let visible = win.is_visible().unwrap_or(false);
                let current = win.url().map(|u| u.to_string()).unwrap_or_default();
                Ok(serde_json::json!({
                    "open": true,
                    "visible": visible,
                    "url": current,
                }))
            } else {
                Ok(serde_json::json!({
                    "open": false,
                    "visible": false,
                    "url": "",
                }))
            }
        }
        "eval" => {
            let script_body = request
                .script
                .as_deref()
                .ok_or_else(|| "eval requires script".to_string())?;
            let win = match app.get_webview_window(&label) {
                Some(existing) => existing,
                None => {
                    let raw_url = request.url.as_deref().ok_or_else(|| {
                        "provider window is not open and no url was supplied".to_string()
                    })?;
                    let url = parse_provider_url(raw_url)?;
                    let title = request
                        .title
                        .unwrap_or_else(|| format!("Codify — {}", request.slug));
                    let created = ensure_window(app, &request.slug, &url, &title, false)?;
                    tokio::time::sleep(Duration::from_millis(1_800)).await;
                    created
                }
            };

            let wrapped = wrap_eval_script(&request.id, script_body)?;
            let native_rx = begin_native(&request.id);
            let bridge_req = BridgeRequest {
                id: request.id.clone(),
                op: "provider_eval".to_string(),
                tab: None,
                selector: None,
                max_chars: None,
                url: None,
                text: None,
            };
            let scheme_rx = webview_bridge::begin(&bridge_req)?;
            if let Err(err) = win.eval(&wrapped) {
                abandon_native(&request.id);
                webview_bridge::abandon(&request.id);
                return Err(format!("failed to evaluate script in {label}: {err}"));
            }

            let timeout_ms = request
                .timeout_ms
                .unwrap_or(DEFAULT_EVAL_TIMEOUT_MS)
                .clamp(MIN_EVAL_TIMEOUT_MS, MAX_EVAL_TIMEOUT_MS);
            let (merged_tx, mut merged_rx) = mpsc::channel::<String>(2);
            let tx_native = merged_tx.clone();
            tauri::async_runtime::spawn(async move {
                if let Ok(val) = native_rx.await {
                    let _ = tx_native.send(val).await;
                }
            });
            tauri::async_runtime::spawn(async move {
                if let Ok(val) = scheme_rx.await {
                    let _ = merged_tx.send(val).await;
                }
            });
            let outcome =
                tokio::time::timeout(Duration::from_millis(timeout_ms), merged_rx.recv()).await;

            abandon_native(&request.id);
            webview_bridge::abandon(&request.id);

            match outcome {
                Ok(Some(json_str)) => serde_json::from_str::<serde_json::Value>(&json_str)
                    .map_err(|e| format!("invalid JSON reply from provider page: {e}")),
                Ok(None) => Err("provider page reply channel closed before answering".to_string()),
                Err(_) => Err(format!(
                    "provider webview timed out after {}s",
                    timeout_ms / 1000
                )),
            }
        }
        other => Err(format!("unknown provider bridge op: {other}")),
    }
}

fn post_answer(
    client: &reqwest::Client,
    base: &str,
    token: &str,
    id: &str,
    result: serde_json::Value,
) {
    let client = client.clone();
    let url = format!("{base}/web-providers/bridge/answer");
    let token = token.to_string();
    let body = serde_json::json!({
        "id": id,
        "ok": true,
        "result": result,
    });
    tauri::async_runtime::spawn(async move {
        let _ = client.post(url).bearer_auth(token).json(&body).send().await;
    });
}

fn post_refusal(client: &reqwest::Client, base: &str, token: &str, id: &str, reason: &str) {
    let client = client.clone();
    let url = format!("{base}/web-providers/bridge/answer");
    let token = token.to_string();
    let body = serde_json::json!({
        "id": id,
        "ok": false,
        "error": reason,
    });
    tauri::async_runtime::spawn(async move {
        let _ = client.post(url).bearer_auth(token).json(&body).send().await;
    });
}

/// Start the long-poll bridge loop that connects the engine to `provider-*` WebView windows.
pub fn start(app: AppHandle, engine: crate::SharedEngineState) {
    tauri::async_runtime::spawn(async move {
        let client = crate::engine_http_client();
        loop {
            let (base, token) = {
                let state = engine.lock().await;
                match (&state.token, &state.port) {
                    (Some(token), Some(port)) => {
                        (format!("http://127.0.0.1:{port}"), token.clone())
                    }
                    _ => {
                        drop(state);
                        tokio::time::sleep(Duration::from_secs(2)).await;
                        continue;
                    }
                }
            };

            let polled = client
                .get(format!("{base}/web-providers/bridge/next?wait=20"))
                .bearer_auth(&token)
                .send()
                .await;
            let Ok(response) = polled else {
                tokio::time::sleep(Duration::from_secs(2)).await;
                continue;
            };
            if !response.status().is_success() {
                tokio::time::sleep(Duration::from_secs(2)).await;
                continue;
            }
            let Ok(body) = response.json::<serde_json::Value>().await else {
                tokio::time::sleep(Duration::from_secs(2)).await;
                continue;
            };
            let Some(req_val) = body.get("request") else {
                tokio::time::sleep(Duration::from_secs(2)).await;
                continue;
            };
            if req_val.is_null() {
                continue;
            }
            let Ok(request) = serde_json::from_value::<ProviderBridgeRequest>(req_val.clone())
            else {
                tokio::time::sleep(Duration::from_secs(1)).await;
                continue;
            };

            let app_clone = app.clone();
            let client_clone = client.clone();
            let base_clone = base.clone();
            let token_clone = token.clone();
            tauri::async_runtime::spawn(async move {
                let id = request.id.clone();
                match serve(&app_clone, request).await {
                    Ok(value) => post_answer(&client_clone, &base_clone, &token_clone, &id, value),
                    Err(reason) => {
                        post_refusal(&client_clone, &base_clone, &token_clone, &id, &reason)
                    }
                }
            });
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn provider_slug_validation_and_label_format() {
        assert_eq!(
            provider_label("chatgpt_web").unwrap(),
            "provider-chatgpt_web"
        );
        assert_eq!(
            provider_label("freebuff_web").unwrap(),
            "provider-freebuff_web"
        );
        assert!(provider_label("").is_err());
        assert!(provider_label("1bad").is_err());
        assert!(provider_label("../escape").is_err());
        assert!(provider_label("Upper").is_err());
    }

    #[test]
    fn provider_url_requires_public_https() {
        assert!(parse_provider_url("https://chatgpt.com/").is_ok());
        assert!(parse_provider_url("https://aistudio.tencent.ai/").is_ok());
        assert!(parse_provider_url("http://chatgpt.com/").is_err());
        assert!(parse_provider_url("file:///etc/passwd").is_err());
        assert!(parse_provider_url("javascript:alert(1)").is_err());
        assert!(parse_provider_url("https://localhost:8080/").is_err());
        assert!(parse_provider_url("https://127.0.0.1/").is_err());
        assert!(parse_provider_url("https://10.0.0.1/").is_err());
    }

    #[test]
    fn wrap_eval_script_rejects_bad_ids_and_uses_native_handler() {
        assert!(wrap_eval_script("bad/id", "return {ok:true};").is_err());
        assert!(wrap_eval_script("", "return {ok:true};").is_err());
        let wrapped = wrap_eval_script("abc123", "return { ok: true };").unwrap();
        assert!(wrapped.contains("\"abc123\""));
        assert!(wrapped.contains("codifyProvider"));
        assert!(wrapped.contains("codify-bridge"));
        assert!(wrapped.contains("return { ok: true };"));
    }

    #[test]
    fn native_reply_delivers_only_to_pending_id() {
        let mut rx = begin_native("req42");
        assert!(!deliver_native_reply("{\"id\":\"other\",\"payload\":{}}"));
        assert!(deliver_native_reply(
            "{\"id\":\"req42\",\"payload\":{\"ok\":true}}"
        ));
        assert!(!deliver_native_reply(
            "{\"id\":\"req42\",\"payload\":{\"ok\":false}}"
        ));
        let received = rx.try_recv().expect("expected delivered payload");
        assert_eq!(received, "{\"ok\":true}");
    }

    #[test]
    fn provider_capability_is_declared_empty() {
        let cap_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("capabilities")
            .join("provider.json");
        let raw =
            std::fs::read_to_string(&cap_path).expect("capabilities/provider.json must exist");
        let parsed: serde_json::Value = serde_json::from_str(&raw).expect("valid JSON");
        assert_eq!(parsed["identifier"], "provider");
        assert_eq!(parsed["webviews"], serde_json::json!(["provider-*"]));
        assert_eq!(parsed["permissions"], serde_json::json!([]));
    }
}
