"""Hermetic unit tests for the Google Antigravity CLI provider (`engine/antigravity.py`)."""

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

from engine.antigravity import (
    AGY_BIN_ENV,
    AntigravityProvider,
    find_agy_binary,
    list_models,
    parse_models_output,
)
from engine.providers import ProviderError
from engine.toolcall import ToolSpec

_FAKE_AGY_SCRIPT = f"""#!{sys.executable}
import json
import os
import sys
import time

mode = os.environ.get("FAKE_AGY_MODE", "ok")
log_path = os.environ.get("FAKE_AGY_LOG")
argv = sys.argv[1:]

if argv and argv[0] == "models":
    if mode == "auth_error":
        sys.stderr.write("Error: unauthenticated — please sign in with agy\\n")
        sys.exit(1)
    sys.stdout.write("\\r\\x1b[36m⠋ Fetching available models...\\x1b[0m\\r")
    sys.stdout.write("gemini-4-neon-high             Gemini 4 Neon (High)\\n")
    sys.stdout.write("claude-opus-5-5-medium         Claude Opus 5.5 (Medium)\\n")
    sys.exit(0)

stdin_text = sys.stdin.read()
if log_path:
    with open(log_path, "w", encoding="utf-8") as fh:
        json.dump(
            {{
                "argv": argv,
                "cwd": os.getcwd(),
                "cwd_entries": os.listdir(os.getcwd()),
                "stdin": stdin_text,
            }},
            fh,
        )

if mode == "sleep":
    time.sleep(10)
    sys.exit(0)

if mode == "auth_error":
    print(json.dumps({{
        "event": "result",
        "result": {{"status": "ERROR", "error": "Please sign in with agy", "response": ""}},
    }}), flush=True)
    sys.exit(1)

if mode == "tool_call":
    structured = {{
        "text": "Loading the blast-radius skill before inspecting callers.",
        "tool_calls": [
            {{"name": "use_skill", "arguments": {{"name": "blast-radius"}}}},
            {{"name": "unoffered_secret_tool", "arguments": {{}}}},
        ],
    }}
    print(json.dumps({{
        "event": "result",
        "result": {{
            "status": "SUCCESS",
            "response": json.dumps(structured),
            "structured_output": structured,
            "usage": {{"input_tokens": 120, "output_tokens": 25, "cache_read_tokens": 10, "total_tokens": 145}},
        }},
    }}), flush=True)
    sys.exit(0)

if mode == "tool_final":
    structured = {{"text": "All clear from Antigravity.", "tool_calls": []}}
    print(json.dumps({{
        "event": "result",
        "result": {{
            "status": "SUCCESS",
            "response": json.dumps(structured),
            "structured_output": structured,
            "usage": {{"input_tokens": 80, "output_tokens": 15, "cache_read_tokens": 0, "total_tokens": 95}},
        }},
    }}), flush=True)
    sys.exit(0)

print(json.dumps({{
    "event": "step_update",
    "step_update": {{"step_type": "agent_response", "text_delta": "Hel"}},
}}), flush=True)
print(json.dumps({{
    "event": "step_update",
    "step_update": {{"step_type": "agent_response", "text_delta": "lo!"}},
}}), flush=True)
out_result = {{
    "status": "SUCCESS",
    "response": "Hello!",
    "usage": {{"input_tokens": 50, "output_tokens": 10, "cache_read_tokens": 5, "total_tokens": 60}},
}}
if "--json-schema" in argv:
    out_result["structured_output"] = {{"answer": "Hello!"}}
print(json.dumps({{"event": "result", "result": out_result}}), flush=True)
"""


class TestAntigravityProvider(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.fake_bin = self.root / "fake_agy.py"
        self.fake_bin.write_text(_FAKE_AGY_SCRIPT, encoding="utf-8")
        self.fake_bin.chmod(self.fake_bin.stat().st_mode | stat.S_IXUSR)
        self.log_file = self.root / "invocation.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hermetic_pins_antigravity_cli_off_by_default(self) -> None:
        self.assertEqual(os.environ.get(AGY_BIN_ENV), "")
        self.assertIsNone(find_agy_binary())

    def test_parse_models_output_strips_ansi_and_spinner_frames(self) -> None:
        raw = (
            "\r\x1b[32m⠋ Fetching...\x1b[0m\r"
            "gemini-4-neon-high             Gemini 4 Neon (High)\n"
            "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
            "claude-sonnet-5-5-low          Claude Sonnet 5.5 (Low)\n"
            "Fetching available models...\n"
        )
        parsed = parse_models_output(raw)
        self.assertEqual(
            [m["id"] for m in parsed],
            ["gemini-4-neon-high", "gemini-4-hydrogen-low", "claude-sonnet-5-5-low"],
        )
        self.assertEqual(parsed[0]["name"], "Gemini 4 Neon (High)")
        self.assertEqual(parsed[1]["name"], "Gemini 4 Hydrogen (Low)")
        self.assertTrue(parsed[0]["supports_chat"])

    def test_list_models_runs_guarded_binary_and_maps_auth_error(self) -> None:
        with patch.dict(os.environ, {AGY_BIN_ENV: str(self.fake_bin), "FAKE_AGY_MODE": "ok"}):
            models = list_models()
        self.assertEqual([m["id"] for m in models], ["gemini-4-neon-high", "claude-opus-5-5-medium"])

        with patch.dict(os.environ, {AGY_BIN_ENV: str(self.fake_bin), "FAKE_AGY_MODE": "auth_error"}):
            with self.assertRaises(ProviderError) as ctx:
                list_models()
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("sign", ctx.exception.message.lower())

    async def test_complete_streams_deltas_enforces_isolation_and_passes_effort_and_schema(self) -> None:
        deltas: list[str] = []
        usage_events: list[dict[str, Any]] = []
        provider = AntigravityProvider(timeout_s=15.0)
        provider.on_delta = deltas.append
        provider.usage_sink = usage_events.append

        env = {
            AGY_BIN_ENV: str(self.fake_bin),
            "FAKE_AGY_MODE": "ok",
            "FAKE_AGY_LOG": str(self.log_file),
        }
        with patch.dict(os.environ, env):
            text = await provider.complete(
                "Be concise.",
                "Say hello",
                "gemini-4-neon-medium",
                0.2,
                256,
                thinking_effort="high",
            )
        self.assertEqual(text, "Hello!")
        self.assertEqual(deltas, ["Hel", "Hello!"])

        # Verify strict isolation & stdin transport
        logged = json.loads(self.log_file.read_text(encoding="utf-8"))
        argv = logged["argv"]
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("--input-format", argv)
        self.assertIn("--output-format", argv)
        self.assertIn("--effort", argv)
        self.assertIn("high", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

        # Redundant --effort matching model suffix is omitted to avoid double-thinking
        with patch.dict(os.environ, env):
            await provider.complete(
                "Be concise.",
                "Say hello",
                "gemini-4-neon-high",
                0.2,
                256,
                thinking_effort="high",
            )
        logged_same = json.loads(self.log_file.read_text(encoding="utf-8"))
        self.assertNotIn("--effort", logged_same["argv"])
        # Prompt must travel via stdin NDJSON, never on argv
        self.assertFalse(any("Say hello" in tok for tok in argv))
        stdin_obj = json.loads(logged["stdin"].strip())
        self.assertEqual(stdin_obj["event"], "user")
        self.assertIn("Say hello", stdin_obj["message"]["content"])
        # cwd is an isolated empty temp dir (not the repo root)
        self.assertEqual(logged["cwd_entries"], [])
        self.assertNotEqual(Path(logged["cwd"]).resolve(), Path.cwd().resolve())

        # Schema-enforced completion returns serialized structured_output
        with patch.dict(os.environ, env):
            schema_out = await provider.complete(
                "Return JSON.",
                "Answer",
                "gemini-4-neon-high",
                0.0,
                128,
                json_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
            )
        self.assertEqual(json.loads(schema_out), {"answer": "Hello!"})

    async def test_complete_with_tools_validates_offered_tools_and_streams_final_reply(self) -> None:
        tools = [
            ToolSpec(
                name="use_skill",
                description="Read a skill",
                parameters={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            ),
            ToolSpec(
                name="inspect_symbol",
                description="Inspect code graph",
                parameters={"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]},
            ),
        ]
        provider = AntigravityProvider(timeout_s=15.0)
        with patch.dict(os.environ, {AGY_BIN_ENV: str(self.fake_bin), "FAKE_AGY_MODE": "tool_call"}):
            reply = await provider.complete_with_tools(
                "You are Codify.",
                [{"role": "user", "content": "Check blast radius"}],
                tools,
                "gemini-4-neon-high",
                0.2,
                512,
            )
        # Offered `use_skill` is kept; unoffered `unoffered_secret_tool` is dropped;
        # companion progress text is preserved so Conductor.on_text updates the UI live.
        self.assertEqual([c.name for c in reply.tool_calls], ["use_skill"])
        self.assertEqual(reply.tool_calls[0].arguments, {"name": "blast-radius"})
        self.assertEqual(reply.text, "Loading the blast-radius skill before inspecting callers.")

        deltas: list[str] = []
        provider.on_delta = deltas.append
        with patch.dict(os.environ, {AGY_BIN_ENV: str(self.fake_bin), "FAKE_AGY_MODE": "tool_final"}):
            final = await provider.complete_with_tools(
                "You are Codify.",
                [{"role": "user", "content": "Done?"}],
                tools,
                "gemini-4-neon-high",
                0.2,
                512,
            )
        self.assertEqual(final.tool_calls, [])
        self.assertEqual(final.text, "All clear from Antigravity.")
        self.assertEqual(deltas, ["All clear from Antigravity."])

    async def test_timeout_kills_process_group_and_raises_unreachable(self) -> None:
        provider = AntigravityProvider(timeout_s=0.35)
        with patch.dict(os.environ, {AGY_BIN_ENV: str(self.fake_bin), "FAKE_AGY_MODE": "sleep"}):
            with self.assertRaises(ProviderError) as ctx:
                await provider.complete("sys", "hi", "gemini-4-neon-high", 0.0, 32)
        self.assertEqual(ctx.exception.code, "provider_unreachable")
        self.assertIn("timed out", ctx.exception.message)

    async def test_cancel_kills_running_agy_subprocess_promptly(self) -> None:
        provider = AntigravityProvider(timeout_s=30.0)
        with patch.dict(os.environ, {AGY_BIN_ENV: str(self.fake_bin), "FAKE_AGY_MODE": "sleep"}):
            t0 = time.monotonic()
            task = asyncio.create_task(provider.complete("sys", "hi", "gemini-4-neon-high", 0.0, 32))
            await asyncio.sleep(0.25)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.0)

    def test_extract_tool_reply_parses_fenced_fallback_json(self) -> None:
        from engine.antigravity import _extract_tool_reply

        tools = [
            ToolSpec(
                name="use_skill",
                description="Read a skill",
                parameters={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            )
        ]
        fenced = '```json\n{"text": "Loading skill.", "tool_calls": [{"name": "use_skill", "arguments": {"name": "health-review"}}]}\n```'
        reply = _extract_tool_reply(None, fenced, tools)
        self.assertEqual(reply.text, "Loading skill.")
        self.assertEqual([c.name for c in reply.tool_calls], ["use_skill"])
        self.assertEqual(reply.tool_calls[0].arguments, {"name": "health-review"})

    async def test_missing_binary_raises_clear_provider_error(self) -> None:
        provider = AntigravityProvider(timeout_s=5.0)
        with patch.dict(os.environ, {AGY_BIN_ENV: ""}):
            with self.assertRaises(ProviderError) as ctx:
                await provider.complete("sys", "hi", "gemini-4-neon-high", 0.0, 32)
        self.assertEqual(ctx.exception.code, "provider_unreachable")
        self.assertIn("agy", ctx.exception.message.lower())

    async def test_factory_offline_refusal_usage_normalization_and_catalog_discovery(self) -> None:
        from engine.model_catalog import ModelCatalogService
        from engine.models import AgentConfig
        from engine.providers import Keychain, ProviderFactory, normalize_usage

        keychain = Keychain(secrets_path=self.root / "secrets.json")
        self.assertTrue(keychain.has_provider_key("antigravity"))

        cfg = AgentConfig(
            role="planner",
            display_name="Planner",
            provider="antigravity",
            protocol="antigravity",
            model_name="gemini-4-neon-high",
        )
        factory = ProviderFactory(keychain)
        built = factory.build(cfg)
        self.assertIsInstance(built, AntigravityProvider)

        # Offline mode MUST refuse Antigravity because it reaches Google's cloud via agy.
        offline_factory = ProviderFactory(keychain, is_offline=lambda: True)
        with self.assertRaises(ProviderError) as ctx:
            offline_factory.build(cfg)
        self.assertEqual(ctx.exception.code, "offline_mode")

        # Usage normalization includes cache_read_tokens.
        norm = normalize_usage(
            "antigravity",
            {"usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 30}},
        )
        assert norm is not None
        self.assertEqual(norm["input_tokens"], 100)
        self.assertEqual(norm["output_tokens"], 20)
        self.assertEqual(norm["cache_read_tokens"], 30)

        # ModelCatalogService auto-discovers live models when agy binary is available
        class _DummyRegistry:
            def list_configs(self) -> list[AgentConfig]:
                return []

        catalog = ModelCatalogService(_DummyRegistry(), keychain)
        with patch.dict(os.environ, {AGY_BIN_ENV: str(self.fake_bin), "FAKE_AGY_MODE": "ok"}):
            res = await catalog.get(refresh=True)
        agy_models = [m for m in res["models"] if m["provider"] == "antigravity"]
        self.assertEqual([m["id"] for m in agy_models], ["claude-opus-5-5-medium", "gemini-4-neon-high"])

        # Offline mode pauses antigravity discovery cleanly
        offline_catalog = ModelCatalogService(_DummyRegistry(), keychain, is_offline=lambda: True)
        with patch.dict(os.environ, {AGY_BIN_ENV: str(self.fake_bin), "FAKE_AGY_MODE": "ok"}):
            off_res = await offline_catalog.get(refresh=True)
        agy_prov = next(p for p in off_res["providers"] if p["provider"] == "antigravity")
        self.assertTrue(agy_prov["offline_skipped"])
        self.assertFalse(agy_prov["ok"])

    async def test_conductor_executes_codify_skill_via_antigravity_provider(self) -> None:
        """Prove Antigravity can drive Codify's Conductor and invoke `use_skill` end-to-end."""
        from engine.conductor import Conductor
        from engine.skills import load_skills
        from engine.toolcall import ToolSpec

        # Fake agy switches from tool_call on turn 1 to tool_final on turn 2 via state file.
        state_file = self.root / "turn_count.txt"
        multi_script = self.root / "fake_agy_conductor.py"
        multi_script.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"sf = Path({str(state_file)!r})\n"
            "turn = int(sf.read_text()) if sf.exists() else 0\n"
            "sf.write_text(str(turn + 1))\n"
            "stdin_data = sys.stdin.read()\n"
            "if turn == 0:\n"
            "    out = {'text': 'Checking blast-radius guidelines...', 'tool_calls': [{'name': 'use_skill', 'arguments': {'name': 'blast-radius'}}]}\n"
            "else:\n"
            "    assert 'Blast radius' in stdin_data, 'skill body never reached turn 2'\n"
            "    out = {'text': 'Loaded blast-radius skill and verified.', 'tool_calls': []}\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': json.dumps(out), 'structured_output': out, 'usage': {'input_tokens': 40, 'output_tokens': 10, 'cache_read_tokens': 0}}}), flush=True)\n",
            encoding="utf-8",
        )
        multi_script.chmod(multi_script.stat().st_mode | stat.S_IXUSR)

        skills = load_skills(str(self.root))
        called: list[str] = []

        async def _use_skill(args: dict[str, Any]) -> str:
            name = str(args.get("name") or "")
            called.append(name)
            sk = skills.get(name)
            return sk.body if sk is not None else "missing"

        tools = [
            ToolSpec(
                name="use_skill",
                description="Load a Codify skill",
                parameters={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            )
        ]
        provider = AntigravityProvider(timeout_s=15.0)
        seen_progress: list[str] = []
        cond = Conductor(
            provider=provider,
            model="gemini-4-neon-high",
            tools=tools,
            dispatch={"use_skill": _use_skill},
            system_prompt="You are Codify.",
            workspace_root=str(self.root),
            on_text=seen_progress.append,
        )
        with patch.dict(os.environ, {AGY_BIN_ENV: str(multi_script)}):
            run = await cond.run("Check blast radius of a risky change")
        self.assertEqual(called, ["blast-radius"])
        self.assertIn("blast-radius", run)
        self.assertEqual(seen_progress[0], "Checking blast-radius guidelines...")


if __name__ == "__main__":
    unittest.main()
