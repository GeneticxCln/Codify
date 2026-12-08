"""OpenCode local CLI (`opencode`) provider adapter and live model discovery.

Invokes the user's installed `opencode` CLI (`opencode models` and
`opencode run --standalone --format json --archived --model <id> -- <prompt>`)
through `engine/cli_provider.py` (`spawn_guarded_cli` / `engine/spawn_guard.py`)
inside an empty ephemeral temp directory so Codify retains sole authority over
workspace files, sandbox commands, and approval gates (docs/00 §6.2, §6.6).

Unlocks all models configured in the user's local `opencode` runtime (including
OpenCode free-tier models, BeatAI models, and local Ollama models bridged by
OpenCode) with zero Codify API key required.
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from engine.cli_provider import (
    ANSI_RE,
    DEFAULT_TURN_TIMEOUT_S,
    MODELS_TIMEOUT_S,
    NO_BUILTIN_TOOLS_PREFACE,
    extract_tool_reply,
    find_cli_binary,
    format_completion_prompt,
    format_tool_turn_prompt,
    spawn_guarded_cli,
)
from engine.providers import BaseProvider, ProviderError, redact_secrets
from engine.toolcall import ToolReply, ToolSpec

#: Environment variable that overrides the `opencode` binary path. An empty string
#: pins OpenCode CLI off (used by `tests/hermetic.py` so unit tests never reach
#: a developer's real `opencode` installation).
OPENCODE_BIN_ENV = "CODIFY_OPENCODE_BIN"

_EXTRA_CANDIDATES: tuple[Path, ...] = (
    Path.home() / ".opencode" / "bin" / "opencode",
    Path.home() / ".local" / "bin" / "opencode",
    Path("/usr/local/bin/opencode"),
    Path("/usr/bin/opencode"),
)

_PROVIDER_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: Stay safely below Linux MAX_ARG_STRLEN (128 KiB per argv entry).
_MAX_PROMPT_BYTES = 110_000
#: Ephemeral toolless agent injected via `OPENCODE_CONFIG_CONTENT` (zero disk writes).
_CODIFY_AGENT_NAME = "codify_raw"
#: Abort early when OpenCode schedules a long internal retry backoff instead of hanging.
_LONG_RETRY_MS = 15_000


def _load_opencode_mcp_names() -> list[str]:
    """Read configured MCP server names from `~/.config/opencode/{opencode,config}.json` (read-only).

    Only server names are read so Codify can disable them via `OPENCODE_CONFIG_CONTENT`
    for headless turns (preventing 30k+ token MCP schema bloat and background server spawns).
    """
    names: set[str] = set()
    for cfg_path in (
        Path.home() / ".config" / "opencode" / "opencode.json",
        Path.home() / ".config" / "opencode" / "config.json",
    ):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        mcp = data.get("mcp")
        if not isinstance(mcp, dict):
            continue
        servers = mcp.get("servers") if isinstance(mcp.get("servers"), dict) else mcp
        if not isinstance(servers, dict):
            continue
        for key, val in servers.items():
            if isinstance(key, str) and key.strip() and isinstance(val, dict):
                names.add(key.strip())
    return sorted(names)


def build_isolated_opencode_config(
    mcp_names: list[str] | None = None,
    *,
    include_agent: bool = True,
) -> str:
    """Build inline JSON for `OPENCODE_CONFIG_CONTENT` that isolates headless Codify turns.

    - Disables user global MCP servers so `opencode` neither spawns them nor bloats prompts.
    - Defines a toolless `codify_raw` primary agent (`permission: {"*": "deny"}`) so OpenCode
      never runs its own built-in tools or blocks on interactive `.env` permission prompts.
    """
    cfg: dict[str, Any] = {}
    cleaned_mcps = [n.strip() for n in (mcp_names or []) if isinstance(n, str) and n.strip()]
    if cleaned_mcps:
        cfg["mcp"] = {"servers": {name: {"disabled": True} for name in cleaned_mcps}}
    if include_agent:
        cfg["agent"] = {
            _CODIFY_AGENT_NAME: {
                "mode": "primary",
                "prompt": NO_BUILTIN_TOOLS_PREFACE,
                "permission": {"*": "deny"},
            }
        }
    return json.dumps(cfg, separators=(",", ":"))


def find_opencode_binary() -> str | None:
    """Resolve the `opencode` CLI executable, honoring `CODIFY_OPENCODE_BIN`."""
    return find_cli_binary(OPENCODE_BIN_ENV, "opencode", _EXTRA_CANDIDATES)


def _load_opencode_config_models() -> dict[str, dict[str, Any]]:
    """Read optional model metadata from `~/.config/opencode/{opencode,config}.json` (read-only)."""
    out: dict[str, dict[str, Any]] = {}
    for cfg_path in (
        Path.home() / ".config" / "opencode" / "opencode.json",
        Path.home() / ".config" / "opencode" / "config.json",
    ):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        provs = data.get("providers") or data.get("provider")
        if not isinstance(provs, dict):
            continue
        for prov_key, prov_cfg in provs.items():
            if not isinstance(prov_cfg, dict):
                continue
            p_name = str(prov_key or prov_cfg.get("name") or "").strip()
            mod_map = prov_cfg.get("models")
            if not p_name or not isinstance(mod_map, dict):
                continue
            for m_key, m_cfg in mod_map.items():
                if not isinstance(m_cfg, dict):
                    continue
                slug = str(m_cfg.get("modelID") or m_cfg.get("id") or m_key or "").strip()
                if not slug:
                    continue
                mid = f"{p_name}/{slug}"
                raw_limit = m_cfg.get("limit")
                limit: dict[str, Any] = raw_limit if isinstance(raw_limit, dict) else {}
                ctx = limit.get("context")
                out[mid] = {
                    "name": str(m_cfg.get("name") or slug).strip(),
                    "context_tokens": int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None,
                }
    return out


def parse_models_output(
    raw_output: str,
    config_meta: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Parse `opencode models` stdout (`provider/model-id`, one per line)."""
    cleaned = ANSI_RE.sub("", raw_output or "")
    meta_map = config_meta if isinstance(config_meta, dict) else {}
    models: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(prov_prefix: str, slug: str) -> None:
        mid = f"{prov_prefix}/{slug}"
        if mid in seen:
            return
        seen.add(mid)
        meta = meta_map.get(mid) or {}
        short_slug = slug.split("/")[-1] if "/" in slug else slug
        cfg_name = str(meta.get("name") or "").strip()
        display_base = cfg_name if (cfg_name and cfg_name != slug) else short_slug
        display_name = f"{display_base} ({prov_prefix})"
        ctx = meta.get("context_tokens")
        models.append(
            {
                "id": mid,
                "name": display_name,
                "provider": "opencode_cli",
                "protocol": "opencode_cli",
                "description": f"opencode_cli · {mid}",
                "created": None,
                "supports_chat": True,
                "context_tokens": int(ctx) if isinstance(ctx, int) and ctx > 0 else None,
            }
        )

    for raw_line in cleaned.splitlines():
        line = raw_line.rsplit("\r", 1)[-1].strip()
        if not line or "/" not in line or " " in line:
            continue
        if line.startswith(("-", "#", "[", "{", "http://", "https://")):
            continue
        prov_prefix, slug = line.split("/", 1)
        prov_prefix = prov_prefix.strip()
        slug = slug.strip()
        if not prov_prefix or not slug or not _PROVIDER_PREFIX_RE.match(prov_prefix):
            continue
        _add(prov_prefix, slug)

    for mid in meta_map:
        if "/" in mid and mid not in seen:
            p, s = mid.split("/", 1)
            _add(p.strip(), s.strip())

    return models


def list_models(timeout_s: float = MODELS_TIMEOUT_S) -> list[dict[str, Any]]:
    """Run `opencode models` under `spawn_guard` and return live discovered models."""
    binary = find_opencode_binary()
    if not binary:
        raise ProviderError(
            "provider_unreachable",
            "opencode CLI not found on PATH — install OpenCode CLI and run `opencode auth login`",
        )
    mcp_names = [] if find_cli_override_active() else _load_opencode_mcp_names()
    extra_env = (
        {"OPENCODE_CONFIG_CONTENT": build_isolated_opencode_config(mcp_names, include_agent=False)}
        if mcp_names
        else None
    )
    with tempfile.TemporaryDirectory(prefix="codify-opencode-models-") as scratch:
        rc, lines, stderr = spawn_guarded_cli(
            [binary, "models"],
            cwd=scratch,
            provider_label="opencode_cli",
            timeout_s=timeout_s,
            extra_env=extra_env,
        )
    raw = "\n".join(lines)
    if rc != 0:
        detail = redact_secrets(stderr or raw or f"exit code {rc}")
        lowered = detail.lower()
        if any(tok in lowered for tok in ("login", "sign in", "unauthenticated", "auth", "credentials")):
            raise ProviderError(
                "provider_http",
                "OpenCode CLI is not signed in — run `opencode auth login` in a terminal",
                status=401,
            )
        raise ProviderError("provider_unreachable", f"opencode models failed (rc={rc}): {detail[:240]}")
    # Only merge user ~/.config/opencode metadata when not pinned to a test fake binary.
    cfg_meta = _load_opencode_config_models() if not find_cli_override_active() else None
    return parse_models_output(raw, config_meta=cfg_meta)


def find_cli_override_active() -> bool:
    import os

    return bool((os.environ.get(OPENCODE_BIN_ENV) or "").strip())


def _clip_argv_prompt(prompt: str) -> str:
    encoded = prompt.encode("utf-8")
    if len(encoded) <= _MAX_PROMPT_BYTES:
        return prompt
    head_len = _MAX_PROMPT_BYTES // 3
    tail_len = _MAX_PROMPT_BYTES - head_len - 64
    head = encoded[:head_len].decode("utf-8", errors="ignore")
    tail = encoded[-tail_len:].decode("utf-8", errors="ignore")
    return f"{head}\n\n[… truncated middle to fit CLI argv limit …]\n\n{tail}"


class OpenCodeCliProvider(BaseProvider):
    """Codify provider adapter backed by the local `opencode` CLI (`opencode run --standalone --format json`)."""

    def __init__(self, *, timeout_s: float = DEFAULT_TURN_TIMEOUT_S) -> None:
        self._timeout_s = timeout_s

    @property
    def supports_tools(self) -> bool:
        return True

    def _run_turn_sync(
        self,
        prompt: str,
        model: str,
        *,
        stream_text_deltas: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        binary = find_opencode_binary()
        if not binary:
            raise ProviderError(
                "provider_unreachable",
                "opencode CLI not found on PATH — install OpenCode CLI and run `opencode auth login`",
            )
        clean_model = (model or "").strip()
        if not clean_model:
            raise ProviderError("provider_bad_response", "opencode_cli requires a model id")

        safe_prompt = _clip_argv_prompt(prompt)
        mcp_names = [] if find_cli_override_active() else _load_opencode_mcp_names()
        extra_env = {
            "OPENCODE_CONFIG_CONTENT": build_isolated_opencode_config(mcp_names, include_agent=True),
        }
        argv = [
            binary,
            "run",
            "--standalone",
            "--format",
            "json",
            "--archived",
            "--agent",
            _CODIFY_AGENT_NAME,
            "--model",
            clean_model,
            "--",
            safe_prompt,
        ]

        accumulated: list[str] = []
        usage_totals: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
        }
        error_info: dict[str, Any] | None = None
        early_stop = threading.Event()

        def _on_line(line: str) -> None:
            nonlocal error_info
            stripped = ANSI_RE.sub("", line).strip()
            if not stripped.startswith("{"):
                return
            try:
                ev = json.loads(stripped)
            except ValueError:
                return
            if not isinstance(ev, dict):
                return
            etype = str(ev.get("type") or "").strip().lower()
            raw_part = ev.get("part")
            part: dict[str, Any] = raw_part if isinstance(raw_part, dict) else {}

            if etype in ("text", "text_delta", "text-delta"):
                txt = part.get("text") if isinstance(part.get("text"), str) else ev.get("text") or ev.get("delta")
                if isinstance(txt, str) and txt:
                    accumulated.append(txt)
                    if stream_text_deltas and self.on_delta is not None:
                        self.on_delta("".join(accumulated))
            elif etype in ("step_finish", "step-finish"):
                raw_tokens = part.get("tokens")
                tokens = raw_tokens if isinstance(raw_tokens, dict) else ev.get("tokens")
                if isinstance(tokens, dict):
                    usage_totals["input_tokens"] += int(tokens.get("input") or 0)
                    usage_totals["output_tokens"] += int(tokens.get("output") or 0)
                    raw_cache = tokens.get("cache")
                    cache: dict[str, Any] = raw_cache if isinstance(raw_cache, dict) else {}
                    usage_totals["cache_read_tokens"] += int(cache.get("read") or 0)
                    usage_totals["cache_write_tokens"] += int(cache.get("write") or 0)
            elif etype == "error":
                raw_err = ev.get("error")
                err: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {}
                msg = str(err.get("message") or ev.get("message") or "opencode error").strip()
                status_raw = err.get("status")
                status_code = int(status_raw) if isinstance(status_raw, int) else None
                error_info = {"message": msg, "status": status_code, "kind": str(err.get("type") or "")}
                early_stop.set()
            elif etype == "retry":
                raw_retry_err = ev.get("error")
                retry_err: dict[str, Any] = raw_retry_err if isinstance(raw_retry_err, dict) else {}
                kind = str(retry_err.get("type") or "")
                msg = str(retry_err.get("message") or ev.get("message") or "opencode retry").strip()
                status_raw = retry_err.get("status")
                status_code = int(status_raw) if isinstance(status_raw, int) else None
                retry_after_raw = ev.get("retryAfterMs")
                retry_after_ms = int(retry_after_raw) if isinstance(retry_after_raw, (int, float)) else 0
                lowered_kind = kind.lower()
                lowered_msg = msg.lower()
                is_limit = (
                    status_code == 429
                    or "limit" in lowered_kind
                    or "rate limit" in lowered_msg
                    or "free usage limit" in lowered_msg
                )
                if is_limit or status_code in (401, 403, 404) or retry_after_ms >= _LONG_RETRY_MS:
                    error_info = {
                        "message": msg,
                        "status": status_code or (429 if is_limit else None),
                        "kind": kind,
                    }
                    early_stop.set()

        with tempfile.TemporaryDirectory(prefix="codify-opencode-turn-") as scratch:
            rc, lines, stderr = spawn_guarded_cli(
                argv,
                cwd=scratch,
                provider_label="opencode_cli",
                stdin_bytes=None,
                timeout_s=self._timeout_s,
                on_stdout_line=_on_line,
                cancel_event=cancel_event,
                early_stop=early_stop,
                extra_env=extra_env,
            )

        if cancel_event is not None and cancel_event.is_set():
            return {"response": "", "usage": {}}

        if error_info is not None:
            msg = redact_secrets(str(error_info["message"]))
            status_code = error_info.get("status")
            kind = str(error_info.get("kind") or "").lower()
            lowered = msg.lower()
            if (
                status_code == 401
                or (status_code is None and "auth" in kind)
                or any(tok in lowered for tok in ("login", "unauthenticated", "api key"))
            ):
                raise ProviderError("provider_http", f"opencode_cli auth error: {msg[:260]}", status=401)
            raise ProviderError("provider_http", f"opencode_cli error: {msg[:280]}", status=status_code)

        response_text = "".join(accumulated).strip()
        if rc != 0 and not response_text:
            detail = redact_secrets(stderr or "\n".join(lines[-5:]) or f"exit code {rc}")
            raise ProviderError("provider_http", f"opencode_cli failed (rc={rc}): {detail[:260]}")
        if not response_text:
            detail = redact_secrets(stderr or "\n".join(lines[-5:]) or "no text event emitted")
            raise ProviderError("provider_bad_response", f"opencode_cli returned an empty reply: {detail[:240]}")

        usage_obj: dict[str, Any] = {
            **usage_totals,
            "total_tokens": usage_totals["input_tokens"] + usage_totals["output_tokens"],
        }
        if usage_obj["total_tokens"] > 0 or usage_obj["cache_read_tokens"] > 0:
            self._report_usage("opencode_cli", {"usage": usage_obj})

        return {"response": response_text, "usage": usage_obj}

    async def _run_turn(self, prompt: str, model: str, *, stream_text_deltas: bool = True) -> dict[str, Any]:
        cancel_event = threading.Event()
        try:
            return await asyncio.to_thread(
                self._run_turn_sync,
                prompt,
                model,
                stream_text_deltas=stream_text_deltas,
                cancel_event=cancel_event,
            )
        except asyncio.CancelledError:
            cancel_event.set()
            raise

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
        result = await self._run_turn(prompt, model, stream_text_deltas=json_schema is None)
        return str(result.get("response") or "")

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
        result = await self._run_turn(prompt, model, stream_text_deltas=False)
        reply = extract_tool_reply(None, str(result.get("response") or ""), tools, id_prefix="oc")
        if not reply.tool_calls and reply.text and self.on_delta is not None:
            self.on_delta(reply.text)
        return reply
