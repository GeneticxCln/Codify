"""Claude Code local CLI (`claude`) provider adapter and live auth/model discovery.

Invokes the user's installed `claude` CLI (`claude auth status` and
`claude --print --output-format stream-json --verbose --tools "" --setting-sources ""`)
through `engine/cli_provider.py` (`spawn_guarded_cli` / `engine/spawn_guard.py`)
inside an empty ephemeral temp directory with prompts delivered strictly on stdin
so Codify retains sole authority over workspace files, sandbox commands, and
approval gates (docs/00 §6.2, §6.6).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
from pathlib import Path
from typing import Any

from engine.cli_provider import (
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

#: Environment variable that overrides the `claude` binary path. An empty string
#: pins Claude CLI off (used by `tests/hermetic.py` so unit tests never reach
#: a developer's real `claude` installation).
CLAUDE_BIN_ENV = "CODIFY_CLAUDE_BIN"

_EXTRA_CANDIDATES: tuple[Path, ...] = (
    Path.home() / ".local" / "bin" / "claude",
    Path.home() / ".claude" / "local" / "claude",
    Path("/usr/local/bin/claude"),
    Path("/usr/bin/claude"),
)

#: Documented Claude Code CLI model resolution aliases (`claude --help`:
#: "Use an alias for the latest model (e.g. 'sonnet' or 'opus')"). Always
#: resolved live by the user's `claude` CLI rather than pinning dated versions.
_CLAUDE_CLI_ALIASES: tuple[tuple[str, str], ...] = (
    ("sonnet", "Claude Sonnet (latest alias)"),
    ("opus", "Claude Opus (latest alias)"),
    ("haiku", "Claude Haiku (latest alias)"),
)


def find_claude_binary() -> str | None:
    """Resolve the `claude` CLI executable, honoring `CODIFY_CLAUDE_BIN`."""
    return find_cli_binary(CLAUDE_BIN_ENV, "claude", _EXTRA_CANDIDATES)


def list_models(timeout_s: float = MODELS_TIMEOUT_S) -> list[dict[str, Any]]:
    """Verify local Claude Code auth via `claude auth status` and expose live CLI aliases."""
    binary = find_claude_binary()
    if not binary:
        raise ProviderError(
            "provider_unreachable",
            "claude CLI not found on PATH — install Claude Code CLI and run `claude auth login`",
        )
    with tempfile.TemporaryDirectory(prefix="codify-claude-auth-") as scratch:
        rc, lines, stderr = spawn_guarded_cli(
            [binary, "auth", "status"],
            cwd=scratch,
            provider_label="claude_cli",
            timeout_s=timeout_s,
        )
    raw = "\n".join(lines).strip()
    status_obj: dict[str, Any] | None = None
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                status_obj = parsed
        except ValueError:
            status_obj = None

    if status_obj is not None:
        if not status_obj.get("loggedIn"):
            raise ProviderError(
                "provider_http",
                "Claude Code CLI is not signed in — run `claude auth login` in a terminal",
                status=401,
            )
    elif rc != 0:
        detail = redact_secrets(stderr or raw or f"exit code {rc}")
        lowered = detail.lower()
        if any(tok in lowered for tok in ("login", "sign in", "unauthenticated", "auth")):
            raise ProviderError(
                "provider_http",
                "Claude Code CLI is not signed in — run `claude auth login` in a terminal",
                status=401,
            )
        raise ProviderError("provider_unreachable", f"claude auth status failed (rc={rc}): {detail[:240]}")

    return [
        {
            "id": alias,
            "name": display_name,
            "provider": "claude_cli",
            "protocol": "claude_cli",
            "description": f"claude_cli · {display_name}",
            "created": None,
            "supports_chat": True,
            "context_tokens": None,
        }
        for alias, display_name in _CLAUDE_CLI_ALIASES
    ]


class ClaudeCliProvider(BaseProvider):
    """Codify provider adapter backed by the local `claude` CLI (`--print --output-format stream-json`)."""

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
        binary = find_claude_binary()
        if not binary:
            raise ProviderError(
                "provider_unreachable",
                "claude CLI not found on PATH — install Claude Code CLI and run `claude auth login`",
            )
        clean_model = (model or "").strip()
        if not clean_model:
            raise ProviderError("provider_bad_response", "claude_cli requires a model id")

        argv = [
            binary,
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--tools",
            "",
            "--setting-sources",
            "",
            "--model",
            clean_model,
        ]
        effort = (thinking_effort or "").strip().lower()
        if effort in VALID_EFFORTS:
            argv.extend(["--effort", effort])
        if json_schema is not None:
            argv.extend(["--json-schema", json.dumps(json_schema, separators=(",", ":"))])

        accumulated: list[str] = []
        result_obj: dict[str, Any] | None = None

        def _on_line(line: str) -> None:
            nonlocal result_obj
            stripped = line.strip()
            if not stripped.startswith("{"):
                return
            try:
                ev = json.loads(stripped)
            except ValueError:
                return
            if not isinstance(ev, dict):
                return
            etype = ev.get("type")
            if etype == "assistant":
                msg = ev.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                    chunks = [
                        str(block.get("text") or "")
                        for block in msg["content"]
                        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
                    ]
                    if chunks:
                        joined = "".join(chunks)
                        accumulated.append(joined)
                        if stream_text_deltas and self.on_delta is not None:
                            self.on_delta("".join(accumulated))
            elif etype == "result":
                result_obj = ev

        with tempfile.TemporaryDirectory(prefix="codify-claude-turn-") as scratch:
            rc, lines, stderr = spawn_guarded_cli(
                argv,
                cwd=scratch,
                provider_label="claude_cli",
                stdin_bytes=(prompt + "\n").encode("utf-8"),
                timeout_s=self._timeout_s,
                on_stdout_line=_on_line,
                cancel_event=cancel_event,
            )

        if cancel_event is not None and cancel_event.is_set():
            return {"result": "", "structured_output": None}

        if result_obj is None:
            for line in reversed(lines):
                stripped = line.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(parsed, dict) and parsed.get("type") == "result":
                    result_obj = parsed
                    break

        if result_obj is None:
            detail = redact_secrets(stderr or "\n".join(lines[-5:]) or f"exit code {rc}")
            raise ProviderError("provider_bad_response", f"claude_cli returned no result envelope: {detail[:240]}")

        is_error = bool(result_obj.get("is_error"))
        if is_error or rc != 0:
            err_msg = redact_secrets(
                str(result_obj.get("result") or result_obj.get("error") or stderr or f"exit code {rc}")
            )
            lowered = err_msg.lower()
            if any(tok in lowered for tok in ("authenticate", "login", "sign in", "unauthenticated", "oauth")):
                raise ProviderError(
                    "provider_http",
                    "Claude Code CLI is not signed in — run `claude auth login` in a terminal",
                    status=401,
                )
            raise ProviderError("provider_http", f"claude_cli error: {err_msg[:280]}")

        self._report_usage("claude_cli", result_obj)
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
        return str(result.get("result") or "")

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
        reply = extract_tool_reply(
            result.get("structured_output"),
            str(result.get("result") or ""),
            tools,
            id_prefix="cl",
        )
        if not reply.tool_calls and reply.text and self.on_delta is not None:
            self.on_delta(reply.text)
        return reply
