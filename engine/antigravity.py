"""Google Antigravity (`agy` CLI) provider adapter and live model discovery.

Invokes the documented, sanctioned `agy` CLI (`agy models` and
`agy --input-format stream-json --output-format stream-json`) as a guarded
subprocess (`engine/spawn_guard.py`) inside an empty temporary directory so
Codify retains sole authority over workspace files, sandbox commands, and
approval gates (docs/00 §6.2, §6.6).

Design invariants:
- No credentials scraped from `~/.gemini/`; relies strictly on the user's own
  local `agy` login.
- Prompts travel over stdin NDJSON (`{"event":"user","message":{"content":...}}`),
  never on argv (avoiding OS `ARG_MAX` limits and `ps` exposure).
- Every subprocess runs in a fresh empty temporary `cwd` with
  `--disable-slash-commands`, `--settings '{"toolPermission":"strict"}'`, and
  never `--dangerously-skip-permissions`.
- Full `complete()` (all 8 pipeline roles + chat) and `complete_with_tools()`
  (Conductor + all Codify skills via `--json-schema` validated against offered
  `ToolSpec`s).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from engine.providers import BaseProvider, ProviderError, redact_secrets
from engine.replies import extract_json
from engine.sandbox import SandboxService
from engine.spawn_guard import guarded_argv, guarded_env
from engine.toolcall import ToolCall, ToolReply, ToolSpec, coerce_arguments, synth_call_id

#: Environment variable that overrides the `agy` binary path. An empty string
#: pins Antigravity CLI off (used by `tests/hermetic.py` so unit tests never
#: reach a developer's real `agy` login).
AGY_BIN_ENV = "CODIFY_AGY_BIN"

#: Ephemeral per-session settings passed to `agy --settings` (never saved).
_STRICT_SETTINGS_JSON = '{"toolPermission":"strict"}'

#: Default wall-clock cap for a single completion turn (seconds).
DEFAULT_TURN_TIMEOUT_S = 180.0
MODELS_TIMEOUT_S = 8.0
_MAX_STDERR_BYTES = 16_384

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MODEL_LINE_RE = re.compile(r"^\s*([a-z0-9][a-z0-9._-]{1,120})(?:\t+|\s{2,})(.+?)\s*$")
_VALID_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high"})

_NO_BUILTIN_TOOLS_PREFACE = (
    "You are acting solely as a stateless language model backend for Codify. "
    "Do NOT invoke any Antigravity built-in file, shell, browser, web, or subagent tools. "
    "Respond directly using only the prompt and context provided below."
)


def find_agy_binary() -> str | None:
    """Resolve the `agy` CLI executable, honoring `CODIFY_AGY_BIN`.

    If `CODIFY_AGY_BIN` is set to an empty string (or whitespace), discovery is
    deliberately disabled (hermetic tests). If set to a path, that exact path
    is returned when it exists. Otherwise searches `PATH` via `shutil.which`.
    """
    override = os.environ.get(AGY_BIN_ENV)
    if override is not None:
        cleaned = override.strip()
        if not cleaned:
            return None
        return cleaned if Path(cleaned).exists() else shutil.which(cleaned)
    return shutil.which("agy")


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """Terminate the spawned session leader's whole process group cleanly.

    Delegates group signalling to `SandboxService._kill_group` so leadership
    checks (`group == os.getpgrp()`) live in one allowlisted place.
    """
    SandboxService._kill_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=1.5)
        return
    except subprocess.TimeoutExpired:
        pass
    SandboxService._kill_group(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _spawn_agy(
    argv: list[str],
    *,
    cwd: str,
    stdin_bytes: bytes | None = None,
    timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
    on_stdout_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[int, list[str], str]:
    """Run one guarded `agy` subprocess in `cwd`, streaming stdout lines within `timeout_s`.

    This is the sole `subprocess.Popen` site for Antigravity, registered in
    `GUARDED_SPAWN_SITES` (`tests/test_no_unguarded_spawns.py`).
    """
    if cancel_event is not None and cancel_event.is_set():
        return -15, [], "cancelled"

    proc = subprocess.Popen(  # noqa: S603
        guarded_argv(argv),
        cwd=cwd,
        env=guarded_env(dict(os.environ)),
        stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    stdout_lines: list[str] = []
    stderr_chunks: list[bytes] = []
    done_event = threading.Event()
    fired_timeout = threading.Event()
    fired_cancel = threading.Event()

    def _watch_timeout() -> None:
        if not done_event.wait(timeout_s):
            fired_timeout.set()
            _kill_group(proc)

    def _watch_cancel() -> None:
        if cancel_event is None:
            return
        while not done_event.is_set():
            if cancel_event.wait(0.05):
                fired_cancel.set()
                _kill_group(proc)
                return

    def _drain_stderr() -> None:
        pipe = proc.stderr
        if pipe is None:
            return
        kept = 0
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            if kept < _MAX_STDERR_BYTES:
                take = chunk[: _MAX_STDERR_BYTES - kept]
                stderr_chunks.append(take)
                kept += len(take)

    def _write_stdin() -> None:
        if stdin_bytes is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin_bytes)
            proc.stdin.flush()
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    timer_thread = threading.Thread(target=_watch_timeout, daemon=True)
    cancel_thread = threading.Thread(target=_watch_cancel, daemon=True) if cancel_event is not None else None
    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stdin_thread = threading.Thread(target=_write_stdin, daemon=True)
    timer_thread.start()
    if cancel_thread is not None:
        cancel_thread.start()
    stderr_thread.start()
    stdin_thread.start()

    try:
        stdout_pipe = proc.stdout
        if stdout_pipe is not None:
            for raw_line in stdout_pipe:
                text_line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                stdout_lines.append(text_line)
                if on_stdout_line is not None:
                    with contextlib.suppress(Exception):
                        on_stdout_line(text_line)
        rc = proc.wait()
    except BaseException:
        done_event.set()
        _kill_group(proc)
        raise
    finally:
        done_event.set()
        timer_thread.join(timeout=1.0)
        if cancel_thread is not None:
            cancel_thread.join(timeout=1.0)
        stderr_thread.join(timeout=1.0)
        stdin_thread.join(timeout=1.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    if fired_cancel.is_set() or (cancel_event is not None and cancel_event.is_set()):
        return rc, stdout_lines, "cancelled"
    if fired_timeout.is_set():
        raise ProviderError(
            "provider_unreachable",
            f"antigravity CLI timed out after {timeout_s:.0f}s",
        )
    return rc, stdout_lines, stderr_text


def parse_models_output(raw_output: str) -> list[dict[str, Any]]:
    """Parse `agy models` stdout (after stripping ANSI escapes and spinner carriage returns)."""
    cleaned = _ANSI_RE.sub("", raw_output)
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_line in cleaned.splitlines():
        # Spinner frames overwrite the same line with `\r`; keep only the final segment.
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
        rc, lines, stderr = _spawn_agy([binary, "models"], cwd=scratch, timeout_s=timeout_s)
    combined = "\n".join(lines)
    if rc != 0:
        detail = redact_secrets(stderr or combined or f"exit code {rc}")
        lowered = detail.lower()
        if any(tok in lowered for tok in ("login", "sign in", "unauthenticated", "auth", "credentials")):
            raise ProviderError(
                "provider_http",
                "Antigravity CLI is not signed in — run `agy` in a terminal to authenticate",
                status=401,
            )
        raise ProviderError("provider_unreachable", f"agy models failed: {detail[:240]}")
    return parse_models_output(combined)


def _format_completion_prompt(system_prompt: str, user_prompt: str) -> str:
    parts = [_NO_BUILTIN_TOOLS_PREFACE]
    if system_prompt.strip():
        parts.append(f"<system_instructions>\n{system_prompt.strip()}\n</system_instructions>")
    parts.append(f"<user_request>\n{user_prompt}\n</user_request>")
    return "\n\n".join(parts)


def _tool_reply_json_schema(tools: list[ToolSpec]) -> dict[str, Any]:
    tool_names = [t.name for t in tools]
    call_item: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {"type": "string", **({"enum": tool_names} if tool_names else {})},
            "arguments": {"type": "object"},
        },
        "required": ["name", "arguments"],
    }
    return {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": (
                    "Complete plain-prose reply when tool_calls is empty, or a concise "
                    "progress update and running summary of key findings when invoking tools."
                ),
            },
            "tool_calls": {
                "type": "array",
                "items": call_item,
                "description": "Zero or more Codify tools to invoke in this turn.",
            },
        },
        "required": ["text", "tool_calls"],
    }


def _format_tool_turn_prompt(
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[ToolSpec],
) -> str:
    """Serialize Codify's neutral Conductor transcript and tool catalog for `agy --json-schema`."""
    tool_catalog = [
        {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
        }
        for spec in tools
    ]
    transcript_lines: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "user")
        if role == "assistant" and msg.get("tool_calls"):
            calls_desc = [
                {"name": c.name, "arguments": c.arguments}
                if isinstance(c, ToolCall)
                else c
                for c in msg["tool_calls"]
            ]
            text = str(msg.get("content") or "").strip()
            entry = {"role": "assistant", "text": text, "tool_calls": calls_desc}
            transcript_lines.append(json.dumps(entry, ensure_ascii=False))
        elif role == "tool":
            entry = {
                "role": "tool_result",
                "name": str(msg.get("name") or ""),
                "content": str(msg.get("content") or ""),
            }
            transcript_lines.append(json.dumps(entry, ensure_ascii=False))
        else:
            transcript_lines.append(
                json.dumps({"role": role, "content": str(msg.get("content") or "")}, ensure_ascii=False)
            )

    instructions = (
        _NO_BUILTIN_TOOLS_PREFACE
        + "\n\n"
        + "You are driving Codify's Conductor loop. You MUST respond ONLY with a JSON object matching the "
        "enforced schema: {\"text\": string, \"tool_calls\": [{\"name\": string, \"arguments\": object}]}.\n"
        "- To call Codify tools (including `use_skill` to read any Codify skill), populate `tool_calls` "
        "with exact names from `codify_tools` (prefer focused batches of 3-6 targeted calls per turn) and put "
        "a concise 1-2 sentence progress note + key findings so far in `text` (shown live to the user and "
        "preserved even if older tool outputs are trimmed).\n"
        "- Do NOT re-call tools or re-read files that already ran earlier in `<conversation_transcript>` "
        "(even if an earlier output was omitted) unless you need a specific unread line range.\n"
        "- When you have enough evidence to answer, set `tool_calls` to [] and put your complete plain-prose "
        "reply in `text`.\n"
        "- NEVER invoke Antigravity's own built-in tools; only emit Codify tool names in `tool_calls`."
    )
    sections = [
        instructions,
        f"<codify_system_prompt>\n{system_prompt.strip()}\n</codify_system_prompt>",
        f"<codify_tools>\n{json.dumps(tool_catalog, ensure_ascii=False)}\n</codify_tools>",
        "<conversation_transcript>\n" + "\n".join(transcript_lines) + "\n</conversation_transcript>",
    ]
    return "\n\n".join(sections)


def _extract_tool_reply(
    structured: Any,
    fallback_text: str,
    tools: list[ToolSpec],
) -> ToolReply:
    """Validate an Antigravity structured JSON tool reply against Codify's offered `tools`."""
    payload: dict[str, Any] | None = structured if isinstance(structured, dict) else None
    if payload is None and fallback_text.strip():
        try:
            parsed = json.loads(fallback_text.strip())
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            with contextlib.suppress(Exception):
                extracted = extract_json(fallback_text, expect=("tool_calls", "text"))
                if isinstance(extracted, dict):
                    payload = extracted

    if payload is None:
        return ToolReply(text=fallback_text.strip(), tool_calls=[])

    offered = {t.name: t for t in tools}
    raw_calls = payload.get("tool_calls")
    parsed_calls: list[ToolCall] = []
    if isinstance(raw_calls, list):
        for item in raw_calls:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            spec = offered.get(name)
            if spec is None:
                continue
            raw_args = item.get("arguments")
            args = coerce_arguments(spec, raw_args if isinstance(raw_args, (dict, str)) else {})
            parsed_calls.append(ToolCall(id=synth_call_id("agy"), name=name, arguments=args))

    text = str(payload.get("text") or "").strip()
    if parsed_calls:
        return ToolReply(text=text, tool_calls=parsed_calls)
    return ToolReply(text=text or fallback_text.strip(), tool_calls=[])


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
            if effort in _VALID_EFFORTS and not clean_model.lower().endswith(f"-{effort}"):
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

            rc, lines, stderr = _spawn_agy(
                argv,
                cwd=scratch,
                stdin_bytes=stdin_payload,
                timeout_s=self._timeout_s,
                on_stdout_line=_on_line,
                cancel_event=cancel_event,
            )
        if cancel_event is not None and cancel_event.is_set():
            return {"status": "CANCELLED", "response": ""}

        if result_obj is None:
            # Fallback: scan lines from the end in case a single JSON envelope was printed.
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
        prompt = _format_completion_prompt(system_prompt, user_prompt)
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
        prompt = _format_tool_turn_prompt(system_prompt, messages, tools)
        schema = _tool_reply_json_schema(tools)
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
