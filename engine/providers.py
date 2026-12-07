from __future__ import annotations

import asyncio
import contextlib
import contextvars
import ipaddress
import json
import math
import os
import random
import re
import tempfile
import weakref
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from collections.abc import AsyncIterator, Callable, Iterator
from urllib.parse import ParseResult, urlparse

import httpx

from engine import home
from engine.models import AgentConfig, BUILTIN_PROVIDERS, KEYLESS_PROTOCOLS, TOOL_CALL_THINKING_OFF, scrub_surrogates
from engine.toolcall import (
    ToolCall,
    ToolReply,
    ToolSpec,
    coerce_arguments,
    coerce_tool_reply,
    parse_anthropic_tool_calls,
    parse_openai_tool_calls,
    synth_call_id,
    to_anthropic_messages,
    to_google_contents,
    to_ollama_messages,
    to_openai_messages,
)


class ProviderError(Exception):
    # Which role was being called when this failed. Declared rather than left to the
    # assignment in `engine/executor.py`: without it the attribute exists only on
    # errors that happened to be routed through that one path, which is why readers
    # had to reach for `getattr(exc, "role", None)` to stay safe.
    role: str | None = None

    def __init__(self, code: str, message: str, *, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        # The HTTP status behind a `provider_http`, when there was one. Callers that ask "did the
        # server *reject this request*" (a field it does not know) need the number, not a substring
        # of `message`, which is now the provider's own words.
        self.status = status


# Failures that mean the target could not be used at all, and so may be retried on
# a fallback. The list is deliberately made of *provider* problems — no credential,
# an endpoint that refuses, an error status, a reply the contract cannot parse. A
# failure that is not here (a bug in our own code) stops the caller instead of
# silently running it somewhere else, because pointing an unknown failure at a
# second model is how a real defect gets buried under a retry.
#
# It lives here rather than in the executor because the conductor asks the same
# question from a layer that cannot import the executor, and two copies of "which
# codes may be retried" is one more list to drift. `engine/executor.py` re-exports
# it, so `from engine.executor import FALLBACK_TRIGGER_CODES` still resolves.
# The test `test_failed_call_still_closes_the_stream` covers the opposite branch —
# a code outside this set surfaces as a raised ProviderError — so re-adding a code
# that belongs here flips that test's condition and fails it loudly.
FALLBACK_TRIGGER_CODES = frozenset({
    "missing_api_key",
    "unknown_protocol",
    "invalid_base_url",
    "secrets_unwritable",
    "provider_http",
    "provider_unreachable",
    "provider_bad_response",
    "agent_output_invalid",
})


# Statuses a second attempt can change: the request timed out (408), the server was not ready for it
# (425), it is rationing (429), or it failed or was overloaded on its side (500, 502, 503, 504, and
# Anthropic's 529). 400/401/403/404/422 are absent on purpose — the same request gets the same
# answer, and repeating a rejected key is how an account gets locked.
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504, 529})
# The first attempt and two retries. A step that has waited through more than that is better reported
# than held: the fallback target, and the person watching the goal, are both waiting behind it.
MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 20.0
# A provider that says "come back in 15 minutes" is not one to sleep on inside a step.
RETRY_AFTER_CAP_S = 30.0
# Failures that happen before an answer exists, and so cost nothing to repeat. A *read timeout* is
# not here: the server may be halfway through generating, and a second request doubles the work.
_TRANSIENT_TRANSPORT = (
    httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadError,
)
_MAX_ERROR_BODY = 8192
_MAX_DETAIL = 300

# How many attempts a call may make. A context variable rather than a parameter on every provider
# method: `test_connection` is a liveness probe on a 15 s deadline and must report the first answer,
# and it reaches this module through `complete`, several calls away.
_attempts: contextvars.ContextVar[int] = contextvars.ContextVar("codify_provider_attempts", default=MAX_ATTEMPTS)


async def _sleep(seconds: float) -> None:
    """The backoff wait. A module-level name so a test can stand in for it and wait for nothing."""
    await asyncio.sleep(seconds)


def _jitter() -> float:
    """A factor in [0.5, 1.0): spread retries out so a burst of failed calls does not come back together."""
    return random.SystemRandom().uniform(0.5, 1.0)


def _backoff(attempt: int) -> float:
    return min(BACKOFF_CAP_S, BACKOFF_BASE_S * (1 << (attempt - 1))) * _jitter()


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds a `Retry-After` header asks for, or None when it says nothing usable.

    The header is either a number of seconds or an HTTP date. Anything else — empty, negative, not a
    finite number — is treated as absent, so a garbled header falls back to ordinary backoff.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return float(max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds()))
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


# Shapes that are credentials however they got into a body: a provider that echoes "Incorrect API key
# provided: sk-..." would otherwise carry the key into an error, a trace event and the UI.
_KEY_TOKEN = re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{8,}|AIza[0-9A-Za-z_\-]{20,})")
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s\"',;]+")
_NAMED_SECRET = re.compile(
    r"(?i)\b(x-api-key|x-goog-api-key|api[_-]?key|access[_-]?token|secret)\b(\s*[:=]\s*)[^\s\"',;]+"
)


def redact_secrets(text: str, known: tuple[str, ...] = ()) -> str:
    """`text` with anything credential-shaped, and every exact `known` secret, removed."""
    for secret in known:
        if len(secret) >= 6:
            text = text.replace(secret, "[redacted]")
    text = _BEARER.sub("Bearer [redacted]", text)
    text = _NAMED_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)
    return _KEY_TOKEN.sub("[redacted]", text)


def error_detail(body: str, known: tuple[str, ...] = ()) -> str:
    """The provider's own reason out of an error body: one bounded line, credentials removed.

    Anthropic, OpenAI and Google put it at `error.message`, Ollama's `error` is the string itself,
    and a proxy in front of any of them answers plain text. All of them are read; the first that
    is there wins, and the raw text is the fallback.
    """
    text = (body or "").strip()
    if not text:
        return ""
    reason = text
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict):
        error = parsed.get("error")
        candidates = (
            error.get("message") if isinstance(error, dict) else error,
            parsed.get("message"),
            parsed.get("detail"),
        )
        found = next((c for c in candidates if isinstance(c, str) and c.strip()), None)
        if found is not None:
            reason = found
    reason = " ".join(redact_secrets(reason, known).split())
    return reason if len(reason) <= _MAX_DETAIL else reason[: _MAX_DETAIL - 1] + "\u2026"


def _known_secrets(kwargs: dict[str, Any]) -> tuple[str, ...]:
    """The credentials this request carries, so an echo of one can be found by value."""
    found: list[str] = []
    headers = kwargs.get("headers") or {}
    for name, value in headers.items():
        if name.lower() in ("authorization", "x-api-key", "x-goog-api-key") and isinstance(value, str):
            found.append(value.removeprefix("Bearer ").strip())
    return tuple(found)


def _healed_body(kwargs: dict[str, Any]) -> dict[str, Any]:
    """`kwargs` with the JSON body's lone surrogates replaced by U+FFFD, and the same dict when there are none.

    httpx encodes `json=` as UTF-8, and a lone surrogate cannot be: it raised a bare `UnicodeEncodeError`, a
    `ValueError` that is neither an `httpx.HTTPError` nor a `ProviderError`, so it skipped the fallback rules and
    reached the goal as `agent_output_invalid`, `replay_failed` or `internal_error`. A request is prose to a model,
    so the text is healed (docs/04 section 6) here, in the two functions every completion body passes through,
    whatever put the surrogate there: a model's reply echoed back, a stored row, a tool result.
    """
    body = kwargs.get("json")
    if body is None:
        return kwargs
    try:
        healed = scrub_surrogates(body)
    except RecursionError:
        # The walk needs a Python frame per level and `json.dumps` (httpx's encoder) copes with deeper: a tool call whose
        # arguments `json.loads` accepted near the stack's limit is echoed back into the next request, and the bare
        # `RuntimeError` skipped every rule above. It is not in FALLBACK_TRIGGER_CODES on purpose: a second provider is
        # sent the same conversation, so it would fail the same way.
        raise ProviderError("request_unsendable", "the request is nested too deeply to send") from None
    return kwargs if healed is body else {**kwargs, "json": healed}


def _unreachable(label: str, exc: httpx.HTTPError, attempt: int, known: tuple[str, ...]) -> ProviderError:
    tried = f" (after {attempt} attempts)" if attempt > 1 else ""
    return ProviderError(
        "provider_unreachable",
        redact_secrets(f"{label} unreachable: {type(exc).__name__}: {exc}", known) + tried,
    )


def _interrupted(label: str, text: str, exc: httpx.HTTPError) -> ProviderError:
    """A stream that failed after it began. Not retried: the caller has already shown `text`."""
    return ProviderError(
        "provider_unreachable",
        redact_secrets(
            f"{label} stream interrupted after {len(text)} characters: {type(exc).__name__}: {exc}"
        ),
    )


def _refusal(
    label: str, response: httpx.Response, body: str, attempt: int, limit: int, known: tuple[str, ...],
) -> tuple[ProviderError, float | None]:
    """The error for an error status, and how long to wait before asking again (None: do not)."""
    status = response.status_code
    detail = error_detail(body, known)
    message = f"{label} {status}" + (f": {detail}" if detail else "")
    if status in RETRYABLE_STATUS and limit > 1:
        if attempt >= limit:
            message += f" (after {attempt} attempts)"
        else:
            asked = parse_retry_after(response.headers.get("retry-after"))
            if asked is None:
                return ProviderError("provider_http", message, status=status), _backoff(attempt)
            if asked <= RETRY_AFTER_CAP_S:
                return ProviderError("provider_http", message, status=status), asked
            message += f" (the provider asked for {asked:g} s; not waiting that long)"
    return ProviderError("provider_http", message, status=status), None


async def post_json(
    client: httpx.AsyncClient, url: str, *, label: str, **kwargs: Any
) -> Any:
    """POST, check the status, and decode — reporting every failure as ours.

    A refused connection, a DNS failure, or a timeout used to escape as a raw
    httpx exception and reached the goal as `internal_error` — a code that says
    "Codify is broken" about a provider that is merely unreachable. `json()`
    failing (a proxy's HTML error page) had the same problem. Both are named
    here, because the fallback path has to tell "this endpoint is down" from "our
    code is broken": only the first is worth trying somewhere else.

    A transient failure — a 429, a 5xx, a connection refused or reset before any
    answer — is asked again, up to `MAX_ATTEMPTS` times with backoff and the
    provider's `Retry-After` honoured; and the error for a status that stays
    carries the provider's own message, not just its number.
    """
    response = await _post_until_answered(client, url, label=label, **kwargs)
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderError(
            "provider_bad_response",
            f"{label} answered with a body that is not JSON (HTTP {response.status_code})",
        ) from exc


async def post_bytes(
    client: httpx.AsyncClient, url: str, *, label: str, **kwargs: Any
) -> bytes:
    """POST for a binary reply — speech audio — with `post_json`'s retries and error reporting.

    The failures are the same ones `post_json` names (unreachable, refused, rate-limited) and are
    reported the same way, with any credential the request carried redacted from the message; only
    the success is different, because a voice is not JSON.
    """
    response = await _post_until_answered(client, url, label=label, **kwargs)
    return response.content


async def _post_until_answered(
    client: httpx.AsyncClient, url: str, *, label: str, **kwargs: Any
) -> httpx.Response:
    """The retry loop `post_json` and `post_bytes` share: a successful response, or a `ProviderError`."""
    limit = _attempts.get()
    kwargs = _healed_body(kwargs)
    known = _known_secrets(kwargs)
    attempt = 0
    while True:
        attempt += 1
        try:
            response = await client.post(url, **kwargs)
        except httpx.HTTPError as exc:
            if isinstance(exc, _TRANSIENT_TRANSPORT) and attempt < limit:
                await _sleep(_backoff(attempt))
                continue
            raise _unreachable(label, exc, attempt, known) from exc
        if response.status_code < 400:
            return response
        error, wait = _refusal(label, response, response.text[:_MAX_ERROR_BODY], attempt, limit, known)
        if wait is None:
            raise error
        await _sleep(wait)


@contextlib.asynccontextmanager
async def open_stream(
    client: httpx.AsyncClient, url: str, *, label: str, **kwargs: Any
) -> AsyncIterator[httpx.Response]:
    """POST for a streamed reply, with `post_json`'s retries — up to the first byte, and no further.

    Once the response is open and its body is being read, the deltas are already on someone's
    screen; asking again would show the reply twice and pay for it twice. A failure after that
    point is the caller's to report as an interruption. Before it — the connection refused, a 429,
    a 503 — nothing has been delivered and repeating the request is safe.
    """
    limit = _attempts.get()
    kwargs = _healed_body(kwargs)
    known = _known_secrets(kwargs)
    attempt = 0
    while True:
        attempt += 1
        try:
            response = await client.send(client.build_request("POST", url, **kwargs), stream=True)
        except httpx.HTTPError as exc:
            if isinstance(exc, _TRANSIENT_TRANSPORT) and attempt < limit:
                await _sleep(_backoff(attempt))
                continue
            raise _unreachable(label, exc, attempt, known) from exc
        if response.status_code < 400:
            break
        try:
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) >= _MAX_ERROR_BODY:
                    break
        except httpx.HTTPError:
            body = b""
        finally:
            await response.aclose()
        error, wait = _refusal(label, response, body.decode("utf-8", "replace"), attempt, limit, known)
        if wait is None:
            raise error
        await _sleep(wait)
    try:
        yield response
    finally:
        await response.aclose()


def refused_the_request(exc: ProviderError) -> bool:
    """True when the server *rejected this request* (a 4xx that repeating cannot change).

    That is the case the OpenAI-compatible fallbacks are for — a server that does not know
    `response_format` or `stream`. A 429 or a 5xx is not the request's fault and has already had
    its retries; sending the same call again in another shape would only multiply them.
    """
    return exc.code == "provider_http" and exc.status is not None and 400 <= exc.status < 500 \
        and exc.status not in RETRYABLE_STATUS


# The liveness-probe deadline, from `01` §3: max_tokens=8, prompt `ping`, 15s.
# Deliberately far below the generation clients' timeouts — a probe that hangs
# for minutes is the settings screen hanging, not a test.
TEST_CONNECTION_TIMEOUT_S = 15


def normalize_usage(provider: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Pull the token-usage block out of a provider response, normalized.

    Every provider names these fields differently and most code just drops
    them — which is why nobody can answer "what did this goal cost in
    tokens". Returns None when the response carries no usage at all (some
    local servers do not).

    `cache_read_tokens` and `cache_write_tokens` are how much of the prompt the
    provider served from, or wrote to, a prompt cache. They are always present,
    zero when the provider reports nothing, so the audit can say "zero" and
    "not offered" the same way. They are part of `input_tokens`, never extra:
    a cached call must not read as cheaper than the same call without a cache
    (`engine/usage_audit.py` reports the reads as a signal, never a saving).
    """
    # Runtime guard: normalize_usage is called with parsed JSON, and the
    # isinstance keeps a malformed payload from crashing the recorder.
    if not isinstance(data, dict):
        return None  # type: ignore[unreachable]
    if provider == "anthropic":
        raw_u = data.get("usage")
        u = raw_u if isinstance(raw_u, dict) else {}
        # Anthropic's `input_tokens` EXCLUDES both cache counts, so they are
        # added here; OpenAI's `prompt_tokens` already includes its cached ones.
        return _mk_usage(
            u.get("input_tokens"), u.get("output_tokens"),
            u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens"),
            cache_in_input=True,
        )
    if provider == "openai_compat":
        raw_u = data.get("usage")
        u = raw_u if isinstance(raw_u, dict) else {}
        details = u.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else 0
        return _mk_usage(u.get("prompt_tokens"), u.get("completion_tokens"), cached)
    if provider == "google":
        raw_u = data.get("usageMetadata")
        u = raw_u if isinstance(raw_u, dict) else {}
        return _mk_usage(u.get("promptTokenCount"), u.get("candidatesTokenCount"))
    if provider == "ollama":
        return _mk_usage(data.get("prompt_eval_count"), data.get("eval_count"))
    if provider in ("antigravity", "opencode_cli"):
        raw_u = data.get("usage")
        u = raw_u if isinstance(raw_u, dict) else {}
        return _mk_usage(
            u.get("input_tokens"),
            u.get("output_tokens"),
            u.get("cache_read_tokens"),
            u.get("cache_write_tokens"),
        )
    if provider == "claude_cli":
        raw_u = data.get("usage")
        u = raw_u if isinstance(raw_u, dict) else {}
        return _mk_usage(
            u.get("input_tokens"),
            u.get("output_tokens"),
            u.get("cache_read_input_tokens"),
            u.get("cache_creation_input_tokens"),
        )
    return None


def _as_str(value: Any) -> str:
    """Coerce `value` to `str` only when it already is one, else `""`."""
    return value if isinstance(value, str) else ""


_REAL_ASYNC_CLIENT = httpx.AsyncClient


class _PooledClient:
    __slots__ = ("client", "in_use", "evicted")

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.in_use = 0
        self.evicted = False


_CLIENT_POOL: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str, float, bool], _PooledClient]
] = weakref.WeakKeyDictionary()
_CLIENT_POOL_MAX = 32


@contextlib.asynccontextmanager
async def _http_client(base_url: str, *, timeout: float) -> AsyncIterator[httpx.AsyncClient]:
    """Yield a pooled `httpx.AsyncClient` for `(base_url, timeout)` on the current event loop.

    When a test monkeypatches `httpx.AsyncClient`, fall back to a fresh context-managed
    instance so per-test `MockTransport` patches work unchanged.

    Evicted clients are only closed once their active refcount reaches zero so concurrent
    in-flight requests are never aborted mid-stream.
    """
    trust_env = trusts_proxy_env(base_url)
    if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
        async with httpx.AsyncClient(timeout=timeout, trust_env=trust_env) as client:
            yield client
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        async with httpx.AsyncClient(timeout=timeout, trust_env=trust_env) as client:
            yield client
        return
    per_loop = _CLIENT_POOL.get(loop)
    if per_loop is None:
        per_loop = {}
        _CLIENT_POOL[loop] = per_loop
    key = (base_url, float(timeout), trust_env)
    entry = per_loop.get(key)
    if entry is None or entry.client.is_closed:
        if len(per_loop) >= _CLIENT_POOL_MAX and key not in per_loop:
            oldest_key = next(iter(per_loop))
            old_entry = per_loop.pop(oldest_key)
            old_entry.evicted = True
            if old_entry.in_use == 0 and not old_entry.client.is_closed:
                with contextlib.suppress(Exception):
                    await old_entry.client.aclose()
        entry = _PooledClient(httpx.AsyncClient(timeout=timeout, trust_env=trust_env))
        per_loop[key] = entry
    entry.in_use += 1
    try:
        yield entry.client
    finally:
        entry.in_use -= 1
        if entry.evicted and entry.in_use == 0 and not entry.client.is_closed:
            with contextlib.suppress(Exception):
                await entry.client.aclose()


async def close_http_clients() -> None:
    """Close all pooled HTTP clients on the current event loop (invoked on shutdown)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    per_loop = _CLIENT_POOL.pop(loop, None)
    if not per_loop:
        return
    for entry in list(per_loop.values()):
        entry.evicted = True
        if entry.in_use == 0 and not entry.client.is_closed:
            with contextlib.suppress(Exception):
                await entry.client.aclose()


def _count(value: Any) -> int:
    """A cache count from a response, 0 for anything that is not a plain non-negative integer."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _mk_usage(
    inp: Any, out: Any, cache_read: Any = 0, cache_write: Any = 0, *, cache_in_input: bool = False,
) -> dict[str, Any] | None:
    """One usage block, normalized. `cache_in_input` says the provider's input count leaves cache tokens out."""
    try:
        i = int(inp) if inp is not None else 0
        o = int(out) if out is not None else 0
    except (TypeError, ValueError):
        return None
    read, write = _count(cache_read), _count(cache_write)
    if cache_in_input:
        i += read + write
    if i <= 0 and o <= 0:
        return None
    return {
        "input_tokens": i,
        "output_tokens": o,
        "total_tokens": i + o,
        "cache_read_tokens": read,
        "cache_write_tokens": write,
    }


def _is_loopback_host(host: str) -> bool:
    """Loopback is decided by parsing the address, never by its spelling.

    A prefix test on "127." also accepts the hostname `127.evil.example`, which resolves
    wherever its owner points it. `ip_address` accepts only a literal, so a name that merely
    starts with digits is not loopback.
    """
    host = host.lower().strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _parse_base_url(url: str) -> ParseResult | None:
    """A URL's parts, or None when the text is not one this module can read.

    `urlparse` itself raises on an unmatched bracket (`http://[::1`), and its
    `hostname`/`port` properties raise on that and on an out-of-range port. Those
    are user input in every settings body, so every caller here needs the same
    total answer rather than a `ValueError` that becomes a 500. Both properties
    are touched here, where the catch is, so no caller can reach them unprepared.
    """
    try:
        parsed = urlparse(url or "")
        _ = parsed.hostname, parsed.port
    except ValueError:
        return None
    return parsed


def is_local_endpoint(base_url: str) -> bool:
    """True when `base_url` is a server on this machine or this network: loopback, or a private/link-local address.

    This is what decides who gets a role's `temperature`: the local model does, hosted models do not (Claude Opus 4.7
    and later and the Sonnet 5 line refuse it with a 400, and OpenAI's reasoning models only take their default).
    Decided by parsing the address, like `_is_loopback_host`; a hostname that is not a literal address is not
    assumed local, because nothing here can tell where it points.
    """
    parsed = _parse_base_url(base_url)
    if parsed is None:
        return False
    host = (parsed.hostname or "").lower().strip("[]")
    if _is_loopback_host(host):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_link_local


def validate_local_base_url(url: str) -> None:
    parsed = _parse_base_url(url)
    if parsed is None or not _is_loopback_host(parsed.hostname or ""):
        raise ProviderError("invalid_base_url", "Local provider base_url must point at localhost")
    if parsed.scheme != "http":
        raise ProviderError("invalid_base_url", "Local provider must use http (loopback only)")


def trusts_proxy_env(base_url: str) -> bool:
    """Whether a client for `base_url` may read `HTTP_PROXY` and friends from the environment.

    An httpx client does by default, and a proxy set without a `NO_PROXY` entry for loopback would be
    handed the prompt, the source and any key meant for a local model. A loopback address is asked
    directly; a remote provider still goes through the proxy, which a corporate network may require.
    A client given its own transport (a test's) ignores the proxy either way.
    """
    parsed = _parse_base_url(base_url)
    if parsed is None:
        return True
    return not _is_loopback_host(parsed.hostname or "")


def streaming_body(payload: dict[str, Any], base_url: str) -> dict[str, Any]:
    """The request body for a streamed OpenAI-compatible completion.

    OpenAI answers a stream with `usage: null` unless the request says `stream_options.include_usage`, so every
    streamed role call booked no tokens there, and the statistics and the usage audit under-reported it. A
    local server is left alone: one that does not know the option may answer 400, and the caller then falls
    back to a blocking request that no longer streams.
    """
    body = {**payload, "stream": True}
    parsed = _parse_base_url(base_url)
    host = (parsed.hostname or "") if parsed is not None else ""
    if host and not _is_loopback_host(host):
        body["stream_options"] = {"include_usage": True}
    return body


def key_destination_problem(base_url: str) -> str | None:
    """Why a stored API key must not be sent to `base_url`, or None when it may be.

    A key goes to an `https` endpoint, or to a loopback one (a local server has no wire to
    read), and nowhere else. `validate_local_base_url` guards the `ollama` protocol only, so
    without this a keyed provider could be pointed at `http://10.0.0.5:8080` by picking any
    other protocol, and every request would carry the key in the clear to whoever listened
    there. The message names the host, never the URL: a base URL can carry userinfo.
    """
    parsed = _parse_base_url(base_url)
    if parsed is None:
        return "That address is not a valid http(s) endpoint, so a stored API key will not be sent to it."
    host = parsed.hostname or ""
    port = parsed.port
    if parsed.scheme not in ("http", "https") or not host:
        # Named by scheme and host, like every other refusal here: the address itself can carry a password in its
        # userinfo, and this sentence is shown to a person and stored in a 400's body.
        shown = f"{parsed.scheme}://{host}" if parsed.scheme and host else "That address"
        return f"{shown} is not an http(s) endpoint, so a stored API key will not be sent to it."
    if parsed.scheme == "https" or _is_loopback_host(host):
        return None
    where = f"{host}:{port}" if port else host
    return (
        f"An API key is never sent to {where} over plain http, where anyone on the network path "
        "could read it. Use an https endpoint or a loopback address, or remove the key for this "
        "provider (a server that needs no key can stay on plain http)."
    )


def require_safe_key_destination(api_key: str | None, base_url: str) -> None:
    """Refuse to hold a credential for a destination that must not receive it."""
    if not api_key:
        return
    problem = key_destination_problem(base_url)
    if problem is not None:
        raise ProviderError("invalid_base_url", problem)


class BaseProvider(ABC):
    # Optional callback: providers that receive token usage in their responses
    # invoke it with a normalized dict {input_tokens, output_tokens,
    # total_tokens, cache_read_tokens, cache_write_tokens} after each
    # successful call. The orchestrator attaches a recorder; anything else
    # (health probes, settings tests) leaves it None.
    usage_sink: Callable[[dict[str, Any]], None] | None = None
    # Optional callback for streamed replies: invoked with the full text
    # accumulated so far, whenever the server yields more. The orchestrator
    # throttles it into chat-visible snapshots; leaving it None (health
    # probes, settings tests) keeps the plain blocking behavior.
    on_delta: Callable[[str], None] | None = None

    @abstractmethod
    async def complete(
        self, system_prompt: str, user_prompt: str, model: str,
        temperature: float, max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None,
        json_schema: dict[str, Any] | None = None, thinking_effort: str | None = None,
    ) -> str: ...
    # `num_ctx` is Ollama's per-request context window and `keep_alive` is how
    # long it holds the model afterwards. Both are keyword-only with a default on
    # every provider so the callers can pass them uniformly; only Ollama consumes
    # either (see there), because OpenAI-style APIs size the window server-side
    # and have no resident process to keep alive.
    #
    # `json_schema` is the role reply's shape (`engine.replies.REPLY_SCHEMAS`), and it follows the same rule:
    # accepted by every adapter, read by the one protocol with a field for it (OpenAI-compatible, where the
    # server has to advertise `json_schema` for the rung to be used). A provider that cannot express a schema
    # must still accept the keyword — an adapter that raised `TypeError` here would take every role down on
    # the other protocols, which is exactly the mistake `num_ctx` once made.

    @property
    def supports_tools(self) -> bool:
        """Whether this provider can be given a tool list.

        False on the base class, and the base `complete_with_tools` refuses.
        A caller asks this *first* rather than catching the refusal, because a
        turn that cannot use tools must degrade to a plain answer rather than
        fail — see `engine/conductor.py`.
        """
        return False

    async def complete_with_tools(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        model: str,
        temperature: float,
        max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None, cache_prefix: bool = False,
        thinking_effort: str | None = None,
    ) -> ToolReply:
        """One turn of a tool-calling conversation. Overridden per protocol.

        `num_ctx` and `keep_alive` are keyword-only with a default on **every** provider, as they are on
        `complete`: the conductor passes both on every call, and only Ollama consumes either. `cache_prefix`
        travels on every call too, and only Anthropic reads it — the one protocol here with a field that marks
        a prompt-cacheable block; the others either cache on their own or have no such field. A provider that
        omitted one of these raised `TypeError` on its first call, which is how the conductor came to work on
        Ollama and nowhere else (`tests/test_providers_take_what_the_conductor_passes.py`).

        Deliberately a *separate* method from `complete` rather than an extra
        keyword on it. `complete`'s signature is the contract every role and
        every test double in this codebase is written against, and widening it
        would put a `tools` parameter on a path whose whole design is "no
        tools" — the eight roles are told to reply with JSON because they have
        no other way to act.
        """
        raise ProviderError(
            "tools_unsupported",
            f"{type(self).__name__} cannot call tools",
        )

    @staticmethod
    async def _stream_lines(response: httpx.Response) -> AsyncIterator[str]:
        """Yield decoded SSE data payloads from a streaming response body.

        Every OpenAI-descended dialect (OpenAI-compat, Google's alt=sse,
        Anthropic) frames chunks as `data: {json}` lines separated by blank
        lines; `[DONE]` closes the OpenAI-style streams. Shared so each
        provider only owns its own payload unwrapping. (Ollama speaks raw
        NDJSON instead and parses its body directly.)
        """
        async for line in response.aiter_lines():
            line = (line or "").strip()
            if not line.startswith("data:"):
                continue
            chunk = line[len("data:"):].strip()
            if chunk and chunk != "[DONE]":
                yield chunk

    def _report_usage(self, provider: str, data: dict[str, Any]) -> None:
        """Hand the response's token usage to the sink, when one is attached.

        Best-effort by design: accounting must never be able to fail a call —
        a sink raising, or a response shaped unexpectedly, is swallowed here
        and the completion already succeeded.
        """
        sink = getattr(self, "usage_sink", None)
        if sink is None:
            return
        try:
            usage = normalize_usage(provider, data)
            if usage:
                sink(usage)
        except Exception:
            pass

    async def test_connection(self, model: str) -> tuple[bool, str]:
        """One tiny completion, on a deadline: this is a liveness probe, not a
        generation run.

        The probe rides the provider's own `complete`, whose HTTP client is
        sized for real replies (120s here, 180s for a local Ollama loading a
        model from disk). Left unbounded it inherited that budget, and a hung
        endpoint held the settings screen for minutes before reporting what the
        user only needed to know after 15: the provider is not answering.
        `asyncio.wait_for` draws the documented line and reports the timeout in
        the same shape as any other failure, so the button always comes back.
        """
        # One attempt: the button reports the first answer. A 429 is an answer — the endpoint is there
        # and it heard the key — and retrying it inside a 15 s deadline would only turn "rate limited"
        # into "no answer within 15s".
        once = _attempts.set(1)
        try:
            await asyncio.wait_for(
                self.complete("ping", "ping", model, 0.0, 8), timeout=TEST_CONNECTION_TIMEOUT_S
            )
            return True, "ok"
        except asyncio.TimeoutError:
            return False, f"no answer within {TEST_CONNECTION_TIMEOUT_S}s"
        except ProviderError as exc:
            return False, exc.message
        except Exception as exc:
            return False, redact_secrets(str(exc))
        finally:
            _attempts.reset(once)


# The one Messages API version both calls name. It accepts `2023-06-01` and `2023-01-01` and nothing else
# (platform.claude.com/docs/en/api/versioning); the tool-calling call once sent `2023-11-01`, which does not exist.
ANTHROPIC_API_VERSION = "2023-06-01"


class AnthropicProvider(BaseProvider):
    """Claude over the Messages API.

    **No `temperature` is sent.** A role's temperature is a setting for the local model; Claude Opus 4.7 and later,
    Fable 5 and the Sonnet 5 line answer a request that carries one with a 400, and every role has one (0.0 to 0.4),
    so while it was sent no role could run on a current Claude model. The keyword stays in the signature because
    `BaseProvider.complete` is the contract every role calls through, and is ignored here the way `num_ctx` is by
    every protocol but Ollama's.
    """

    def __init__(self, api_key: str, base_url: str):
        if not api_key:
            raise ProviderError("missing_api_key", "Anthropic API key is not set")
        require_safe_key_destination(api_key, base_url)
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        # Whether this endpoint still accepts `cache_control`. It starts true and a refusal turns it off for the
        # rest of the provider's life, so a proxy or a model without prompt caching answers without the mark and
        # does not pay a rejected request on every call (the flag `_json_mode` keeps for `response_format`).
        self._prompt_cache = True

    async def _messages(self, body: dict[str, Any]) -> Any:
        """POST /v1/messages: the one way both calls reach the API, so they cannot name different versions."""
        async with _http_client(self._base_url, timeout=120) as client:
            return await post_json(
                client,
                f"{self._base_url}/v1/messages",
                label="anthropic",
                headers={
                    "x-api-key": self._api_key,
                    "anthropic-version": ANTHROPIC_API_VERSION,
                    "content-type": "application/json",
                },
                json=body,
            )

    async def complete(
        self, system_prompt: str, user_prompt: str, model: str,
        temperature: float, max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None,
        json_schema: dict[str, Any] | None = None, thinking_effort: str | None = None,
        json_mode: bool = True,
    ) -> str:
        # `json_schema` is accepted and not sent: this protocol has no field for a reply schema here, and an
        # adapter that refused the keyword would fail every role before its first request. The system prompt
        # still asks for one JSON object, and `engine.replies` still reads it the same way.
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        budget = _thinking_budget(thinking_effort, max_tokens)
        if budget is not None and budget >= 1024:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
        data = await self._messages(body)
        if not isinstance(data, dict):
            data = {}
        self._report_usage("anthropic", data)
        raw_content = data.get("content")
        blocks = [b for b in raw_content if isinstance(b, dict)] if isinstance(raw_content, list) else []
        return "".join(
            _as_str(b.get("text")) for b in blocks if b.get("type") == "text"
        )

    @property
    def supports_tools(self) -> bool:
        return True

    async def complete_with_tools(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        model: str,
        temperature: float,
        max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None, cache_prefix: bool = False,
        thinking_effort: str | None = None,
    ) -> ToolReply:
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system_prompt,
            "tools": [t.to_anthropic() for t in tools],
            "messages": to_anthropic_messages(messages),
        }
        budget = _thinking_budget(thinking_effort, max_tokens)
        if budget is not None and budget >= 1024:
            # The same rule `complete` holds; the blocks it produces are kept on the reply below, because a turn
            # that continues after a tool result must send them back unchanged (`ToolReply.reasoning`).
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
        if cache_prefix and self._prompt_cache:
            # The conductor re-sends this one system prompt on every call of a turn, which is the one prefix whose
            # cache write is read back. ONLY the system block is marked: the tool schemas and the transcript are
            # not a stable prefix, and a one-shot role call never asks for this (its `complete` body is unmarked).
            body["system"] = [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}]
        try:
            data = await self._messages(body)
        except ProviderError as exc:
            if not (cache_prefix and self._prompt_cache and refused_the_request(exc)):
                raise
            # The API refused the mark. Drop it for this endpoint and retry once, exactly as a rejected
            # `response_format` does; the model or a proxy in front of it may predate prompt caching.
            self._prompt_cache = False
            body["system"] = system_prompt
            data = await self._messages(body)
        if not isinstance(data, dict):
            data = {}
        self._report_usage("anthropic", data)
        raw_content = data.get("content")
        blocks = [b for b in raw_content if isinstance(b, dict)] if isinstance(raw_content, list) else []
        text = "".join(_as_str(b.get("text")) for b in blocks if b.get("type") == "text")
        by_name = {t.name: t for t in tools}
        calls = [
            ToolCall(c.id, c.name, coerce_arguments(by_name.get(c.name), c.arguments))
            for c in parse_anthropic_tool_calls(blocks)
        ]
        reply = coerce_tool_reply(text, calls, tools)
        reply.reasoning = [dict(b) for b in blocks if b.get("type") in ("thinking", "redacted_thinking")]
        if reply.text and self.on_delta is not None:
            try:
                self.on_delta(reply.text)
            except Exception:
                pass
        return reply


def _response_format(capability: str | None, schema: dict[str, Any] | None) -> dict[str, Any] | None:
    """The `response_format` for one model, or None when it advertises no rung.

    A schema-capable model is sent the actual role schema when the caller has one; a caller with no schema
    (a health probe, a test connection) asks only for an object, which is a rung the model also advertises.
    An object-only model is never sent a schema: it would 400, and the fallback would spend a request learning
    what `/models` already said.
    """
    if capability == "schema" and schema is not None:
        return {
            "type": "json_schema",
            "json_schema": {"name": "codify_role_reply", "schema": schema, "strict": True},
        }
    if capability in ("schema", "object"):
        return {"type": "json_object"}
    return None


# The budgets an effort level means on a protocol that takes tokens rather than a name. One table so
# Anthropic and Gemini cannot disagree about what "medium" is. Low is the smallest budget Claude accepts.
_THINKING_BUDGETS = {"low": 1024, "medium": 4096, "high": 8192}


def thinking_headroom(effort: str | None) -> int:
    """Tokens a caller adds to a call's `max_tokens` so thinking gets its whole budget at this level.

    `_thinking_budget` clamps the budget to half the cap, which is right for a role that sized its cap for its
    answer. The conductor's calls are capped at 2048, so every level would have been clamped to the same 1024 and
    "high" would think exactly as much as "low". Twice the level's budget on top keeps the full budget and leaves the
    answer the room it had. 0 when thinking is off, so the call is the one it always was.
    """
    return 2 * _THINKING_BUDGETS[effort] if effort in _THINKING_BUDGETS else 0


def _thinking_budget(effort: str | None, max_tokens: int) -> int | None:
    """The thinking budget for one effort level, clamped under the reply's own cap.

    Anthropic refuses a request whose `budget_tokens` is not below `max_tokens`, so a role with a
    small output cap gets a smaller budget rather than a 400. Below its 1024-token minimum the
    setting is left out: a budget the API will not accept is not a setting, and the caller still
    gets an answer instead of a failure caused by a field the model did not need.
    """
    if effort is None or effort not in _THINKING_BUDGETS:
        return None
    # Half the reply's cap, not the cap itself: thinking and the answer share `max_tokens`, and a
    # budget at the cap leaves no room for the JSON the role exists to produce.
    return min(_THINKING_BUDGETS[effort], max_tokens // 2)


def _google_thinking(effort: str | None, max_tokens: int) -> dict[str, Any]:
    """Gemini's `thinkingConfig` for one effort level, or nothing: the one rule `complete` and tool calls share."""
    if effort is None or effort not in _THINKING_BUDGETS or max_tokens < 1024:
        return {}
    budget = min(_THINKING_BUDGETS[effort], max_tokens // 2)
    return {"thinkingConfig": {"thinkingBudget": budget}} if budget > 0 else {}


def _tool_call_thinking(provider_name: str) -> dict[str, Any]:
    """The thinking toggle this provider's tool calls need, or an empty payload.

    DeepSeek's thinking mode requires the `reasoning_content` of every earlier assistant turn to be
    passed back whenever a request carries `tools`; the conductor's neutral transcript has no slot
    for it, and omitting it is a 400. Tool calls therefore ask for thinking off (docs/01 §5.0). This
    reads the provider slug rather than its model name: a model reached through another provider is
    not covered by that provider's guarantee. Roles' own `complete` calls never come through here, so
    planning and review keep thinking on.
    """
    if provider_name in TOOL_CALL_THINKING_OFF:
        return {"thinking": {"type": "disabled"}}
    return {}


class OpenAICompatProvider(BaseProvider):
    # Bounded class-level cache of discovered structured-output capabilities per base_url
    # (`{base_url: {model: capability}}`) and per `(base_url, model)` so rebuilding
    # provider instances per role call does not re-probe `/v1/models` or forget downgrades.
    _JSON_CAPABILITIES_CACHE: dict[Any, Any] = {}
    _JSON_CAPABILITIES_MAX = 128

    def __init__(self, api_key: str | None, base_url: str, provider_name: str | None = None):
        require_safe_key_destination(api_key, base_url)
        # The catalog slug this provider was built for, used only for the few wire fields a vendor
        # needs (currently DeepSeek's thinking toggle). A custom endpoint has no slug and gets none.
        self._provider_name = provider_name or ""
        self._api_key = api_key or ""
        self._base_url = base_url.rstrip("/")
        # A role's temperature goes to a local server (LM Studio, vLLM, llama.cpp) and to no hosted one.
        self._local = is_local_endpoint(self._base_url)
        # The structured-output rung each model advertises: "schema" (a JSON schema is honoured), "object"
        # (only json mode), or None. Probed once for the endpoint and then read per model, because the
        # advertisement is per model — asking whether *any* listed model supported it sent a field a different
        # model rejected. A refused rung is written back here, so the downgrade is remembered for that model.
        cached = self._JSON_CAPABILITIES_CACHE.get(self._base_url)
        self._json_capabilities: dict[str, str | None] | None = cached if isinstance(cached, dict) else None

    @classmethod
    def _remember_capabilities(cls, base_url: str, caps: dict[str, str | None]) -> None:
        while len(cls._JSON_CAPABILITIES_CACHE) >= cls._JSON_CAPABILITIES_MAX and base_url not in cls._JSON_CAPABILITIES_CACHE:
            cls._JSON_CAPABILITIES_CACHE.pop(next(iter(cls._JSON_CAPABILITIES_CACHE)))
        cls._JSON_CAPABILITIES_CACHE[base_url] = caps

    @property
    def supports_tools(self) -> bool:
        return True

    async def complete_with_tools(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        model: str,
        temperature: float,
        max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None, cache_prefix: bool = False,
        thinking_effort: str | None = None,
    ) -> ToolReply:
        # One call per provider class rather than four: every `openai_compat`
        # entry in BUILTIN_PROVIDERS (openai, deepseek, openrouter, groq, and
        # any self-hosted vLLM the user typed in) takes this exact payload, so
        # a per-vendor override would be four ways to be wrong and no way to be
        # right twice.
        #
        # Not streamed. A tool call's arguments arrive as one JSON string that
        # has to be parsed whole, and a partial one is not a partial call — it
        # is not a call. The conductor's prose is delivered as a `model_delta`
        # event on the turn that carries text, which is enough to show progress
        # without pretending a half-written argument object is usable.
        if not self._api_key:
            # The same rule `complete` holds. This path used to send `Authorization: Bearer ` with nothing
            # after it: a keyless server answered the conductor and refused every role, and a hosted one
            # returned a 401 that names nothing (review of 2026-09-29).
            raise ProviderError("missing_api_key", "API key is not set")
        url = f"{self._base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "content-type": "application/json",
        }
        by_name = {t.name: t for t in tools}
        async with _http_client(self._base_url, timeout=120) as client:
            data = await post_json(
                client, url, label="openai_compat", headers=headers,
                json={
                    "model": model,
                    **({"temperature": temperature} if self._local else {}),
                    "max_tokens": max_tokens,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        *to_openai_messages(messages),
                    ],
                    "tools": [t.to_openai() for t in tools],
                    "tool_choice": "auto",
                    **_tool_call_thinking(self._provider_name),
                    # The level `complete` sends, under the same name. Not where the provider needs thinking off
                    # on a tool call (DeepSeek, `_tool_call_thinking`): turning it back on there is a 400.
                    **(
                        {"reasoning_effort": thinking_effort}
                        if thinking_effort is not None and not _tool_call_thinking(self._provider_name)
                        else {}
                    ),
                },
            )
        if not isinstance(data, dict):
            data = {}
        self._report_usage("openai_compat", data)
        raw_choices = data.get("choices")
        choice0 = (
            raw_choices[0]
            if isinstance(raw_choices, list) and raw_choices and isinstance(raw_choices[0], dict)
            else {}
        )
        raw_message = choice0.get("message")
        message = raw_message if isinstance(raw_message, dict) else {}
        text = _as_str(message.get("content"))
        calls = [
            ToolCall(c.id, c.name, coerce_arguments(by_name.get(c.name), c.arguments))
            for c in parse_openai_tool_calls(message)
        ]
        reply = coerce_tool_reply(text, calls, tools)
        if reply.text and self.on_delta is not None:
            try:
                self.on_delta(reply.text)
            except Exception:
                pass
        return reply

    async def complete(
        self, system_prompt: str, user_prompt: str, model: str,
        temperature: float, max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None,
        json_schema: dict[str, Any] | None = None, thinking_effort: str | None = None,
        json_mode: bool = True,
    ) -> str:
        if not self._api_key:
            raise ProviderError("missing_api_key", "API key is not set")
        url = f"{self._base_url}/chat/completions"
        # Every role here answers JSON by contract (default_prompts.py). Asking for structured output turns
        # "please emit JSON" from prompt advice into a wire guarantee on servers that support it — and where the
        # server advertises `json_schema`, the role's whole reply shape goes on the wire (docs/16 item 5).
        #
        # It is opt-in per model because a strict server rejects the field outright (some vLLM versions 400 on
        # response_format) — one broken endpoint must not take every role's replies down. A refusal downgrades
        # that model one rung (schema → object → plain) and is remembered, so the rejected request is paid once.
        # Plain-prose calls (`json_mode=False`) skip discovery and send no `response_format`.
        capability: str | None = None
        if json_mode:
            if self._json_capabilities is None:
                cached = self._JSON_CAPABILITIES_CACHE.get(self._base_url)
                if isinstance(cached, dict):
                    self._json_capabilities = cached
                else:
                    self._json_capabilities = await self._discover_json_capabilities()
                    self._remember_capabilities(self._base_url, self._json_capabilities)
            if (self._base_url, model) in self._JSON_CAPABILITIES_CACHE:
                capability = self._JSON_CAPABILITIES_CACHE[(self._base_url, model)]
            else:
                capability = self._json_capabilities.get(model)
        payload: dict[str, Any] = {
            "model": model,
            **({"temperature": temperature} if self._local else {}),
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if thinking_effort is not None:
            # OpenAI and its descendants name the level `reasoning_effort`. A server that does not
            # know the field refuses the request rather than silently ignoring it, which is the honest
            # outcome of asking a model for a control it does not advertise.
            payload["reasoning_effort"] = thinking_effort
        if json_mode:
            response_format = _response_format(capability, json_schema)
            if response_format is not None:
                payload["response_format"] = response_format
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "content-type": "application/json",
        }
        if self.on_delta is not None:
            # SSE streaming (`stream: true`): each chunk carries a delta to
            # append; the final chunk (finish_reason set) carries the usage
            # block when the server includes it. A server that rejects the
            # streaming request itself (4xx) falls through to the blocking
            # request below without mutating `self.on_delta` (safe under
            # concurrent calls on a shared provider).
            try:
                return await self._complete_streaming(payload, headers)
            except ProviderError as exc:
                if not refused_the_request(exc):
                    raise
        async with _http_client(self._base_url, timeout=120) as client:
            while True:
                try:
                    data = await post_json(
                        client,
                        url,
                        label="openai_compat",
                        headers=headers,
                        json=payload,
                    )
                    break
                except ProviderError as exc:
                    if "response_format" not in payload or not refused_the_request(exc):
                        raise
                    # This model rejects the rung it advertised. Step down one: schema → object → plain, and
                    # never put the rung back for this model in this provider's life.
                    capability = "object" if capability == "schema" else None
                    if self._json_capabilities is not None:
                        self._json_capabilities[model] = capability
                        self._remember_capabilities(self._base_url, self._json_capabilities)
                    if (self._base_url, model) in self._JSON_CAPABILITIES_CACHE:
                        self._JSON_CAPABILITIES_CACHE[(self._base_url, model)] = capability
                    response_format = _response_format(capability, json_schema)
                    if response_format is None:
                        payload.pop("response_format", None)
                    else:
                        payload["response_format"] = response_format
        if not isinstance(data, dict):
            data = {}
        self._report_usage("openai_compat", data)
        raw_choices = data.get("choices")
        choice0 = (
            raw_choices[0]
            if isinstance(raw_choices, list) and raw_choices and isinstance(raw_choices[0], dict)
            else {}
        )
        raw_message = choice0.get("message")
        message = raw_message if isinstance(raw_message, dict) else {}
        return _as_str(message.get("content"))

    async def _discover_json_capabilities(self) -> dict[str, str | None]:
        """Ask /v1/models which structured-output rung each model advertises.

        Two real shapes are read, because hosted routers do not use the same one: a `capabilities` object
        (`json_schema` / `json_object`), and OpenRouter's `supported_parameters` list, where
        `structured_outputs` is schema mode and `response_format` alone is object mode. Missing both is no
        capability.

        Conservative by design: no route, an odd body, or an entry this build cannot read means that model has
        no capability, because the cost of a false positive is a 400 on a real call and the cost of a false
        negative is the old prompt-level behavior.
        """
        root = self._base_url.rsplit("/", 1)[0] if self._base_url.endswith("/chat/completions") else self._base_url
        models_url = f"{root}/models"
        found: dict[str, str | None] = {}
        try:
            async with _http_client(self._base_url, timeout=10) as client:
                resp = await client.get(
                    models_url,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                )
            if resp.status_code != 200:
                return found
            body = resp.json()
            raw_models = body.get("data") if isinstance(body, dict) else None
            models = raw_models if isinstance(raw_models, list) else []
            for m in models:
                # An entry shaped differently from the rest is skipped, not fatal: the blanket `except` below
                # would turn it into "not supported" for every model listed after it.
                if not isinstance(m, dict) or not isinstance(m.get("id"), str):
                    continue
                caps = m.get("capabilities")
                if isinstance(caps, dict) and caps.get("json_schema"):
                    found[m["id"]] = "schema"
                    continue
                if isinstance(caps, dict) and caps.get("json_object"):
                    found[m["id"]] = "object"
                    continue
                # OpenRouter publishes the same fact per model as a list of parameter names. A model that
                # supports structured outputs lists `structured_outputs`; one that only takes a JSON-mode
                # request lists `response_format` without it.
                params = m.get("supported_parameters")
                if isinstance(params, list) and "structured_outputs" in params:
                    found[m["id"]] = "schema"
                elif isinstance(params, list) and "response_format" in params:
                    found[m["id"]] = "object"
                else:
                    found[m["id"]] = None
            return found
        except Exception:
            return found


    async def _complete_streaming(self, payload: dict[str, Any], headers: dict[str, Any]) -> str:
        """One streaming pass over the SSE body; returns the full reply text."""
        url = f"{self._base_url}/chat/completions"
        text = ""
        data: dict[str, Any] = {}
        usage_payload: dict[str, Any] | None = None
        saw_finish_reason = False
        async with _http_client(self._base_url, timeout=120) as client:
            # Opening the stream is retried like any call; reading it is not (see `open_stream`).
            async with open_stream(
                client, url, label="openai_compat", headers=headers, json=streaming_body(payload, self._base_url)
            ) as response:
                try:
                    async for chunk in self._stream_lines(response):
                        try:
                            obj = json.loads(chunk)
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(obj, dict):
                            continue
                        raw_choices = obj.get("choices")
                        choice0 = (
                            raw_choices[0]
                            if isinstance(raw_choices, list) and raw_choices and isinstance(raw_choices[0], dict)
                            else {}
                        )
                        raw_delta = choice0.get("delta")
                        delta = raw_delta if isinstance(raw_delta, dict) else {}
                        text += _as_str(delta.get("content"))
                        if self.on_delta is not None:
                            try:
                                self.on_delta(text)
                            except Exception:
                                pass
                        # Usage arrives in whichever chunk carries it, the finish chunk in another.
                        # Track usage and finish_reason independently so `"usage": null` on a finish
                        # chunk never clobbers an earlier usage dict, and an early usage chunk before
                        # an unexpected EOF never masks a missing finish_reason.
                        if isinstance(obj.get("usage"), dict) and obj.get("usage"):
                            usage_payload = obj["usage"]
                        if choice0.get("finish_reason"):
                            saw_finish_reason = True
                            data = {**data, **obj} if data else dict(obj)
                except httpx.HTTPError as exc:
                    raise _interrupted("openai_compat", text, exc) from exc
        if not saw_finish_reason:
            raise ProviderError(
                "provider_bad_response",
                "openai_compat stream ended without a finish_reason chunk",
            )
        if usage_payload is not None:
            data["usage"] = usage_payload
        self._report_usage("openai_compat", data)
        return text


class OllamaProvider(BaseProvider):
    def __init__(self, base_url: str):
        validate_local_base_url(base_url)
        self._base_url = base_url.rstrip("/")
        # Ollama 0.5+ compiles a JSON Schema in `format` into a GBNF grammar; older servers
        # only accept `"json"` and return a 4xx on a dict, which downgrades this flag to False.
        self._schema_format = True

    @property
    def supports_tools(self) -> bool:
        return True

    async def complete_with_tools(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        model: str,
        temperature: float,
        max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None, cache_prefix: bool = False,
        thinking_effort: str | None = None,
    ) -> ToolReply:
        # `/api/chat` rather than `/api/generate`: only the chat endpoint takes
        # a `tools` array and returns `message.tool_calls`. The generate
        # endpoint this provider's `complete` uses is prompt-in, text-out, and
        # has nowhere to put a call.
        #
        # `format: "json"` is deliberately NOT sent here, unlike `complete`.
        # That field is how the eight roles get a wire guarantee of JSON, and
        # forcing it here would tell Ollama to answer the *tool call* with a
        # JSON document instead of calling the tool.
        # Same `num_ctx` story as `complete`: the conductor's move arguments
        # and the librarian's pack are exactly the payloads this window has
        # been silently cutting.
        by_name = {t.name: t for t in tools}
        options: dict[str, Any] = {"temperature": temperature, "num_predict": max_tokens}
        if num_ctx is not None:
            options["num_ctx"] = num_ctx
        async with _http_client(self._base_url, timeout=180) as client:
            data = await post_json(
                client,
                f"{self._base_url}/api/chat",
                label="ollama",
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        *to_ollama_messages(messages),
                    ],
                    "tools": [t.to_openai() for t in tools],
                    "stream": False,
                    "options": options,
                    # A top-level field, not an `options` entry: Ollama reads
                    # `keep_alive` beside the request rather than inside it, and
                    # nesting it under `options` is accepted-but-ignored, which
                    # would look like the setting does nothing.
                    **({"keep_alive": keep_alive} if keep_alive is not None else {}),
                    # `think`, as `complete` sends it: top-level too, and only when asked for.
                    **({"think": thinking_effort} if thinking_effort is not None else {}),
                },
            )
        if not isinstance(data, dict):
            data = {}
        raw_message = data.get("message")
        message = raw_message if isinstance(raw_message, dict) else {}
        text = _as_str(message.get("content"))
        calls = [
            ToolCall(c.id, c.name, coerce_arguments(by_name.get(c.name), c.arguments))
            for c in parse_openai_tool_calls(message)
        ]
        # `coerce_tool_reply` earns its keep here more than anywhere else: a
        # measured qwen2.5-coder:7b on Ollama sends no `message.tool_calls` at
        # all and writes the call into `message.content` as JSON. Without this
        # the loop reads that JSON as the final answer and shows it to the user.
        reply = coerce_tool_reply(text, calls, tools)
        self._report_usage("ollama", data)
        if reply.text and self.on_delta is not None:
            try:
                self.on_delta(reply.text)
            except Exception:
                pass
        return reply

    async def complete(
        self, system_prompt: str, user_prompt: str, model: str,
        temperature: float, max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None,
        json_schema: dict[str, Any] | None = None, thinking_effort: str | None = None,
        json_mode: bool = True,
    ) -> str:
        # When `json_mode` is True and `json_schema` is provided, pass the JSON schema directly in
        # `format` (Ollama's GBNF grammar constraint); if the server is an older Ollama that rejects a
        # schema object with 4xx, step down to `format: "json"` and remember the downgrade. Plain-prose
        # calls (`json_mode=False`) omit `format` altogether.
        stream = self.on_delta is not None
        # `num_ctx` is the one option here that changes *what the model can
        # see*. Without it Ollama sizes the window from its own default (4096)
        # and silently truncates anything longer — the librarian's evidence
        # pack and the design contract simply do not fit, and the failure is
        # a degraded plan rather than an error, so nothing ever points here.
        # A role config that sets `num_ctx` is the fix; None keeps Ollama's
        # default rather than guessing a value on its behalf.
        options: dict[str, Any] = {"temperature": temperature, "num_predict": max_tokens}
        if num_ctx is not None:
            options["num_ctx"] = num_ctx
        # `keep_alive` is a sibling of `options` in Ollama's request, not a
        # member of it, and is sent only when the role asked for one — an
        # unconfigured role leaves the server's own five-minute window alone.
        # Nesting it under `options` is accepted-but-ignored, which would look
        # exactly like a setting that does nothing.
        keep_alive_field = {"keep_alive": keep_alive} if keep_alive is not None else {}
        # `think` is a top-level sibling in Ollama's request, like `keep_alive`, and takes the level
        # names directly on a model that supports levels. None sends nothing and leaves the model's own
        # default alone.
        think_field = {"think": thinking_effort} if thinking_effort is not None else {}
        use_schema = json_mode and json_schema is not None and self._schema_format
        format_field: dict[str, Any] = (
            {"format": json_schema if use_schema else "json"} if json_mode else {}
        )
        async with _http_client(self._base_url, timeout=180) as client:
            if not stream:
                try:
                    data = await post_json(
                        client,
                        f"{self._base_url}/api/generate",
                        label="ollama",
                        json={
                            "model": model,
                            "prompt": f"{system_prompt}\n\n{user_prompt}",
                            "options": options,
                            **keep_alive_field,
                            **think_field,
                            **format_field,
                            "stream": False,
                        },
                    )
                except ProviderError as exc:
                    if not (use_schema and refused_the_request(exc)):
                        raise
                    self._schema_format = False
                    data = await post_json(
                        client,
                        f"{self._base_url}/api/generate",
                        label="ollama",
                        json={
                            "model": model,
                            "prompt": f"{system_prompt}\n\n{user_prompt}",
                            "options": options,
                            **keep_alive_field,
                            **think_field,
                            "format": "json",
                            "stream": False,
                        },
                    )
            else:
                # NDJSON streaming: one JSON object per line until the final
                # one (done=true) carries the full text and the usage counts.
                # Same reply, just delivered in pieces — the accumulated text
                # is byte-identical to what stream=false returns.
                text = ""
                data = {}
                while True:
                    try:
                        async with open_stream(
                            client,
                            f"{self._base_url}/api/generate",
                            label="ollama",
                            json={
                                "model": model,
                                "prompt": f"{system_prompt}\n\n{user_prompt}",
                                "options": options,
                                **keep_alive_field,
                                **think_field,
                                **format_field,
                                "stream": True,
                            },
                        ) as response:
                            try:
                                async for line in response.aiter_lines():
                                    line = (line or "").strip()
                                    if not line:
                                        continue
                                    piece = json.loads(line)
                                    if not isinstance(piece, dict):
                                        continue
                                    text += _as_str(piece.get("response"))
                                    try:
                                        self.on_delta(text)  # type: ignore[misc]
                                    except Exception:
                                        pass
                                    if piece.get("done"):
                                        data = piece
                            except (json.JSONDecodeError, RecursionError) as exc:
                                raise ProviderError(
                                    "provider_bad_response", f"ollama streamed a line that is not JSON: {exc}"
                                ) from exc
                            except httpx.HTTPError as exc:
                                # A connection that dropped after the reply began: the stream is reported as
                                # interrupted, never re-run, because what arrived is already on screen.
                                raise _interrupted("ollama", text, exc) from exc
                        break
                    except ProviderError as exc:
                        if not (use_schema and refused_the_request(exc)):
                            raise
                        self._schema_format = False
                        use_schema = False
                        format_field = {"format": "json"}
                if not data.get("done"):
                    raise ProviderError(
                        "provider_bad_response", "ollama stream ended without a done=true chunk"
                    )
        if not isinstance(data, dict):
            raise ProviderError("provider_http", "ollama missing response")
        if "response" not in data and not stream:
            raise ProviderError("provider_http", "ollama missing response")
        self._report_usage("ollama", data)
        # In streaming mode the reply is the accumulated text — the done
        # chunk's own "response" field is just the last piece, not the whole.
        return text if stream else _as_str(data.get("response"))


class GoogleProvider(BaseProvider):
    def __init__(self, api_key: str, base_url: str):
        if not api_key:
            raise ProviderError("missing_api_key", "Google API key is not set")
        require_safe_key_destination(api_key, base_url)
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    @property
    def supports_tools(self) -> bool:
        return True

    async def complete_with_tools(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        model: str,
        temperature: float,
        max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None, cache_prefix: bool = False,
        thinking_effort: str | None = None,
    ) -> ToolReply:
        # Google's function calling is the one dialect here that is not
        # OpenAI-shaped: `functionDeclarations` on the tool list, and the
        # exchange lives in `contents` as `functionCall` / `functionResponse`
        # parts. The translation is in engine/toolcall.py because getting it
        # wrong is a 400 from someone else's API, not an error in our code.
        url = f"{self._base_url}/models/{model}:generateContent"
        by_name = {t.name: t for t in tools}
        async with _http_client(self._base_url, timeout=120) as client:
            data = await post_json(
                client, url, label="google",
                json={
                    "system_instruction": {"parts": [{"text": system_prompt}]},
                    "contents": to_google_contents(messages),
                    "tools": [{"functionDeclarations": [t.to_google() for t in tools]}],
                    "tool_config": {
                        "function_calling_config": {"mode": "AUTO"},
                    },
                    "generationConfig": {
                        "maxOutputTokens": max_tokens,
                        # The budget `complete` sends. Same key, same table — Gemini's thinking is not tied
                        # to a reply format, and its thoughtSignature rides back on each functionCall part.
                        **_google_thinking(thinking_effort, max_tokens),
                    },
                },
                headers={"x-goog-api-key": self._api_key},
            )
        if not isinstance(data, dict):
            return ToolReply()
        self._report_usage("google", data)
        raw_candidates = data.get("candidates")
        candidates = [c for c in raw_candidates if isinstance(c, dict)] if isinstance(raw_candidates, list) else []
        if not candidates:
            return ToolReply()
        raw_content = candidates[0].get("content")
        content = raw_content if isinstance(raw_content, dict) else {}
        raw_parts = content.get("parts")
        parts = [p for p in raw_parts if isinstance(p, dict)] if isinstance(raw_parts, list) else []
        text = "".join(_as_str(p.get("text")) for p in parts if p.get("thought") is not True)
        calls: list[ToolCall] = []
        for index, part in enumerate(parts):
            call = part.get("functionCall")
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "")
            if not name:
                continue
            signature = part.get("thoughtSignature")
            calls.append(ToolCall(
                id=synth_call_id(index),
                name=name,
                arguments=coerce_arguments(by_name.get(name), call.get("args")),
                signature=signature if isinstance(signature, str) and signature else None,
            ))
        reply = coerce_tool_reply(text, calls, tools)
        if reply.text and self.on_delta is not None:
            try:
                self.on_delta(reply.text)
            except Exception:
                pass
        return reply

    async def complete(
        self, system_prompt: str, user_prompt: str, model: str,
        temperature: float, max_tokens: int,
        *, num_ctx: int | None = None, keep_alive: str | None = None,
        json_schema: dict[str, Any] | None = None, thinking_effort: str | None = None,
        json_mode: bool = True,
    ) -> str:
        # `json_schema` is accepted and not sent: this protocol's schema field is a separate generation config
        # this adapter does not build, and a reply schema is prompt material here.
        url = f"{self._base_url}/models/{model}:generateContent"
        generation_config: dict[str, Any] = {
            "maxOutputTokens": max_tokens, **_google_thinking(thinking_effort, max_tokens),
        }
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": generation_config,
        }
        # The key travels in a header, not the URL: a query-string credential
        # lands in proxy/server access logs, and Google accepts the header form.
        async with _http_client(self._base_url, timeout=120) as client:
            data = await post_json(
                client, url, label="google", json=payload,
                headers={"x-goog-api-key": self._api_key},
            )
            if not isinstance(data, dict):
                return ""
            self._report_usage("google", data)
            raw_candidates = data.get("candidates")
            candidates = [c for c in raw_candidates if isinstance(c, dict)] if isinstance(raw_candidates, list) else []
            if not candidates:
                return ""
            raw_content = candidates[0].get("content")
            content = raw_content if isinstance(raw_content, dict) else {}
            raw_parts = content.get("parts")
            parts = [p for p in raw_parts if isinstance(p, dict)] if isinstance(raw_parts, list) else []
            return "".join(_as_str(p.get("text")) for p in parts if p.get("thought") is not True)


ENV_KEY_MAP: dict[str, list[str]] = {
    "anthropic": ["ANTHROPIC_API_KEY"],
    "openai": ["OPENAI_API_KEY"],
    "google": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "deepseek": ["DEEPSEEK_API_KEY"],
    "openrouter": ["OPENROUTER_API_KEY"],
    "groq": ["GROQ_API_KEY"],
    "nvidia": ["NVIDIA_API_KEY"],
    "opencode": ["OPENCODE_API_KEY"],
    "kilo": ["KILO_API_KEY", "KILOCODE_API_KEY"],
    "axforge": ["AXFORGE_API_KEY"],
    "runcrate": ["RUNCRATE_API_KEY"],
    "qwen": ["DASHSCOPE_API_KEY", "QWEN_API_KEY"],
    "kimi": ["MOONSHOT_API_KEY", "KIMI_API_KEY"],
    "zai": ["ZAI_API_KEY", "ZHIPU_API_KEY"],
    "minimax": ["MINIMAX_API_KEY"],
    "tencent": ["HUNYUAN_API_KEY", "TENCENT_API_KEY"],
}


def default_secrets_path() -> Path:
    """Where a file-backed credential lands, decided in `engine/home.py`."""
    return home.secrets_path()


class Keychain:
    """Where provider API keys live, with two backends.

    Preferred: the desktop's Secret Service keyring (GNOME Keyring, KWallet) via the
    `keyring` package.

    Fallback: a `0600` JSON file under `~/.codify/secrets.json`.

    The fallback is not a nicety. A machine without a working keyring — headless
    Linux, no Secret Service running, or (the common case for a source checkout)
    `keyring` simply not installed in the interpreter that runs the engine —
    could otherwise never store a key at all. Every provider would report "no
    API key configured" forever and the only feedback would be an error from the
    settings screen, which reads as "Codify is broken" rather than "this box has
    no keyring". A local-first desktop app that cannot store a credential is not
    usable, so the file backend is the honest fallback, and `backend` is
    reported to the UI so the user is told which one is in force.

    Both backends are namespaced identically (`providers/<slug>`,
    `codify/agents/<role>`), so switching between them never changes which key a
    provider resolves to beyond what is actually stored.

    The keychain is skipped entirely when this process was handed its own store —
    an explicit `secrets_path`, or a redirected state directory (`CODIFY_HOME` /
    `CODIFY_SECRETS`). A run that names its own store must not be able to read or
    write the developer's real keychain; the file *is* the store in that case, and
    `describes_backend` says so.
    """

    def __init__(self, secrets_path: Path | None = None):
        self._secrets_path = secrets_path or default_secrets_path()
        # An explicitly injected store means "use this store", not "prefer it".
        self._explicit_store = secrets_path is not None
        self._keyring: Any = None
        self._keyring_checked = False
        # Until a save happens, report the configured preference as the last
        # write — there has been no write to disagree with it yet.
        self._last_write_backend = self.backend

    # ── backends ────────────────────────────────────────────────────────────

    def _keyring_module(self) -> Any:
        """The `keyring` module if it actually works here, else None (cached)."""
        if not home.keyring_allowed(self._explicit_store):
            return None
        if not self._keyring_checked:
            self._keyring_checked = True
            try:
                import keyring
                from keyring.backends.fail import Keyring as FailKeyring

                # `fail.Keyring` accepts writes and raises on read; detect it now
                # rather than after a key has already been reported as saved.
                self._keyring = (
                    None if isinstance(keyring.get_keyring(), FailKeyring) else keyring
                )
            except Exception:
                self._keyring = None
        return self._keyring

    @property
    def backend(self) -> str:
        """"keyring" or "file" — which store a saved key actually lands in."""
        return "keyring" if self._keyring_module() else "file"

    def storage_reason(self) -> str:
        """Why keys land where they land — machine-readable, so the UI can say it.

        `file` has three different causes and only one of them is "this box has no
        keyring". A screen that guessed would tell an isolated verification run that
        its machine lacks a keychain, which is both false and the sort of claim that
        sends someone installing packages to fix a deliberate setting.
        """
        if self.backend == "keyring":
            return "keyring"
        return "isolated_run" if not home.keyring_allowed(self._explicit_store) else "no_keyring"

    def describes_backend(self) -> str:
        """*Where* a key goes. *Why* is `storage_reason` — one statement each."""
        if self.backend == "keyring":
            return "your OS keychain"
        return f"the local file {self._secrets_path} (permissions 0600)"

    def _read_file(self, *, strict: bool = False) -> dict[str, str]:
        try:
            data = json.loads(self._secrets_path.read_text())
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as exc:
            if strict:
                # A write is about to REPLACE this store. Silently treating a
                # corrupt/unreadable file as empty would wipe every other key
                # in it (the old bytes are discarded by the atomic replace even
                # though they might have been recoverable, e.g. a transient
                # EACCES). Fail the save loudly instead; reads stay lenient so
                # a corrupt store degrades to "no key" rather than a dead app.
                raise ProviderError(
                    "secrets_unreadable",
                    f"the local secret store at {self._secrets_path} exists but "
                    f"cannot be read ({exc.__class__.__name__}); refusing to "
                    "overwrite it — fix or remove the file, then save again",
                ) from exc
            # A corrupted secret store must not take the engine down; acting as
            # if it were empty is recoverable (the key can be re-entered).
            return {}

    def _private_parent(self) -> None:
        """Make the store's directory, and close it to everyone else only if it is Codify's own.

        The state directory, and one this call just created, are Codify's to make private. A directory
        the person chose with `CODIFY_SECRETS=$HOME/keys.json` held other things before the store came
        and is not ours to chmod; the file inside is 0600 either way. Same rule as `home.ensure_private_dir`.
        """
        parent = self._secrets_path.parent
        existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not existed or parent.resolve() == home.codify_home().resolve():
            home.tighten_to_owner(parent)

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the store's lock across a whole read-modify-write.

        The lock is a file of its own, next to the store and never renamed: a lock taken on the temporary
        file (as this used to) is taken *after* the file was opened for truncation, and is on an inode that
        is then renamed over the store — so it serialized nothing, and two saves still lost a key. Advisory
        and best-effort where `flock` is unavailable, as before: without it, saves are last-writer-wins.
        """
        path = self._secrets_path
        self._private_parent()
        try:
            import fcntl
        except ImportError:  # pragma: no cover - not a Linux concern, kept for the fallback's sake
            yield
            return
        fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing releases the lock; this descriptor was never handed to a file object

    def _write_file(self, data: dict[str, str]) -> None:
        """Replace the store atomically, from a temporary file of its own. Callers hold `_locked()`."""
        path = self._secrets_path
        self._private_parent()
        # `mkstemp` creates the file already 0600 and under a name no other writer shares, so there is no
        # window where plaintext keys are world-readable and no second writer to truncate this one's file.
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            handle = os.fdopen(fd, "w")
        except BaseException:
            os.close(fd)  # the file object never took ownership of it
            os.unlink(tmp_name)
            raise
        try:
            with handle:  # closes `fd` — after this point nothing closes it again
                handle.write(json.dumps(data, indent=2, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)  # atomic: a crash mid-write cannot truncate the store
        except BaseException:
            # Plaintext keys must not be left in a temp file by a save that failed.
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    # ── generic ref access ──────────────────────────────────────────────────

    def get(self, ref: str | None) -> str:
        if not ref:
            return ""
        keyring_mod = self._keyring_module()
        if keyring_mod:
            try:
                val = keyring_mod.get_password("codify", ref)
                if isinstance(val, str) and val:
                    return val
            except Exception:
                pass
        return self._read_file().get(ref, "")

    def set(self, role: str, api_key: str) -> str:
        ref = f"codify/agents/{role}"
        self._store(ref, api_key)
        return ref

    def _remove_from_file(self, ref: str) -> None:
        if not self._secrets_path.exists():
            return
        with contextlib.suppress(Exception):
            with self._locked():
                data = self._read_file(strict=True)
                if ref in data:
                    del data[ref]
                    self._write_file(data)

    def _store(self, ref: str, api_key: str) -> None:
        keyring_mod = self._keyring_module()
        if keyring_mod:
            try:
                keyring_mod.set_password("codify", ref, api_key)
                self._last_write_backend = "keyring"
                # Clear any stale copy in secrets.json so a future fallback read
                # never surfaces an older rotated credential.
                self._remove_from_file(ref)
                return
            except Exception:
                # Keyring present but unusable at write time (locked, no session
                # bus). Fall through rather than failing the save.
                pass
        # Strict read: saving must not wipe a store it merely failed to read
        # (the empty-dict default here would make the replace drop every other
        # key the file held).
        try:
            with self._locked():
                data = self._read_file(strict=True)
                data[ref] = api_key
                self._write_file(data)
        except OSError as exc:
            raise ProviderError("secrets_unwritable", str(exc)) from exc
        if keyring_mod:
            # Best-effort remove any stale entry from keyring so it cannot shadow
            # the newly rotated credential stored in secrets.json.
            with contextlib.suppress(Exception):
                keyring_mod.delete_password("codify", ref)
        self._last_write_backend = "file"

    def last_write_backend(self) -> str:
        """"keyring" or "file" — where the most recent save ACTUALLY landed.

        `backend` is the configured preference; a keyring that throws at write
        time silently falls through to the file, and a UI that trusted the
        preference would tell the user "stored in your OS keychain" about a key
        sitting in a JSON file. Call this right after a save to report the
        truth.
        """
        return self._last_write_backend

    def get_provider_key(self, provider: str) -> str:
        """Find an API key for this provider only.

        Sources, in order: the provider-scoped keyring entry
        (providers/<slug>), the local secrets file, then provider-specific
        environment variables. Role-scoped entries are deliberately NOT
        consulted: a key stored for one provider must never be sent to a
        different provider's endpoint.
        """
        val = self.get(f"providers/{provider}")
        if val:
            return val

        for var in ENV_KEY_MAP.get(provider.lower(), []):
            env_val = os.environ.get(var)
            if env_val:
                return env_val

        return ""

    def rename_role_key(self, old_role: str, new_role: str) -> bool:
        """Carry a role-scoped key onto a renamed role.

        Role ids changed once (coder→fixer, tester→verifier, ...). A key stored
        under the old id would otherwise be stranded: the role would look
        unconfigured forever and the only fix would be re-entering a secret the
        user already gave us.
        """
        old_ref = f"codify/agents/{old_role}"
        key = self.get(old_ref)
        if not key:
            return False
        self.set(new_role, key)
        self.forget(old_ref)
        return True

    def forget(self, ref: str) -> bool:
        """Best-effort delete of one entry, from whichever backend holds it. True when one was there."""
        had = bool(self.get(ref))
        keyring_mod = self._keyring_module()
        if keyring_mod:
            try:
                keyring_mod.delete_password("codify", ref)
            except Exception:
                pass
        try:
            with self._locked():
                data = self._read_file()
                if ref in data:
                    data.pop(ref)
                    self._write_file(data)
                    had = True
        except OSError:
            # Nothing else to do: the entry is already unreachable.
            pass
        return had

    def set_secret(self, ref: str, secret: str) -> None:
        """Store one secret under an engine-owned reference.

        The provider and agent helpers below are conveniences over this one call. A
        caller that is neither a provider nor a role (a remote MCP server, for
        example) gets a reference of its own rather than borrowing a provider's.
        """
        self._store(ref, secret)

    def delete_secret(self, ref: str) -> bool:
        """Forget one engine-owned reference. True when it was present."""
        return self.forget(ref)

    def set_provider_key(self, provider: str, api_key: str) -> None:
        """Store an API key for a provider (OS keychain, or the local file)."""
        self._store(f"providers/{provider}", api_key)

    def delete_provider_key(self, provider: str) -> bool:
        """Remove a saved provider key from both backends. True when one was there.

        There was no door for this: a key saved in Settings could be replaced or made unreachable by a
        provider switch, but never removed, so the secret stayed in the store for good.
        """
        return self.forget(f"providers/{provider}")

    def has_provider_key(self, provider: str) -> bool:
        builtin = BUILTIN_PROVIDERS.get(provider)
        if builtin is not None and not builtin.get("needs_key", True):
            return True
        if provider in KEYLESS_PROTOCOLS:
            return True
        return bool(self.get_provider_key(provider))

    async def get_async(self, ref: str | None) -> str:
        """Non-blocking wrapper around `get()` for async callers."""
        return await asyncio.to_thread(self.get, ref)

    async def get_provider_key_async(self, provider: str) -> str:
        """Non-blocking wrapper around `get_provider_key()` for async callers."""
        return await asyncio.to_thread(self.get_provider_key, provider)

    async def set_provider_key_async(self, provider: str, api_key: str) -> None:
        """Non-blocking wrapper around `set_provider_key()` for async callers."""
        await asyncio.to_thread(self.set_provider_key, provider, api_key)

    async def delete_provider_key_async(self, provider: str) -> bool:
        """Non-blocking wrapper around `delete_provider_key()` for async callers."""
        return await asyncio.to_thread(self.delete_provider_key, provider)


class ProviderFactory:
    def __init__(self, keychain: Keychain, *, is_offline: Callable[[], bool] | None = None):
        self._keychain = keychain
        self._is_offline = is_offline

    def build(self, config: AgentConfig) -> BaseProvider:
        """The one way a provider is constructed.

        Wire format comes from the config's own `protocol`, which the registry
        normalises on save (`AgentRegistryService.set_config`): a provider slug
        and its protocol can never disagree here, and there is no second
        constructor resolving protocol from the built-in catalog instead.
        """
        key = self._keychain.get(config.api_key_ref) or self._keychain.get_provider_key(config.provider)
        base = config.base_url or BUILTIN_PROVIDERS.get(config.provider, {}).get("base_url") or ""
        if self._is_offline is not None and self._is_offline() and not is_local_endpoint(base):
            raise ProviderError(
                "offline_mode",
                f"Offline mode is on — {config.provider} ({base or 'remote endpoint'}) cannot be reached; "
                "switch to a local model or turn off Offline mode in Settings.",
            )
        if config.protocol == "anthropic":
            return AnthropicProvider(key, base)
        if config.protocol == "openai_compat":
            # The slug is passed through for the vendor-specific fields `complete_with_tools` needs;
            # the wire protocol is still `config.protocol` and nothing here changes it.
            return OpenAICompatProvider(key, base, config.provider)
        if config.protocol == "ollama":
            return OllamaProvider(base)
        if config.protocol == "google":
            return GoogleProvider(key, base)
        if config.protocol == "antigravity":
            from engine.antigravity import AntigravityProvider

            return AntigravityProvider()
        if config.protocol == "opencode_cli":
            from engine.opencode_cli import OpenCodeCliProvider

            return OpenCodeCliProvider()
        if config.protocol == "claude_cli":
            from engine.claude_cli import ClaudeCliProvider

            return ClaudeCliProvider()
        if config.protocol == "web_session":
            from engine.web_session import WebSessionProvider

            return WebSessionProvider(config.provider)
        raise ProviderError("unknown_protocol", f"Unknown protocol {config.protocol}")
