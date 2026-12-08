"""Shared guarded subprocess runner and Conductor tool-loop framing for local CLI providers.

Used by `engine/antigravity.py` (`agy`), `engine/opencode_cli.py` (`opencode`), and
`engine/claude_cli.py` (`claude`) so every local CLI provider shares:
- One audited `subprocess.Popen` choke point (`GUARDED_SPAWN_SITES["engine/cli_provider.py"]`)
  behind `engine/spawn_guard.py` (`guarded_argv` / `guarded_env` / `start_new_session=True`).
- Whole-group termination delegated to `SandboxService._kill_group` on timeout,
  cancellation (`cancel_event`), or early-stop signal (e.g. fatal rate-limit event).
- Zero filesystem writes (inline JSON schemas, empty ephemeral temp `cwd`).
- Shared Conductor tool-calling JSON schema, transcript framing with live progress notes
  and anti-repeat guidance, and strict offered-`ToolSpec` validation via `engine/toolcall.py`
  and `engine/replies.extract_json`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from engine.providers import ProviderError
from engine.replies import extract_json
from engine.sandbox import SandboxService
from engine.spawn_guard import guarded_argv, guarded_env
from engine.toolcall import ToolCall, ToolReply, ToolSpec, coerce_arguments, synth_call_id

DEFAULT_TURN_TIMEOUT_S = 180.0
MODELS_TIMEOUT_S = 10.0
_MAX_STDERR_BYTES = 16_384

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
VALID_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high"})

NO_BUILTIN_TOOLS_PREFACE = (
    "You are acting solely as a stateless language model backend for Codify. "
    "Do NOT invoke any CLI built-in file, shell, browser, web, or subagent tools. "
    "Respond directly using only the prompt and context provided below."
)


def find_cli_binary(
    env_var: str,
    default_name: str,
    extra_candidates: Sequence[Path] = (),
) -> str | None:
    """Resolve a local CLI executable, honoring `env_var`.

    If `env_var` is set to an empty string (or whitespace), discovery is
    deliberately disabled (hermetic tests). If set to a path, that exact path
    is returned when it exists. Otherwise searches `PATH` and `extra_candidates`.
    """
    override = os.environ.get(env_var)
    if override is not None:
        cleaned = override.strip()
        if not cleaned:
            return None
        return cleaned if Path(cleaned).exists() else shutil.which(cleaned)
    found = shutil.which(default_name)
    if found:
        return found
    for candidate in extra_candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def kill_cli_group(proc: subprocess.Popen[bytes]) -> None:
    """Terminate a spawned CLI session leader's process group cleanly.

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


def spawn_guarded_cli(
    argv: list[str],
    *,
    cwd: str,
    provider_label: str,
    stdin_bytes: bytes | None = None,
    timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
    on_stdout_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    early_stop: threading.Event | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, list[str], str]:
    """Run one guarded CLI subprocess in `cwd`, streaming stdout lines within `timeout_s`.

    This is the sole `subprocess.Popen` site for all local CLI providers,
    registered in `GUARDED_SPAWN_SITES["engine/cli_provider.py"]`.
    """
    if cancel_event is not None and cancel_event.is_set():
        return -15, [], "cancelled"

    child_env = dict(os.environ)
    if extra_env:
        child_env.update(extra_env)

    proc = subprocess.Popen(  # noqa: S603
        guarded_argv(argv),
        cwd=cwd,
        env=guarded_env(child_env),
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
    fired_early = threading.Event()

    def _watch_timeout() -> None:
        if not done_event.wait(timeout_s):
            fired_timeout.set()
            kill_cli_group(proc)

    def _watch_signals() -> None:
        if cancel_event is None and early_stop is None:
            return
        while not done_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                fired_cancel.set()
                kill_cli_group(proc)
                return
            if early_stop is not None and early_stop.is_set():
                fired_early.set()
                kill_cli_group(proc)
                return
            done_event.wait(0.05)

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
    signal_thread = (
        threading.Thread(target=_watch_signals, daemon=True)
        if (cancel_event is not None or early_stop is not None)
        else None
    )
    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stdin_thread = threading.Thread(target=_write_stdin, daemon=True)
    timer_thread.start()
    if signal_thread is not None:
        signal_thread.start()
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
                if early_stop is not None and early_stop.is_set():
                    fired_early.set()
                    kill_cli_group(proc)
                    break
        rc = proc.wait()
    except BaseException:
        done_event.set()
        kill_cli_group(proc)
        raise
    finally:
        done_event.set()
        timer_thread.join(timeout=1.0)
        if signal_thread is not None:
            signal_thread.join(timeout=1.0)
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
    if fired_timeout.is_set() and not fired_early.is_set():
        raise ProviderError(
            "provider_unreachable",
            f"{provider_label} CLI timed out after {timeout_s:.0f}s",
        )
    return rc, stdout_lines, stderr_text


def format_completion_prompt(system_prompt: str, user_prompt: str) -> str:
    """Wrap system + user prompt for a stateless CLI completion call."""
    parts = [NO_BUILTIN_TOOLS_PREFACE]
    if system_prompt.strip():
        parts.append(f"<system_instructions>\n{system_prompt.strip()}\n</system_instructions>")
    parts.append(f"<user_request>\n{user_prompt}\n</user_request>")
    return "\n\n".join(parts)


def tool_reply_json_schema(tools: list[ToolSpec]) -> dict[str, Any]:
    """JSON Schema enforcing Codify's Conductor `{text, tool_calls}` turn envelope."""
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
                    "progress note and running summary of key findings when invoking tools."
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


def format_tool_turn_prompt(
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[ToolSpec],
) -> str:
    """Serialize Codify's neutral Conductor transcript and tool catalog for a CLI turn."""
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
                {"name": c.name, "arguments": c.arguments} if isinstance(c, ToolCall) else c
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
        NO_BUILTIN_TOOLS_PREFACE
        + "\n\n"
        + "You are driving Codify's Conductor loop. You MUST respond ONLY with a JSON object matching the "
        'enforced schema: {"text": string, "tool_calls": [{"name": string, "arguments": object}]}.\n'
        "- To call Codify tools (including `use_skill` to read any Codify skill), populate `tool_calls` "
        "with exact names from `codify_tools` (prefer focused batches of 3-6 targeted calls per turn) and put "
        "a concise 1-2 sentence progress note + key findings so far in `text` (shown live to the user and "
        "preserved even if older tool outputs are trimmed).\n"
        "- Do NOT re-call tools or re-read files that already ran earlier in `<conversation_transcript>` "
        "(even if an earlier output was omitted) unless you need a specific unread line range.\n"
        "- When you have enough evidence to answer, set `tool_calls` to [] and put your complete plain-prose "
        "reply in `text`.\n"
        "- NEVER invoke any CLI built-in tools; only emit Codify tool names in `tool_calls`."
    )
    sections = [
        instructions,
        f"<codify_system_prompt>\n{system_prompt.strip()}\n</codify_system_prompt>",
        f"<codify_tools>\n{json.dumps(tool_catalog, ensure_ascii=False)}\n</codify_tools>",
        "<conversation_transcript>\n" + "\n".join(transcript_lines) + "\n</conversation_transcript>",
    ]
    return "\n\n".join(sections)


def extract_tool_reply(
    structured: Any,
    fallback_text: str,
    tools: list[ToolSpec],
    *,
    id_prefix: str = "cli",
) -> ToolReply:
    """Validate a CLI structured JSON tool reply against Codify's offered `tools`."""
    payload: dict[str, Any] | None = structured if isinstance(structured, dict) else None
    if payload is None and fallback_text.strip():
        candidates = [fallback_text.strip()]
        normalized = (
            fallback_text.strip()
            .replace("\u201c", '"')
            .replace("\u201d", '"')
            .replace("\u2018", "'")
            .replace("\u2019", "'")
        )
        if normalized != candidates[0]:
            candidates.append(normalized)
        for cand in candidates:
            try:
                parsed = json.loads(cand)
                if isinstance(parsed, dict):
                    payload = parsed
                    break
            except ValueError:
                with contextlib.suppress(Exception):
                    extracted = extract_json(cand, expect=("tool_calls", "text"))
                    if isinstance(extracted, dict):
                        payload = extracted
                        break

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
            parsed_calls.append(ToolCall(id=synth_call_id(id_prefix), name=name, arguments=args))

    text = str(payload.get("text") or "").strip()
    if parsed_calls:
        return ToolReply(text=text, tool_calls=parsed_calls)
    return ToolReply(text=text or fallback_text.strip(), tool_calls=[])
