"""Live model discovery — every model the UI shows is fetched from the provider.

There is no hardcoded model list anywhere in Codify. A provider gains, renames,
or retires models on its own schedule; a list compiled into the binary would be
wrong within weeks and would show users models they cannot call (and hide ones
they can). So the catalog is built by asking each *configured* provider what it
serves, using that provider's own credential, and the UI refreshes it every time
it opens.

Three consequences worth stating plainly:

* Adding an API key is enough to see a provider's models — the provider does not
  have to be assigned to an agent role first (`_targets` includes every builtin
  whose key resolves).
* Failures are per-provider, not global: one 401 or one unreachable host must not
  empty the whole picker. Each provider reports its own status.
* An empty catalog is a legitimate answer. If nothing is configured and nothing
  is reachable, the UI is told so instead of being handed a plausible-looking
  default list.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from engine.antigravity import find_agy_binary, list_models as list_antigravity_models
from engine.claude_cli import find_claude_binary, list_models as list_claude_cli_models
from engine.models import BUILTIN_PROVIDERS, CLI_PROTOCOLS, KEYLESS_PROTOCOLS
from engine.opencode_cli import find_opencode_binary, list_models as list_opencode_cli_models
from engine.web_session import get_web_session_bridge, list_web_models
from engine.providers import (
    ProviderError,
    is_local_endpoint,
    trusts_proxy_env,
    key_destination_problem,
    redact_secrets,
    validate_local_base_url,
)

DISCOVERY_TIMEOUT_S = 8.0
MAX_MODELS_PER_PROVIDER = 500
# Ollama's `/api/tags` says nothing about a model's context length; `/api/show` does, one model at a time. So
# it is asked for the newest models only, a few at once, inside a budget of its own that is well under the
# whole provider's `DISCOVERY_TIMEOUT_S`: a slow answer costs a missing number, never the provider's list.
OLLAMA_SHOW_BUDGET_S = 3.0
OLLAMA_SHOW_CONCURRENCY = 8
OLLAMA_SHOW_MAX_MODELS = 64
_OLLAMA_SHOW_CACHE_MAX = 2048
# The most a context length is believed to be. A provider that reports more is reporting something else.
MAX_CONTEXT_TOKENS = 100_000_000
DEFAULT_TTL_S = 60.0
ANTHROPIC_VERSION = "2023-06-01"
GOOGLE_MAX_PAGES = 5


@dataclass
class ProviderTarget:
    """One provider to ask, with the credential and endpoint to ask it at."""

    provider: str
    protocol: str
    base_url: str
    api_key: str = ""
    needs_key: bool = True
    sources: list[str] = field(default_factory=list)


@dataclass
class DiscoveryResult:
    provider: str
    protocol: str
    ok: bool
    models: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    reachable: bool = False
    auth_ok: bool | None = None
    latency_ms: int | None = None
    checked_at: float = field(default_factory=time.time)
    offline_skipped: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "protocol": self.protocol,
            "ok": self.ok,
            "count": len(self.models),
            "error": self.error,
            "reachable": self.reachable,
            "auth_ok": self.auth_ok,
            "latency_ms": self.latency_ms,
            "checked_at": self.checked_at,
            "offline_skipped": self.offline_skipped,
        }


# An ISO 8601 / RFC 3339 timestamp as providers write it: a date, optionally a time with a fraction of any
# length, optionally a `Z` or an offset with or without its colon. Read by hand rather than with
# `datetime.fromisoformat`, which on Python 3.10 (the declared floor) accepts only what `isoformat()` itself
# produces — fractions of exactly three or six digits, offsets as `+HH:MM` — while Ollama's `modified_at` is
# Go's RFC 3339 with nanoseconds. Every model's date failed to parse there and "newest first" quietly became
# alphabetical (review of 2026-09-29).
_ISO_TIMESTAMP = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})"
    r"(?:[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?"
    r"\s*(?:([Zz])|([+-])(\d{2}):?(\d{2}))?"
)


def _iso_day(value: Any) -> float | None:
    """Parse a provider timestamp into epoch seconds (`created` / `created_at`)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    match = _ISO_TIMESTAMP.fullmatch(value.strip())
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction, zulu, sign, off_h, off_m = match.groups()
    try:
        tz: timezone | None = None
        if zulu:
            tz = timezone.utc
        elif sign:
            hours_val = int(off_h)
            minutes_val = int(off_m)
            if hours_val > 23 or minutes_val > 59:
                return None
            delta = timedelta(hours=hours_val, minutes=minutes_val)
            tz = timezone(delta if sign == "+" else -delta)
        return datetime(
            int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
            # Microseconds are the most a datetime holds: a longer fraction is truncated, never rounded.
            int((fraction or "").ljust(6, "0")[:6]), tzinfo=tz,
        ).timestamp()
    except (ValueError, OverflowError):
        return None


def _positive_int(value: Any) -> int | None:
    """A context length a provider reported, or None for anything that is not plainly one.

    An integer, or a float that is one. Not a bool (`True` is an `int` to Python and means nothing here), not
    a string, zero, a negative, or something above `MAX_CONTEXT_TOKENS`: an unknown stays unknown, and is never
    guessed from a name, the way `supports_chat` is never guessed (see `discover_ollama`).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    if not isinstance(value, int) or not 0 < value <= MAX_CONTEXT_TOKENS:
        return None
    return value


# The field names OpenAI-compatible `GET /models` answers use for a context length, first one present wins.
# OpenAI's own answer has none. These are the ones gateways and servers are known to add (OpenRouter, Together
# and Fireworks `context_length`; Groq `context_window`; Mistral `max_context_length`; vLLM `max_model_len`).
# They are field names, not a list of models, and a provider that uses another simply shows no number.
_OPENAI_COMPAT_CONTEXT_KEYS = ("context_length", "context_window", "max_context_length", "max_model_len")


def _openai_compat_context(row: dict[str, Any]) -> int | None:
    """The window a `/models` row reports: a flat key (§2.1), or models.dev's `limit.context` (OpenCode)."""
    for key in _OPENAI_COMPAT_CONTEXT_KEYS:
        n = _positive_int(row.get(key))
        if n is not None:
            return n
    limit = row.get("limit")
    return _positive_int(limit.get("context")) if isinstance(limit, dict) else None


def _openai_compat_chat(row: dict[str, Any]) -> bool | None:
    """Whether a `/models` row says chat/completions serves it, or None when the row does not say.

    A gateway that sells several vendors' models (OpenCode) lists them all but serves only some on
    chat/completions, and says which: `api` is a map keyed by endpoint (`chat-completions`, `responses`,
    `messages`, `embeddings`) and `type` is `chat`, `embedding`, `image`. That is the provider's own
    statement, like Google's `supportedGenerationMethods`, so a model without `chat-completions` is
    marked as not a chat model here rather than failing on the first turn. A row with no `api` map,
    which is every plain OpenAI-compatible server, stays unknown: nothing is read from an id.
    """
    api = row.get("api")
    if not isinstance(api, dict) or not api:
        return None
    return "chat-completions" in api and row.get("type") in (None, "chat")


def _entry(
    *,
    model_id: str,
    name: str | None = None,
    description: str = "",
    created: float | None = None,
    supports_chat: bool | None = None,
    context_tokens: int | None = None,
) -> dict[str, Any]:
    return {
        "id": model_id,
        "name": name or model_id,
        "description": description,
        "created": created,
        "supports_chat": supports_chat,
        # What the *provider reports* as the model's context length, in tokens: its maximum, not what a
        # request will get (an Ollama model gets the `num_ctx` it is asked for). None is "not reported".
        "context_tokens": context_tokens,
    }


# ── per-protocol discovery ──────────────────────────────────────────────────


# (base_url, model, digest) -> the context length `/api/show` reported. Only answers are kept: a model whose
# show failed is asked again next time, inside the same budget. Bounded, and emptied when it fills.
# (endpoint, model, digest) -> (context length, whether it can chat), both from `/api/show`.
# Only answers are kept: a failed or timed-out request is asked again on the next refresh.
_OLLAMA_SHOW: dict[tuple[str, str, str], tuple[int | None, bool | None]] = {}


def _ollama_context_from(show: Any) -> int | None:
    """The context length in an `/api/show` answer: `model_info["<architecture>.context_length"]`."""
    info = show.get("model_info") if isinstance(show, dict) else None
    if not isinstance(info, dict):
        return None
    for key, value in info.items():
        if isinstance(key, str) and (key == "context_length" or key.endswith(".context_length")):
            found = _positive_int(value)
            if found is not None:
                return found
    return None


def _ollama_chat_from(show: Any) -> bool | None:
    """Whether an `/api/show` answer says the model can hold a conversation.

    Ollama lists capabilities as words: `completion` is generation, and an answer that names
    only `embedding` is a model that cannot answer a chat turn. An answer with no list is
    unknown, not a guess — the same rule the rest of this module follows.
    """
    capabilities = show.get("capabilities") if isinstance(show, dict) else None
    if not isinstance(capabilities, list):
        return None
    names = {name for name in capabilities if isinstance(name, str)}
    if not names:
        return None
    return "completion" in names


async def _ollama_show(
    base_url: str, client: httpx.AsyncClient, rows: list[dict[str, Any]]
) -> dict[str, tuple[int | None, bool | None]]:
    """Model name -> (context length, chat-capable), for as many of `rows` as Ollama answers in time.

    `/api/tags` carries neither fact, and `/api/show` carries both: `model_info` has the
    context length and `capabilities` says whether the model can generate at all. Asking it
    here is what keeps an embedding model from being offered as a chat model.

    The newest `OLLAMA_SHOW_MAX_MODELS` are asked about (a library of hundreds is not asked hundreds of
    times on every refresh), `OLLAMA_SHOW_CONCURRENCY` at a time, and whatever has not answered when
    `OLLAMA_SHOW_BUDGET_S` runs out is cancelled and simply has no answer. Answers are remembered by
    `(endpoint, name, digest)`, so a refresh asks only about what is new or changed.
    """
    found: dict[str, tuple[int | None, bool | None]] = {}
    wanted: list[tuple[str, tuple[str, str, str]]] = []
    ranked = sorted(rows, key=lambda m: -(_iso_day(m.get("modified_at")) or 0.0))
    for row in ranked[:OLLAMA_SHOW_MAX_MODELS]:
        name = row.get("name")
        if not isinstance(name, str) or not name:
            continue
        key = (base_url, name, str(row.get("digest") or row.get("modified_at") or ""))
        if key in _OLLAMA_SHOW:
            found[name] = _OLLAMA_SHOW[key]
        else:
            wanted.append((name, key))
    if not wanted:
        return found

    gate = asyncio.Semaphore(OLLAMA_SHOW_CONCURRENCY)

    async def ask(name: str) -> tuple[int | None, bool | None] | None:
        async with gate:
            try:
                reply = await client.post(f"{base_url}/api/show", json={"model": name, "name": name})
                reply.raise_for_status()
                show = reply.json()
                return (_ollama_context_from(show), _ollama_chat_from(show))
            except Exception:
                return None

    tasks = {key: asyncio.ensure_future(ask(name)) for name, key in wanted}
    try:
        _, pending = await asyncio.wait(tasks.values(), timeout=OLLAMA_SHOW_BUDGET_S)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    except asyncio.CancelledError:
        for task in tasks.values():
            task.cancel()
        raise
    for (name, key) in wanted:
        task = tasks[key]
        if task.cancelled() or not task.done() or task.exception() is not None:
            continue
        answer = task.result()
        if answer is None:
            continue
        found[name] = answer
        if len(_OLLAMA_SHOW) >= _OLLAMA_SHOW_CACHE_MAX:
            _OLLAMA_SHOW.clear()
        _OLLAMA_SHOW[key] = answer
    return found


async def discover_ollama(target: ProviderTarget, client: httpx.AsyncClient) -> list[dict[str, Any]]:
    base_url = target.base_url.rstrip("/")
    r = await client.get(f"{base_url}/api/tags")
    r.raise_for_status()
    rows = [m for m in (r.json().get("models") or [])[:MAX_MODELS_PER_PROVIDER] if isinstance(m, dict)]
    shown = await _ollama_show(base_url, client, rows)
    out = []
    for m in rows:
        name = m.get("name")
        if not name:
            continue
        size = (m.get("details") or {}).get("parameter_size")
        context_tokens, supports_chat = shown.get(name, (None, None))
        out.append(
            _entry(
                model_id=name,
                description=f"Local Ollama model ({size})" if size else "Local Ollama model",
                created=_iso_day(m.get("modified_at")),
                # /api/tags reports no capability information; /api/show does, and it is
                # already fetched for the context length. `completion` is the provider's
                # own word for a model that can answer a chat turn, so an embedding model
                # is flagged rather than offered as the default. An answer with no list
                # stays unknown, never True: that is the difference between a fact the
                # provider gave and metadata this module invented.
                supports_chat=supports_chat,
                context_tokens=context_tokens,
            )
        )
    return out


async def discover_openai_compat(
    target: ProviderTarget, client: httpx.AsyncClient
) -> list[dict[str, Any]]:
    """OpenAI, DeepSeek, Groq, OpenRouter, OpenCode and any OpenAI-compatible endpoint.

    The standard `GET /models` response carries no capability metadata, so
    nothing is filtered or relabelled by name — guessing which ids are "chat"
    models from their names is how a hardcoded list sneaks back in. A row that
    states its endpoints is read for them (`_openai_compat_chat`).
    """
    r = await client.get(
        f"{target.base_url.rstrip('/')}/models",
        headers={"Authorization": f"Bearer {target.api_key}"},
    )
    r.raise_for_status()
    data = r.json()
    rows = data.get("data") if isinstance(data, dict) else data
    out = []
    for m in (rows or [])[:MAX_MODELS_PER_PROVIDER]:
        if isinstance(m, str):
            out.append(_entry(model_id=m))
            continue
        model_id = m.get("id")
        if not model_id:
            continue
        owner = m.get("owned_by")
        out.append(
            _entry(
                model_id=model_id,
                description=f"{target.provider} · owned by {owner}" if owner else f"{target.provider} API model",
                created=_iso_day(m.get("created")),
                supports_chat=_openai_compat_chat(m),
                context_tokens=_openai_compat_context(m),
            )
        )
    return out


async def discover_anthropic(
    target: ProviderTarget, client: httpx.AsyncClient
) -> list[dict[str, Any]]:
    # The Models API defaults to a small page size; ask for the lot in one call.
    r = await client.get(
        f"{target.base_url.rstrip('/')}/v1/models",
        params={"limit": MAX_MODELS_PER_PROVIDER},
        headers={"x-api-key": target.api_key, "anthropic-version": ANTHROPIC_VERSION},
    )
    r.raise_for_status()
    out = []
    for m in (r.json().get("data") or [])[:MAX_MODELS_PER_PROVIDER]:
        model_id = m.get("id")
        if not model_id:
            continue
        out.append(
            _entry(
                model_id=model_id,
                name=m.get("display_name") or model_id,
                description="Anthropic model",
                created=_iso_day(m.get("created_at")),
                supports_chat=True,
                # The Models API reports `max_input_tokens` (the context window) per model.
                context_tokens=_positive_int(m.get("max_input_tokens")),
            )
        )
    return out


def _google_id(raw_name: str) -> str:
    """`models/gemini-2.5-flash` → `gemini-2.5-flash`.

    Google returns fully-qualified resource names. Passing one straight into
    `complete()` produced `.../models/models/gemini-…:generateContent`, which
    fails with a confusing 404 — the id has to be stripped at the boundary.
    """
    return raw_name.split("/", 1)[1] if raw_name.startswith("models/") else raw_name


async def discover_google(target: ProviderTarget, client: httpx.AsyncClient) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    page_token: str | None = None
    for _ in range(GOOGLE_MAX_PAGES):
        # The key travels in the x-goog-api-key header, never the URL: a
        # query-string credential lands in proxy and server access logs — the
        # same rule GoogleProvider.complete() follows for generation calls.
        # The key travels in the x-goog-api-key header, never the URL: a
        # query-string credential lands in proxy and server access logs — the
        # same rule GoogleProvider.complete() follows for generation calls.
        params: dict[str, Any] = {"pageSize": 200}
        if page_token:
            params["pageToken"] = page_token
        r = await client.get(
            f"{target.base_url.rstrip('/')}/models",
            params=params,
            headers={"x-goog-api-key": target.api_key},
        )
        r.raise_for_status()
        body = r.json()
        for m in body.get("models") or []:
            raw = m.get("name") or ""
            if not raw:
                continue
            methods = m.get("supportedGenerationMethods") or []
            limit = m.get("inputTokenLimit")
            out.append(
                _entry(
                    model_id=_google_id(raw),
                    name=m.get("displayName") or _google_id(raw),
                    description=(
                        f"Google · {limit:,} token context" if isinstance(limit, int)
                        else "Google model"
                    ),
                    supports_chat=("generateContent" in methods) if methods else None,
                    context_tokens=_positive_int(limit),
                )
            )
        page_token = body.get("nextPageToken")
        if not page_token:
            break
    return out[:MAX_MODELS_PER_PROVIDER]


async def discover_antigravity(
    target: ProviderTarget, client: httpx.AsyncClient
) -> list[dict[str, Any]]:
    del target, client
    return await asyncio.to_thread(list_antigravity_models, DISCOVERY_TIMEOUT_S)


async def discover_opencode_cli(
    target: ProviderTarget, client: httpx.AsyncClient
) -> list[dict[str, Any]]:
    del target, client
    return await asyncio.to_thread(list_opencode_cli_models, DISCOVERY_TIMEOUT_S)


async def discover_claude_cli(
    target: ProviderTarget, client: httpx.AsyncClient
) -> list[dict[str, Any]]:
    del target, client
    return await asyncio.to_thread(list_claude_cli_models, DISCOVERY_TIMEOUT_S)


async def discover_web_session(
    target: ProviderTarget, client: httpx.AsyncClient
) -> list[dict[str, Any]]:
    del client
    return await list_web_models(target.provider, timeout_s=DISCOVERY_TIMEOUT_S)


DISCOVERERS = {
    "ollama": discover_ollama,
    "openai_compat": discover_openai_compat,
    "anthropic": discover_anthropic,
    "google": discover_google,
    "antigravity": discover_antigravity,
    "opencode_cli": discover_opencode_cli,
    "claude_cli": discover_claude_cli,
    "web_session": discover_web_session,
}


async def discover_provider(
    target: ProviderTarget,
    *,
    client: httpx.AsyncClient | None = None,
    offline: bool = False,
) -> DiscoveryResult:
    """Query one provider. Never raises: an unusable provider is a reported one."""
    if offline and target.base_url and not is_local_endpoint(target.base_url):
        return DiscoveryResult(
            target.provider,
            target.protocol,
            ok=False,
            error="offline mode — remote check paused",
            reachable=False,
            auth_ok=None,
            latency_ms=None,
            offline_skipped=True,
        )
    if target.needs_key and not target.api_key:
        return DiscoveryResult(
            target.provider,
            target.protocol,
            ok=False,
            error="no API key configured for this provider",
            reachable=False,
            auth_ok=False,
        )
    # Discovery attaches the key to `/models` the same way a generation call does, so it is
    # held to the same rule; the refusal is reported, and nothing is requested.
    if target.api_key:
        problem = key_destination_problem(target.base_url)
        if problem is not None:
            return DiscoveryResult(target.provider, target.protocol, ok=False, error=problem, reachable=False)
    if not target.base_url:
        return DiscoveryResult(
            target.provider, target.protocol, ok=False, error="no base_url configured", reachable=False
        )
    if target.protocol == "ollama":
        # Invariant 5 (docs/00 §6.5): a local provider's base_url passes `validate_local_base_url` before every
        # request. The provider's constructor enforces it; discovery builds no provider, so it is asked here.
        try:
            validate_local_base_url(target.base_url)
        except ProviderError as exc:
            return DiscoveryResult(target.provider, target.protocol, ok=False, error=exc.message, reachable=False)
    discoverer = DISCOVERERS.get(target.protocol)
    if discoverer is None:
        return DiscoveryResult(
            target.provider, target.protocol, ok=False, error=f"unknown protocol {target.protocol!r}", reachable=False
        )

    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=DISCOVERY_TIMEOUT_S, trust_env=trusts_proxy_env(target.base_url)
        )
    started = time.monotonic()
    try:
        models = await asyncio.wait_for(
            discoverer(target, client), timeout=DISCOVERY_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        elapsed = int(round((time.monotonic() - started) * 1000))
        return DiscoveryResult(
            target.provider,
            target.protocol,
            ok=False,
            error=f"timed out after {DISCOVERY_TIMEOUT_S:.0f}s",
            reachable=False,
            auth_ok=None,
            latency_ms=elapsed,
        )
    except httpx.HTTPStatusError as exc:
        elapsed = int(round((time.monotonic() - started) * 1000))
        status = exc.response.status_code
        is_auth = status in (401, 403)
        hint = " (check the API key)" if is_auth else ""
        return DiscoveryResult(
            target.provider,
            target.protocol,
            ok=False,
            error=f"HTTP {status}{hint}",
            reachable=True,
            auth_ok=False if is_auth else None,
            latency_ms=elapsed,
        )
    except ProviderError as exc:
        elapsed = int(round((time.monotonic() - started) * 1000))
        is_auth = exc.status in (401, 403)
        return DiscoveryResult(
            target.provider,
            target.protocol,
            ok=False,
            error=exc.message,
            reachable=is_auth,
            auth_ok=False if is_auth else None,
            latency_ms=elapsed,
        )
    except Exception as exc:
        elapsed = int(round((time.monotonic() - started) * 1000))
        # An exception's text can carry the request it died on: httpx names the whole header value
        # when it refuses one, and a key saved with a trailing newline is exactly that. The key is
        # redacted as written and as a repr would spell it (`\n` for a newline), then by shape.
        key = target.api_key
        known = (key, key.strip(), key.encode("unicode_escape").decode("ascii"))
        return DiscoveryResult(
            target.provider,
            target.protocol,
            ok=False,
            error=redact_secrets(f"{type(exc).__name__}: {exc}", known),
            reachable=False,
            auth_ok=None,
            latency_ms=elapsed,
        )
    finally:
        if owns_client:
            await client.aclose()

    elapsed = int(round((time.monotonic() - started) * 1000))
    for m in models:
        m["provider"] = target.provider
        m["protocol"] = target.protocol
    return DiscoveryResult(
        target.provider,
        target.protocol,
        ok=True,
        models=models,
        reachable=True,
        auth_ok=True,
        latency_ms=elapsed,
    )


# ── target selection ────────────────────────────────────────────────────────


def _targets(registry: Any, keychain: Any) -> list[ProviderTarget]:
    """Which providers to ask, and with which credential.

    Union of:
      1. every provider assigned to an agent role (its configured endpoint/key),
      2. every builtin whose key resolves from the keychain or the environment,
         so a freshly added key surfaces models before any role uses it,
      3. every provider that needs no key (local servers).
    """
    by_provider: dict[str, ProviderTarget] = {}

    def add(target: ProviderTarget) -> None:
        existing = by_provider.get(target.provider)
        if existing is None:
            by_provider[target.provider] = target
            return
        # Prefer whichever candidate actually holds a credential/base_url —
        # and an endpoint a role actually configured beats the builtin default.
        # The first-wins rule used to let a role with no base_url (seeded laya)
        # pin the builtin endpoint while every later role's real endpoint was
        # dropped, so discovery polled a server the roles never talk to — and
        # the stale-model warning judged models against the wrong catalog.
        if not existing.api_key and target.api_key:
            existing.api_key = target.api_key
        if target.base_url and target.base_url != existing.base_url:
            # Both candidates here carry "agent:<role>" sources (every target in
            # the config loop does), so the discriminator is whether the
            # EXISTING base_url was role-set or fell back to the builtin default.
            existing_is_default = existing.base_url == BUILTIN_PROVIDERS.get(
                existing.provider, {}
            ).get("base_url")
            if existing_is_default or existing.base_url == "":
                existing.base_url = target.base_url
                existing.protocol = target.protocol
            else:
                pass  # existing endpoint is deliberate; keep it
        existing.sources.extend(s for s in target.sources if s not in existing.sources)

    try:
        configs = registry.list_configs()
    except Exception:
        configs = []

    for cfg in configs:
        builtin = BUILTIN_PROVIDERS.get(cfg.provider, {})
        # A non-null api_key_ref belongs to this config's CURRENT provider:
        # `SettingsService.set_config` nulls the ref whenever the patch switches
        # provider, so a stored ref was always saved under the provider this row
        # names now. Keep that single-writer invariant true rather than
        # re-checking it here — the keychain has no provider stamp on role refs,
        # so a consumer-side check could only guess.
        add(
            ProviderTarget(
                provider=cfg.provider,
                protocol=cfg.protocol,
                base_url=cfg.base_url or builtin.get("base_url", ""),
                api_key=keychain.get(cfg.api_key_ref) or keychain.get_provider_key(cfg.provider),
                # A built-in answers for itself. A custom slug is judged by its wire format,
                # the way `role_repair.target_needs_key` judges it: the Ollama protocol never
                # sends a key (and only accepts a loopback endpoint), anything else does.
                needs_key=bool(builtin.get("needs_key", cfg.protocol not in KEYLESS_PROTOCOLS)),
                sources=[f"agent:{cfg.role}"],
            )
        )
        # A fallback target must be discoverable too: the settings screen flags a
        # stale fallback with the same live-catalog rule as a primary, and a
        # fallback whose provider was never queried reports "no models", which
        # would dress "we never asked" up as "your model is gone". Custom
        # endpoints are discovered with their own base_url; builtins inherit the
        # catalog endpoint.
        fb_provider = (cfg.fallback_provider or "").strip()
        if fb_provider and fb_provider not in by_provider:
            fb_builtin = BUILTIN_PROVIDERS.get(fb_provider, {})
            add(
                ProviderTarget(
                    provider=fb_provider,
                    protocol=cfg.fallback_protocol or fb_builtin.get("protocol", "openai_compat"),
                    base_url=cfg.fallback_base_url or fb_builtin.get("base_url", ""),
                    api_key=keychain.get_provider_key(fb_provider),
                    needs_key=bool(
                        fb_builtin.get("needs_key", (cfg.fallback_protocol or "openai_compat") not in KEYLESS_PROTOCOLS)
                    ),
                    sources=[f"fallback:{cfg.role}"],
                )
            )

    for slug, meta in BUILTIN_PROVIDERS.items():
        if not meta.get("needs_key"):
            proto = meta["protocol"]
            if proto == "antigravity" and not find_agy_binary():
                continue
            if proto == "opencode_cli" and not find_opencode_binary():
                continue
            if proto == "claude_cli" and not find_claude_binary():
                continue
            if proto == "web_session" and not get_web_session_bridge().is_attached():
                continue
            add(
                ProviderTarget(
                    provider=slug,
                    protocol=proto,
                    base_url=meta["base_url"],
                    needs_key=False,
                    sources=["cli" if proto in CLI_PROTOCOLS else ("web" if proto == "web_session" else "local")],
                )
            )
            continue
        if keychain.has_provider_key(slug):
            add(
                ProviderTarget(
                    provider=slug,
                    protocol=meta["protocol"],
                    base_url=meta["base_url"],
                    api_key=keychain.get_provider_key(slug),
                    needs_key=True,
                    sources=["key"],
                )
            )

    return sorted(by_provider.values(), key=lambda t: t.provider)


# ── service ─────────────────────────────────────────────────────────────────


class ModelCatalogService:
    """Discovers once, serves many — with an explicit `refresh` escape hatch."""

    def __init__(
        self,
        registry: Any,
        keychain: Any,
        ttl_s: float = DEFAULT_TTL_S,
        transport: httpx.AsyncBaseTransport | None = None,
        is_offline: Callable[[], bool] | None = None,
    ):
        self._registry = registry
        self._keychain = keychain
        self._ttl_s = ttl_s
        self._transport = transport
        self._is_offline = is_offline
        self._cache: dict[str, Any] | None = None
        self._cached_at = 0.0
        self._generation = 0
        self._lock = asyncio.Lock()

    async def get(self, refresh: bool = False) -> dict[str, Any]:
        async with self._lock:
            fresh = self._cache is not None and (time.time() - self._cached_at) < self._ttl_s
            if fresh and not refresh:
                return {**self._cache, "cached": True}  # type: ignore[dict-item]

            gen = self._generation
            targets = _targets(self._registry, self._keychain)
            offline = bool(self._is_offline and self._is_offline())
            try:
                if self._transport is not None:
                    # A test's transport answers for everyone, so one client serves all the targets.
                    async with httpx.AsyncClient(
                        timeout=DISCOVERY_TIMEOUT_S, transport=self._transport
                    ) as client:
                        results = await asyncio.gather(
                            *(discover_provider(t, client=client, offline=offline) for t in targets)
                        )
                else:
                    # Each target builds its own client, because whether the environment's proxy may be
                    # used depends on where that target is (`trusts_proxy_env`).
                    results = await asyncio.gather(
                        *(discover_provider(t, offline=offline) for t in targets)
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                results = []

            models: list[dict[str, Any]] = []
            for result in results:
                models.extend(_sorted_models(result.models))

            payload = {
                "models": models,
                "providers": [r.to_payload() for r in sorted(results, key=lambda r: r.provider)],
                "fetched_at": time.time(),
                "cached": False,
            }
            if self._generation == gen:
                self._cache = payload
                self._cached_at = time.time()
            return payload

    def invalidate(self) -> None:
        self._generation += 1
        self._cache = None
        self._cached_at = 0.0


def _sorted_models(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest first when the provider dates its models, then by name.

    Providers add models on their own schedule; sorting by `created` is what
    puts a model released this morning at the top of the picker instead of
    wherever it happened to land in the API's alphabetical response.
    """
    dated = [m for m in models if m.get("created")]
    if not dated:
        return sorted(models, key=lambda m: m["id"])
    dated.sort(key=lambda m: (-float(m["created"]), m["id"]))
    undated = sorted((m for m in models if not m.get("created")), key=lambda m: m["id"])
    return dated + undated
