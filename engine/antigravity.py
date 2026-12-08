"""Google Antigravity (`agy` CLI) provider adapter and live model discovery.

Invokes the documented, sanctioned `agy` CLI (`agy models` and
`agy --input-format stream-json --output-format stream-json`) through
`engine/cli_provider.py` (`spawn_guarded_cli` / `engine/spawn_guard.py`) inside
an empty temporary directory so Codify retains sole authority over workspace
files, sandbox commands, and approval gates (docs/00 §6.2, §6.6).
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import threading
from typing import Any

from engine.cli_provider import (
    ANSI_RE,
    DEFAULT_TURN_TIMEOUT_S,
    MODELS_TIMEOUT_S,
    VALID_EFFORTS,
    extract_tool_reply,
    find_cli_binary,
    format_completion_prompt,
    format_tool_turn_prompt,
    spawn_guarded_cli,
    tool_reply_json_schema,
)
from engine.providers import BaseProvider, ProviderError, redact_secrets
from engine.toolcall import ToolReply, ToolSpec

#: Environment variable that overrides the `agy` binary path. An empty string
#: pins Antigravity CLI off (used by `tests/hermetic.py` so unit tests never
#: reach a developer's real `agy` login).
AGY_BIN_ENV = "CODIFY_AGY_BIN"

#: Ephemeral per-session settings passed to `agy --settings` (never saved).
_STRICT_SETTINGS_JSON = '{"toolPermission":"strict"}'

_MODEL_LINE_RE = re.compile(r"^\s*([a-z0-9][a-z0-9._-]{1,120})(?:\t+|\s{2,})(.+?)\s*$")


def find_agy_binary() -> str | None:
    """Resolve the `agy` CLI executable, honoring `CODIFY_AGY_BIN`."""
    return find_cli_binary(AGY_BIN_ENV, "agy")


def _extract_tool_reply(
    structured: Any,
    fallback_text: str,
    tools: list[ToolSpec],
) -> ToolReply:
    """Validate an Antigravity structured JSON tool reply against Codify's offered `tools`."""
    return extract_tool_reply(structured, fallback_text, tools, id_prefix="agy")


def parse_models_output(raw_output: str) -> list[dict[str, Any]]:
    """Parse `agy models` stdout (after stripping ANSI escapes and spinner carriage returns)."""
    cleaned = ANSI_RE.sub("", raw_output)
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_line in cleaned.splitlines():
        segment = raw_line.rsplit("\r", 1)[-1].strip()
        if not segment:
            continue
        match = _MODEL_LINE_RE.match(segment)
        if not match:
            continue
        model_id = match.group(1).strip()
        display_name = match.group(2).strip()
        if model_id in seen:
            continue
        seen.add(model_id)
        models.append(
            {
                "id": model_id,
                "name": display_name or model_id,
                "provider": "antigravity",
                "protocol": "antigravity",
                "description": f"antigravity · {display_name}" if display_name != model_id else "antigravity",
                "created": None,
                "supports_chat": True,
                "context_tokens": None,
            }
        )
    return models


def list_models(timeout_s: float = MODELS_TIMEOUT_S) -> list[dict[str, Any]]:
    """Run `agy models` under `spawn_guard` and return live discovered models."""
    binary = find_agy_binary()
    if not binary:
        raise ProviderError(
            "provider_unreachable",
            "agy CLI not found on PATH — install Antigravity CLI and run `agy` to sign in",
        )
    with tempfile.TemporaryDirectory(prefix="codify-agy-models-") as scratch:
        rc, lines, stderr = spawn_guarded_cli(
            [binary, "models"],
            cwd=scratch,
            provider_label="antigravity",
            timeout_s=timeout_s,
        )
    raw = "\n".join(lines)
    if rc != 0:
        detail = redact_secrets(stderr or raw or f"exit code {rc}")
        lowered = detail.lower()
        if any(tok in lowered for tok in ("login", "sign in", "unauthenticated", "auth", "credentials")):
            raise ProviderError(
                "provider_http",
                "Antigravity CLI is not signed in — run `agy` in a terminal to authenticate",
                status=401,
            )
        raise ProviderError("provider_unreachable", f"agy models failed (rc={rc}): {detail[:240]}")
    return parse_models_output(raw)


class AntigravityProvider(BaseProvider):
    """Codify provider adapter backed by the local `agy` CLI (`--input-format stream-json`)."""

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
        json_schema: dict[str, Any] | None = None,
        thinking_effort: str | None = None,
        stream_text_deltas: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        binary = find_agy_binary()
        if not binary:
            raise ProviderError(
                "provider_unreachable",
                "agy CLI not found on PATH — install Antigravity CLI and run `agy` to sign in",
            )
        clean_model = (model or "").strip()
        if not clean_model:
            raise ProviderError("provider_bad_response", "antigravity requires a model id")

        with tempfile.TemporaryDirectory(prefix="codify-agy-turn-") as scratch:
            argv = [
                binary,
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--disable-slash-commands",
                "--model",
                clean_model,
                "--print-timeout",
                f"{max(5, int(self._timeout_s))}s",
                "--settings",
                _STRICT_SETTINGS_JSON,
            ]
            effort = (thinking_effort or "").strip().lower()
            if effort in VALID_EFFORTS and not clean_model.lower().endswith(f"-{effort}"):
                argv.extend(["--effort", effort])
            if json_schema is not None:
                argv.extend(["--json-schema", json.dumps(json_schema, separators=(",", ":"))])

            stdin_payload = (json.dumps({"event": "user", "message": {"content": prompt}}) + "\n").encode("utf-8")
            accumulated: list[str] = []
            result_obj: dict[str, Any] | None = None

            def _on_line(line: str) -> None:
                nonlocal result_obj
                stripped = line.strip()
                if not stripped or not stripped.startswith("{"):
                    return
                try:
                    ev = json.loads(stripped)
                except ValueError:
                    return
                if not isinstance(ev, dict):
                    return
                kind = ev.get("event")
                if kind == "step_update":
                    su = ev.get("step_update")
                    if isinstance(su, dict) and su.get("step_type") == "agent_response":
                        delta = su.get("text_delta")
                        if isinstance(delta, str) and delta:
                            accumulated.append(delta)
                            if stream_text_deltas and self.on_delta is not None:
                                self.on_delta("".join(accumulated))
                elif kind == "result":
                    res = ev.get("result")
                    if isinstance(res, dict):
                        result_obj = res

            rc, lines, stderr = spawn_guarded_cli(
                argv,
                cwd=scratch,
                provider_label="antigravity",
                stdin_bytes=stdin_payload,
                timeout_s=self._timeout_s,
                on_stdout_line=_on_line,
                cancel_event=cancel_event,
            )
        if cancel_event is not None and cancel_event.is_set():
            return {"status": "CANCELLED", "response": ""}

        if result_obj is None:
            for line in reversed(lines):
                stripped = line.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("result"), dict):
                        result_obj = parsed["result"]
                        break
                    if "status" in parsed and "response" in parsed:
                        result_obj = parsed
                        break

        if result_obj is None:
            detail = redact_secrets(stderr or "\n".join(lines[-5:]) or f"exit code {rc}")
            raise ProviderError("provider_bad_response", f"antigravity returned no result envelope: {detail[:240]}")

        status = str(result_obj.get("status") or "").upper()
        if status != "SUCCESS" or rc != 0:
            err_msg = redact_secrets(
                str(result_obj.get("error") or stderr or f"status={status or 'unknown'} rc={rc}")
            )
            lowered = err_msg.lower()
            if any(tok in lowered for tok in ("login", "sign in", "unauthenticated", "auth", "credentials")):
                raise ProviderError(
                    "provider_http",
                    "Antigravity CLI is not signed in — run `agy` in a terminal to authenticate",
                    status=401,
                )
            raise ProviderError("provider_http", f"antigravity error: {err_msg[:280]}")

        self._report_usage("antigravity", result_obj)
        return result_obj

    async def _run_turn(
        self,
        prompt: str,
        model: str,
        *,
        json_schema: dict[str, Any] | None = None,
        thinking_effort: str | None = None,
        stream_text_deltas: bool = True,
    ) -> dict[str, Any]:
        cancel_event = threading.Event()
        try:
            return await asyncio.to_thread(
                self._run_turn_sync,
                prompt,
                model,
                json_schema=json_schema,
                thinking_effort=thinking_effort,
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
        result = await self._run_turn(
            prompt,
            model,
            json_schema=json_schema,
            thinking_effort=thinking_effort,
            stream_text_deltas=True,
        )
        if json_schema is not None and result.get("structured_output") is not None:
            return json.dumps(result["structured_output"], ensure_ascii=False)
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
        schema = tool_reply_json_schema(tools)
        result = await self._run_turn(
            prompt,
            model,
            json_schema=schema,
            thinking_effort=thinking_effort,
            stream_text_deltas=False,
        )
        reply = _extract_tool_reply(
            result.get("structured_output"),
            str(result.get("response") or ""),
            tools,
        )
        if not reply.tool_calls and reply.text and self.on_delta is not None:
            self.on_delta(reply.text)
        return reply
