"""Hermetic unit tests for OpenCode CLI (`engine/opencode_cli.py`) and Claude Code CLI (`engine/claude_cli.py`)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests import hermetic  # noqa: F401 — throwaway state dir; see tests/hermetic.py

from engine.claude_cli import (
    CLAUDE_BIN_ENV,
    ClaudeCliProvider,
    find_claude_binary,
    list_models as list_claude_models,
)
from engine.opencode_cli import (
    OPENCODE_BIN_ENV,
    OpenCodeCliProvider,
    build_isolated_opencode_config,
    find_opencode_binary,
    list_models as list_opencode_models,
    parse_models_output as parse_opencode_models,
)
from engine.providers import ProviderError
from engine.toolcall import ToolSpec

_FAKE_OPENCODE = f"""#!{sys.executable}
import json, os, sys, time

mode = os.environ.get("FAKE_OC_MODE", "ok")
log_path = os.environ.get("FAKE_OC_LOG")
argv = sys.argv[1:]

if argv and argv[0] == "models":
    if mode == "auth_error":
        sys.stderr.write("Error: unauthenticated — run opencode auth login\\n")
        sys.exit(1)
    print("beatai/deepseek-v4.1-flash-free")
    print("beatai/qwen3.8-max")
    print("ollama/gemma4:12b")
    sys.exit(0)

if log_path:
    with open(log_path, "w", encoding="utf-8") as fh:
        json.dump(
            {{
                "argv": argv,
                "cwd": os.getcwd(),
                "cwd_entries": os.listdir(os.getcwd()),
                "config_content": os.environ.get("OPENCODE_CONFIG_CONTENT"),
            }},
            fh,
        )

if mode == "sleep":
    time.sleep(10)
    sys.exit(0)

if mode == "auth_error":
    print(json.dumps({{
        "type": "error",
        "error": {{"type": "provider.auth", "message": "Invalid credentials"}},
    }}), flush=True)
    sys.exit(1)

if mode == "long_retry":
    print(json.dumps({{
        "type": "retry",
        "attempt": 2,
        "retryAfterMs": 60000,
        "error": {{"type": "provider.free-limit", "message": "Free usage limit reached", "status": 429}},
    }}), flush=True)
    time.sleep(10)
    sys.exit(1)

if mode == "empty_ok":
    print(json.dumps({{"type": "step_finish", "part": {{"tokens": {{"input": 10, "output": 0}}}}}}), flush=True)
    sys.exit(0)

if mode == "rate_limit":
    print(json.dumps({{
        "type": "retry",
        "attempt": 2,
        "error": {{"type": "provider.rate-limit", "message": "Rate limit exceeded"}},
    }}), flush=True)
    time.sleep(10)
    sys.exit(1)

if mode == "tool_call":
    payload = {{
        "text": "Loading blast-radius via OpenCode.",
        "tool_calls": [
            {{"name": "use_skill", "arguments": {{"name": "blast-radius"}}}},
            {{"name": "secret_unoffered", "arguments": {{}}}},
        ],
    }}
    print(json.dumps({{"type": "text", "part": {{"type": "text", "text": json.dumps(payload)}}}}), flush=True)
    print(json.dumps({{"type": "step_finish", "part": {{"tokens": {{"input": 100, "output": 20, "cache": {{"read": 10, "write": 0}}}}}}}}), flush=True)
    sys.exit(0)

print(json.dumps({{"type": "text", "part": {{"type": "text", "text": "Hel"}}}}), flush=True)
print(json.dumps({{"type": "text", "part": {{"type": "text", "text": "lo OC!"}}}}), flush=True)
print(json.dumps({{"type": "step_finish", "part": {{"tokens": {{"input": 50, "output": 12, "cache": {{"read": 4, "write": 2}}}}}}}}), flush=True)
"""

_FAKE_CLAUDE = f"""#!{sys.executable}
import json, os, sys, time

mode = os.environ.get("FAKE_CL_MODE", "ok")
log_path = os.environ.get("FAKE_CL_LOG")
argv = sys.argv[1:]

if argv[:2] == ["auth", "status"]:
    if mode == "auth_error":
        print(json.dumps({{"loggedIn": False, "authMethod": "none"}}))
        sys.exit(0)
    print(json.dumps({{"loggedIn": True, "authMethod": "oauth"}}))
    sys.exit(0)

stdin_text = sys.stdin.read()
if log_path:
    with open(log_path, "w", encoding="utf-8") as fh:
        json.dump({{"argv": argv, "cwd": os.getcwd(), "cwd_entries": os.listdir(os.getcwd()), "stdin": stdin_text}}, fh)

if mode == "sleep":
    time.sleep(10)
    sys.exit(0)

if mode == "auth_error":
    print(json.dumps({{
        "type": "result",
        "is_error": True,
        "result": "Failed to authenticate: run claude auth login",
    }}), flush=True)
    sys.exit(1)

if mode == "tool_call":
    structured = {{
        "text": "Checking blast-radius via Claude CLI.",
        "tool_calls": [
            {{"name": "use_skill", "arguments": {{"name": "blast-radius"}}}},
            {{"name": "blocked_tool", "arguments": {{}}}},
        ],
    }}
    print(json.dumps({{
        "type": "result",
        "is_error": False,
        "result": json.dumps(structured),
        "structured_output": structured,
        "usage": {{"input_tokens": 90, "output_tokens": 18, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 5}},
    }}), flush=True)
    sys.exit(0)

print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Hi from Claude!"}}]}}}}), flush=True)
print(json.dumps({{
    "type": "result",
    "is_error": False,
    "result": "Hi from Claude!",
    "usage": {{"input_tokens": 40, "output_tokens": 8, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 0}},
}}), flush=True)
"""


class TestCliProviders(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.fake_oc = self.root / "fake_opencode.py"
        self.fake_oc.write_text(_FAKE_OPENCODE, encoding="utf-8")
        self.fake_oc.chmod(self.fake_oc.stat().st_mode | stat.S_IXUSR)
        self.fake_cl = self.root / "fake_claude.py"
        self.fake_cl.write_text(_FAKE_CLAUDE, encoding="utf-8")
        self.fake_cl.chmod(self.fake_cl.stat().st_mode | stat.S_IXUSR)
        self.log_file = self.root / "log.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hermetic_pins_opencode_and_claude_off_by_default(self) -> None:
        self.assertEqual(os.environ.get(OPENCODE_BIN_ENV), "")
        self.assertEqual(os.environ.get(CLAUDE_BIN_ENV), "")
        self.assertIsNone(find_opencode_binary())
        self.assertIsNone(find_claude_binary())

    def test_opencode_models_discovery_and_parser(self) -> None:
        parsed = parse_opencode_models(
            "beatai/deepseek-v4.1-flash-free\nollama/gemma4:12b\n# comment\n",
            config_meta={"beatai/deepseek-v4.1-flash-free": {"name": "DeepSeek V4.1 Flash", "context_tokens": 131072}},
        )
        self.assertEqual([m["id"] for m in parsed], ["beatai/deepseek-v4.1-flash-free", "ollama/gemma4:12b"])
        self.assertEqual(parsed[0]["context_tokens"], 131072)
        self.assertEqual(parsed[0]["name"], "DeepSeek V4.1 Flash (beatai)")

        with patch.dict(os.environ, {OPENCODE_BIN_ENV: str(self.fake_oc), "FAKE_OC_MODE": "ok"}):
            models = list_opencode_models()
        self.assertEqual(
            [m["id"] for m in models],
            ["beatai/deepseek-v4.1-flash-free", "beatai/qwen3.8-max", "ollama/gemma4:12b"],
        )

    async def test_opencode_complete_tools_rate_limit_and_cancel(self) -> None:
        deltas: list[str] = []
        usage: list[dict[str, Any]] = []
        provider = OpenCodeCliProvider(timeout_s=15.0)
        provider.on_delta = deltas.append
        provider.usage_sink = usage.append

        env = {OPENCODE_BIN_ENV: str(self.fake_oc), "FAKE_OC_MODE": "ok", "FAKE_OC_LOG": str(self.log_file)}
        with patch.dict(os.environ, env):
            text = await provider.complete("Be brief.", "Hello", "beatai/deepseek-v4.1-flash-free", 0.2, 256)
        self.assertEqual(text, "Hello OC!")
        self.assertEqual(deltas, ["Hel", "Hello OC!"])
        self.assertEqual(usage[0]["input_tokens"], 50)
        self.assertEqual(usage[0]["cache_read_tokens"], 4)
        logged = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertIn("--standalone", logged["argv"])
        self.assertIn("--archived", logged["argv"])
        self.assertIn("--agent", logged["argv"])
        self.assertIn("codify_raw", logged["argv"])
        self.assertEqual(logged["cwd_entries"], [])
        injected_cfg = json.loads(logged["config_content"])
        self.assertEqual(injected_cfg["agent"]["codify_raw"]["permission"], {"*": "deny"})

        # Isolated config helper disables global user MCP servers without touching disk
        with_mcp = json.loads(build_isolated_opencode_config(["caveman-cloud", "extra-mcp"]))
        self.assertEqual(
            with_mcp["mcp"]["servers"],
            {"caveman-cloud": {"disabled": True}, "extra-mcp": {"disabled": True}},
        )
        self.assertEqual(with_mcp["agent"]["codify_raw"]["permission"], {"*": "deny"})

        # Rate-limit retry aborts immediately (does not sleep 10s) with 429
        t0 = time.monotonic()
        with patch.dict(os.environ, {OPENCODE_BIN_ENV: str(self.fake_oc), "FAKE_OC_MODE": "rate_limit"}):
            with self.assertRaises(ProviderError) as ctx:
                await provider.complete("sys", "hi", "beatai/deepseek-v4.1-flash-free", 0.0, 64)
        self.assertEqual(ctx.exception.status, 429)
        self.assertLess(time.monotonic() - t0, 3.0)

        # Free-limit / long backoff retry also aborts immediately instead of hanging
        t1 = time.monotonic()
        with patch.dict(os.environ, {OPENCODE_BIN_ENV: str(self.fake_oc), "FAKE_OC_MODE": "long_retry"}):
            with self.assertRaises(ProviderError) as ctx:
                await provider.complete("sys", "hi", "opencode/big-pickle", 0.0, 64)
        self.assertEqual(ctx.exception.status, 429)
        self.assertLess(time.monotonic() - t1, 3.0)

        # provider.auth errors map to 401 even without a numeric status field
        with patch.dict(os.environ, {OPENCODE_BIN_ENV: str(self.fake_oc), "FAKE_OC_MODE": "auth_error"}):
            with self.assertRaises(ProviderError) as ctx:
                await provider.complete("sys", "hi", "tencent-tokenhub/hy4-flash", 0.0, 64)
        self.assertEqual(ctx.exception.status, 401)

        # Silent empty rc=0 response fails loudly with provider_bad_response
        with patch.dict(os.environ, {OPENCODE_BIN_ENV: str(self.fake_oc), "FAKE_OC_MODE": "empty_ok"}):
            with self.assertRaises(ProviderError) as ctx:
                await provider.complete("sys", "hi", "opencode/big-pickle", 0.0, 64)
        self.assertEqual(ctx.exception.code, "provider_bad_response")

        # Tool calling validates offered specs and preserves progress text
        tools = [
            ToolSpec(
                name="use_skill",
                description="Read a skill",
                parameters={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            )
        ]
        with patch.dict(os.environ, {OPENCODE_BIN_ENV: str(self.fake_oc), "FAKE_OC_MODE": "tool_call"}):
            reply = await provider.complete_with_tools(
                "You are Codify.", [{"role": "user", "content": "Check"}], tools, "beatai/qwen3.8-max", 0.2, 256
            )
        self.assertEqual([c.name for c in reply.tool_calls], ["use_skill"])
        self.assertEqual(reply.text, "Loading blast-radius via OpenCode.")

        # Cancel kills sleeping subprocess promptly
        with patch.dict(os.environ, {OPENCODE_BIN_ENV: str(self.fake_oc), "FAKE_OC_MODE": "sleep"}):
            tc0 = time.monotonic()
            task = asyncio.create_task(provider.complete("sys", "hi", "beatai/qwen3.8-max", 0.0, 64))
            await asyncio.sleep(0.25)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertLess(time.monotonic() - tc0, 3.0)

    async def test_claude_cli_auth_complete_tools_and_offline_refusal(self) -> None:
        from engine.models import AgentConfig
        from engine.providers import Keychain, ProviderFactory

        with patch.dict(os.environ, {CLAUDE_BIN_ENV: str(self.fake_cl), "FAKE_CL_MODE": "auth_error"}):
            with self.assertRaises(ProviderError) as ctx:
                list_claude_models()
        self.assertEqual(ctx.exception.status, 401)

        with patch.dict(os.environ, {CLAUDE_BIN_ENV: str(self.fake_cl), "FAKE_CL_MODE": "ok"}):
            models = list_claude_models()
        self.assertEqual([m["id"] for m in models], ["sonnet", "opus", "haiku"])

        deltas: list[str] = []
        usage: list[dict[str, Any]] = []
        provider = ClaudeCliProvider(timeout_s=15.0)
        provider.on_delta = deltas.append
        provider.usage_sink = usage.append

        env = {CLAUDE_BIN_ENV: str(self.fake_cl), "FAKE_CL_MODE": "ok", "FAKE_CL_LOG": str(self.log_file)}
        with patch.dict(os.environ, env):
            text = await provider.complete("Be brief.", "Hello", "sonnet", 0.2, 256, thinking_effort="medium")
        self.assertEqual(text, "Hi from Claude!")
        self.assertEqual(deltas, ["Hi from Claude!"])
        self.assertEqual(usage[0]["cache_read_tokens"], 10)
        logged = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertIn("--tools", logged["argv"])
        self.assertIn("--setting-sources", logged["argv"])
        self.assertIn("--effort", logged["argv"])
        self.assertIn("Hello", logged["stdin"])
        self.assertEqual(logged["cwd_entries"], [])

        tools = [
            ToolSpec(
                name="use_skill",
                description="Read a skill",
                parameters={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            )
        ]
        with patch.dict(os.environ, {CLAUDE_BIN_ENV: str(self.fake_cl), "FAKE_CL_MODE": "tool_call"}):
            reply = await provider.complete_with_tools(
                "You are Codify.", [{"role": "user", "content": "Check"}], tools, "sonnet", 0.2, 256
            )
        self.assertEqual([c.name for c in reply.tool_calls], ["use_skill"])
        self.assertEqual(reply.text, "Checking blast-radius via Claude CLI.")

        # Offline mode refuses both opencode_cli and claude_cli
        keychain = Keychain(secrets_path=self.root / "secrets.json")
        offline_factory = ProviderFactory(keychain, is_offline=lambda: True)
        for slug in ("opencode_cli", "claude_cli"):
            cfg = AgentConfig(role="scribe", display_name="Scribe", provider=slug, protocol=slug, model_name="m")
            with self.assertRaises(ProviderError) as off_ctx:
                offline_factory.build(cfg)
            self.assertEqual(off_ctx.exception.code, "offline_mode")


if __name__ == "__main__":
    unittest.main()
