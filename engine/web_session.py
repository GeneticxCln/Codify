"""Engine half of the Tauri WebView session bridge and `WebSessionProvider` (`protocol: "web_session"`).

Mirrors `engine/webview_bridge.py`'s long-poll design (`GET /web-providers/bridge/next`
and `POST /web-providers/bridge/answer`) so signed-in provider webviews run inside the
Tauri shell with zero GTK/GUI dependencies in Python and zero extra WebSockets.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from engine.cli_provider import (
    extract_tool_reply,
    format_completion_prompt,
    format_tool_turn_prompt,
)
from engine.providers import BaseProvider, ProviderError, redact_secrets
from engine.toolcall import ToolReply, ToolSpec
from engine.web_adapters import (
    WEB_ADAPTERS,
    WebSiteAdapter,
    build_auth_check_js,
    build_list_models_js,
    build_send_turn_js,
    get_web_adapter,
)

POLL_WAIT_S = 20.0
ATTACHED_WINDOW_S = POLL_WAIT_S * 3.0
CONTROL_TIMEOUT_S = 15.0
EVAL_TIMEOUT_S = 95.0


class WebBridgeAnswer(BaseModel):
    """What the Tauri shell posts back to `POST /web-providers/bridge/answer`."""

    id: str
    ok: bool = True
    result: Any = None
    error: str | None = None


@dataclass
class _PendingRequest:
    id: str
    payload: dict[str, Any]
    future: asyncio.Future[dict[str, Any]]


class WebSessionBridge:
    """In-process long-poll queue connecting Python `WebSessionProvider` to Tauri's `provider_webview`."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[_PendingRequest] = asyncio.Queue()
        self._pending: dict[str, _PendingRequest] = {}
        self._last_poll_at: float = 0.0

    def is_attached(self) -> bool:
        return self._last_poll_at > 0 and (time.monotonic() - self._last_poll_at) <= ATTACHED_WINDOW_S

    async def next_request(self, wait_s: float = POLL_WAIT_S) -> dict[str, Any] | None:
        self._last_poll_at = time.monotonic()
        bounded = max(0.05, min(wait_s, POLL_WAIT_S))
        try:
            req = await asyncio.wait_for(self._queue.get(), timeout=bounded)
        except asyncio.TimeoutError:
            self._last_poll_at = time.monotonic()
            return None
        self._last_poll_at = time.monotonic()
        return req.payload

    def deliver_answer(self, answer: WebBridgeAnswer) -> bool:
        pending = self._pending.pop(answer.id, None)
        if pending is None or pending.future.done():
            return False
        if answer.ok:
            res = answer.result if isinstance(answer.result, dict) else {"value": answer.result}
            pending.future.set_result(res)
        else:
            pending.future.set_exception(
                ProviderError(
                    "provider_unreachable",
                    redact_secrets(answer.error or "provider webview request failed")[:280],
                )
            )
        return True

    async def _ask(self, payload: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        if not self.is_attached():
            raise ProviderError(
                "provider_unreachable",
                "Codify desktop webview bridge is not attached — open the Codify desktop app to use signed-in web providers",
            )
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        wire = {"id": req_id, **payload}
        pending = _PendingRequest(id=req_id, payload=wire, future=fut)
        self._pending[req_id] = pending
        await self._queue.put(pending)
        try:
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise ProviderError(
                "provider_unreachable",
                f"web provider timed out after {timeout_s:.0f}s waiting for the sign-in window",
            ) from exc
        except asyncio.CancelledError:
            self._pending.pop(req_id, None)
            raise

    async def open_window(self, slug: str) -> dict[str, Any]:
        adapter = _require_adapter(slug)
        return await self._ask(
            {"op": "open", "slug": adapter.slug, "url": adapter.origin, "title": f"Codify — {adapter.name} Sign In"},
            timeout_s=CONTROL_TIMEOUT_S,
        )

    async def hide_window(self, slug: str) -> dict[str, Any]:
        adapter = _require_adapter(slug)
        return await self._ask({"op": "hide", "slug": adapter.slug}, timeout_s=CONTROL_TIMEOUT_S)

    async def window_status(self, slug: str) -> dict[str, Any]:
        adapter = _require_adapter(slug)
        return await self._ask({"op": "status", "slug": adapter.slug}, timeout_s=CONTROL_TIMEOUT_S)

    async def eval_js(
        self,
        slug: str,
        script: str,
        *,
        timeout_s: float = EVAL_TIMEOUT_S,
        open_if_missing: bool = False,
    ) -> dict[str, Any]:
        adapter = _require_adapter(slug)
        payload: dict[str, Any] = {
            "op": "eval",
            "slug": adapter.slug,
            "script": script,
            "timeout_ms": int(timeout_s * 1000),
        }
        if open_if_missing:
            payload["url"] = adapter.origin
            payload["title"] = f"Codify — {adapter.name}"
        return await self._ask(payload, timeout_s=timeout_s + 5.0)


_ACTIVE_BRIDGE: WebSessionBridge | None = None
_SLUG_LOCKS: dict[str, asyncio.Lock] = {}


def _slug_lock(slug: str) -> asyncio.Lock:
    lock = _SLUG_LOCKS.get(slug)
    if lock is None:
        lock = asyncio.Lock()
        _SLUG_LOCKS[slug] = lock
    return lock


def get_web_session_bridge() -> WebSessionBridge:
    global _ACTIVE_BRIDGE
    if _ACTIVE_BRIDGE is None:
        _ACTIVE_BRIDGE = WebSessionBridge()
    return _ACTIVE_BRIDGE


def set_web_session_bridge(bridge: WebSessionBridge | None) -> None:
    global _ACTIVE_BRIDGE
    _ACTIVE_BRIDGE = bridge


def _require_adapter(slug: str) -> WebSiteAdapter:
    adapter = get_web_adapter(slug)
    if adapter is None:
        raise ProviderError("provider_bad_response", f"Unknown web_session provider {slug!r}")
    return adapter


async def check_web_provider_status(
    slug: str, *, bridge: WebSessionBridge | None = None
) -> dict[str, Any]:
    """Return `{slug, name, origin, attached, open, visible, signed_in, reason}` for one web provider."""
    adapter = _require_adapter(slug)
    active = bridge or get_web_session_bridge()
    if not active.is_attached():
        return {
            "slug": adapter.slug,
            "name": adapter.name,
            "origin": adapter.origin,
            "attached": False,
            "open": False,
            "visible": False,
            "signed_in": False,
            "reason": "Desktop shell bridge not attached",
        }
    win = await active.window_status(adapter.slug)
    if not win.get("open"):
        return {
            "slug": adapter.slug,
            "name": adapter.name,
            "origin": adapter.origin,
            "attached": True,
            "open": False,
            "visible": False,
            "signed_in": False,
            "reason": f"Click Sign in to open {adapter.name}",
        }
    auth = await active.eval_js(adapter.slug, build_auth_check_js(adapter), timeout_s=15.0)
    return {
        "slug": adapter.slug,
        "name": adapter.name,
        "origin": adapter.origin,
        "attached": True,
        "open": True,
        "visible": bool(win.get("visible")),
        "signed_in": bool(auth.get("signed_in")),
        "reason": str(auth.get("reason") or ""),
    }


async def list_web_models(
    slug: str, *, bridge: WebSessionBridge | None = None, timeout_s: float = 15.0
) -> list[dict[str, Any]]:
    """Discover live models from an open signed-in `provider-<slug>` webview window."""
    adapter = _require_adapter(slug)
    active = bridge or get_web_session_bridge()
    if not active.is_attached():
        raise ProviderError(
            "provider_unreachable",
            "Desktop webview bridge is not attached — open Codify desktop app to use signed-in web providers",
        )
    win = await active.window_status(adapter.slug)
    if not win.get("open"):
        raise ProviderError(
            "provider_http",
            f"Sign in to {adapter.name} via Settings → Providers → Sign in first",
            status=401,
        )
    res = await active.eval_js(adapter.slug, build_list_models_js(adapter), timeout_s=timeout_s)
    if not res.get("ok"):
        err = redact_secrets(str(res.get("error") or f"Sign in to {adapter.name} first"))
        status_code = 401 if res.get("needs_sign_in") else None
        raise ProviderError("provider_http", err[:260], status=status_code)
    raw_list = res.get("models")
    raw_models: list[Any] = raw_list if isinstance(raw_list, list) else []
    out: list[dict[str, Any]] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        name = str(item.get("name") or mid).strip()
        out.append(
            {
                "id": mid,
                "name": name,
                "provider": adapter.slug,
                "protocol": "web_session",
                "description": f"{adapter.name} · {name}" if name != mid else adapter.name,
                "created": None,
                "supports_chat": True,
                "context_tokens": None,
            }
        )
    return out


class WebSessionProvider(BaseProvider):
    """Codify provider backed by a signed-in Tauri WebView window (`protocol: "web_session"`)."""

    def __init__(
        self,
        provider_slug: str,
        *,
        bridge: WebSessionBridge | None = None,
        timeout_s: float = EVAL_TIMEOUT_S,
    ) -> None:
        self._adapter = _require_adapter(provider_slug)
        self._bridge = bridge
        self._timeout_s = timeout_s

    @property
    def supports_tools(self) -> bool:
        return True

    def _active_bridge(self) -> WebSessionBridge:
        return self._bridge or get_web_session_bridge()

    async def _send_prompt(self, prompt: str, model: str) -> str:
        bridge = self._active_bridge()
        script = build_send_turn_js(self._adapter, prompt, model)
        async with _slug_lock(self._adapter.slug):
            res = await bridge.eval_js(
                self._adapter.slug,
                script,
                timeout_s=self._timeout_s,
                open_if_missing=True,
            )
        if not res.get("ok"):
            err = redact_secrets(str(res.get("error") or f"{self._adapter.name} failed to answer"))
            status_code = 401 if res.get("needs_sign_in") else None
            raise ProviderError("provider_http", err[:280], status=status_code)
        text = str(res.get("text") or "").strip()
        if not text:
            raise ProviderError("provider_bad_response", f"{self._adapter.name} returned an empty reply")
        return text

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float,
        max_tokens: int,
        *,
        num_ctx: int | None = None,
        keep_alive: str | None = None,
        json_schema: dict[str, Any] | None = None,
        thinking_effort: str | None = None,
    ) -> str:
        prompt = format_completion_prompt(system_prompt, user_prompt)
        if json_schema is not None:
            prompt += (
                "\n\nRespond ONLY with a valid JSON object matching this JSON Schema:\n"
                + json.dumps(json_schema, separators=(",", ":"))
            )
        text = await self._send_prompt(prompt, model)
        if json_schema is None and self.on_delta is not None:
            self.on_delta(text)
        return text

    async def complete_with_tools(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        model: str,
        temperature: float,
        max_tokens: int,
        *,
        num_ctx: int | None = None,
        keep_alive: str | None = None,
        cache_prefix: bool = False,
        thinking_effort: str | None = None,
    ) -> ToolReply:
        prompt = format_tool_turn_prompt(system_prompt, messages, tools)
        raw = await self._send_prompt(prompt, model)
        reply = extract_tool_reply(None, raw, tools, id_prefix="web")
        if not reply.tool_calls and reply.text and self.on_delta is not None:
            self.on_delta(reply.text)
        return reply


__all__ = [
    "WEB_ADAPTERS",
    "WebBridgeAnswer",
    "WebSessionBridge",
    "WebSessionProvider",
    "check_web_provider_status",
    "get_web_session_bridge",
    "list_web_models",
    "set_web_session_bridge",
]
