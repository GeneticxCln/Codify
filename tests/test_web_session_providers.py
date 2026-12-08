"""Hermetic tests for signed-in Tauri WebView session providers (`engine/web_session.py`, `engine/web_adapters.py`)."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tests import hermetic  # noqa: F401 — throwaway state dir; see tests/hermetic.py

from engine.conductor import Conductor
from engine.models import BUILTIN_PROVIDERS, AgentConfig
from engine.providers import Keychain, ProviderError, ProviderFactory
from engine.skills import load_skills
from engine.toolcall import ToolSpec
from engine.web_adapters import WEB_ADAPTERS, build_auth_check_js, build_list_models_js, build_send_turn_js
from engine.web_session import (
    WebBridgeAnswer,
    WebSessionBridge,
    WebSessionProvider,
    check_web_provider_status,
    list_web_models,
    set_web_session_bridge,
)


class TestWebSessionProviders(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.bridge = WebSessionBridge()
        set_web_session_bridge(self.bridge)

    def tearDown(self) -> None:
        set_web_session_bridge(None)
        self.tmp.cleanup()

    def test_all_eleven_web_adapters_registered_as_keyless_https_builtins(self) -> None:
        expected = {
            "chatgpt_web",
            "claude_web",
            "deepseek_web",
            "qwen_web",
            "kimi_web",
            "zai_web",
            "minimax_web",
            "tencent_web",
            "freebuff_web",
            "google_ai_web",
            "arena_web",
        }
        self.assertEqual(set(WEB_ADAPTERS.keys()), expected)
        for slug in expected:
            meta = BUILTIN_PROVIDERS[slug]
            self.assertEqual(meta["protocol"], "web_session")
            self.assertFalse(meta["needs_key"])
            self.assertFalse(meta["local_only"])
            self.assertTrue(meta["base_url"].startswith("https://"))
            adapter = WEB_ADAPTERS[slug]
            self.assertIn("challenges.cloudflare.com", build_auth_check_js(adapter))
            self.assertIn("credentials", build_list_models_js(adapter))
            self.assertIn("needs_sign_in", build_send_turn_js(adapter, "hello", "default"))

    def test_chatgpt_arena_kimi_adapter_regressions(self) -> None:
        cg = WEB_ADAPTERS["chatgpt_web"]
        cg_models_js = build_list_models_js(cg)
        self.assertIn("/api/auth/session", cg_models_js)
        self.assertIn("Bearer ", cg_models_js)
        self.assertIn("is_hidden", cg_models_js)
        self.assertIn("button#composer-submit-button", cg.send_selectors)
        cg_turn_js = build_send_turn_js(cg, "hello", "gpt-5")
        self.assertIn('execCommand("insertText"', cg_turn_js)

        arena = WEB_ADAPTERS["arena_web"]
        self.assertIn("mode=direct", arena.origin)
        self.assertIn('div[contenteditable="true"]', arena.composer_selectors)
        arena_models_js = build_list_models_js(arena)
        self.assertIn("userSelectable", arena_models_js)
        self.assertIn('"blocks"', arena_models_js)
        # Must not false-trigger on invisible reCAPTCHA v3 anchor/badge iframes
        self.assertIn('iframe[src*="recaptcha"][src*="bframe"]', arena_models_js)
        self.assertNotIn('iframe[src*="challenges.cloudflare.com"], iframe[src*="recaptcha"]', arena_models_js)
        arena_turn_js = build_send_turn_js(arena, "hello", "Max")
        self.assertIn("/nextjs-api/stream/", arena_turn_js)
        self.assertIn("box.isConnected", arena_turn_js)
        self.assertIn("isPlaceholderText", arena_turn_js)

        ds_turn_js = build_send_turn_js(WEB_ADAPTERS["deepseek_web"], "hello", "default")
        self.assertIn("/api/v0/chat/history_messages", ds_turn_js)

        kimi = WEB_ADAPTERS["kimi_web"]
        self.assertIn('div.chat-input-editor[contenteditable="true"]', kimi.composer_selectors)
        self.assertIn(".send-button-container:not(.disabled)", kimi.send_selectors)

        # Claude Web renders JSON in Markdown with typographic smart quotes — must still unwrap cleanly.
        from engine.cli_provider import extract_tool_reply

        unwrapped = extract_tool_reply(
            None,
            "\u201c{\u201ctext\u201d: \u201cCODIFY READY\u201d, \u201ctool_calls\u201d: []}\u201d".strip("\u201c\u201d"),
            [],
            id_prefix="web",
        )
        self.assertEqual(unwrapped.text, "CODIFY READY")
        self.assertEqual(unwrapped.tool_calls, [])

    async def test_unattached_bridge_reports_clear_error_and_offline_refuses(self) -> None:
        with self.assertRaises(ProviderError) as ctx:
            await list_web_models("chatgpt_web", bridge=self.bridge)
        self.assertEqual(ctx.exception.code, "provider_unreachable")

        status = await check_web_provider_status("freebuff_web", bridge=self.bridge)
        self.assertFalse(status["attached"])
        self.assertFalse(status["signed_in"])

        keychain = Keychain(secrets_path=self.root / "secrets.json")
        offline_factory = ProviderFactory(keychain, is_offline=lambda: True)
        cfg = AgentConfig(
            role="scribe", display_name="Scribe", provider="chatgpt_web", protocol="web_session", model_name="default"
        )
        with self.assertRaises(ProviderError) as off_ctx:
            offline_factory.build(cfg)
        self.assertEqual(off_ctx.exception.code, "offline_mode")

    async def test_bridge_round_trip_discovery_complete_and_conductor_skill(self) -> None:
        # Simulate the Tauri Rust shell polling `/web-providers/bridge/next` and answering.
        turn_idx = 0
        stop = asyncio.Event()

        async def _fake_tauri_shell() -> None:
            nonlocal turn_idx
            while not stop.is_set():
                req = await self.bridge.next_request(wait_s=0.1)
                if req is None:
                    continue
                op = req["op"]
                rid = req["id"]
                if op == "open":
                    self.bridge.deliver_answer(
                        WebBridgeAnswer(id=rid, ok=True, result={"open": True, "visible": True, "url": req["url"]})
                    )
                elif op == "status":
                    self.bridge.deliver_answer(
                        WebBridgeAnswer(id=rid, ok=True, result={"open": True, "visible": False, "url": "https://freebuff.com/chat"})
                    )
                elif op == "eval":
                    script = str(req.get("script") or "")
                    if "addModel" in script:
                        self.bridge.deliver_answer(
                            WebBridgeAnswer(
                                id=rid,
                                ok=True,
                                result={"ok": True, "signed_in": True, "models": [{"id": "powerful", "name": "Powerful"}]},
                            )
                        )
                    else:
                        if turn_idx == 0:
                            reply_obj = {
                                "text": "Loading blast-radius via Freebuff web session.",
                                "tool_calls": [{"name": "use_skill", "arguments": {"name": "blast-radius"}}],
                            }
                        else:
                            reply_obj = {"text": "Freebuff verified blast-radius rules.", "tool_calls": []}
                        turn_idx += 1
                        self.bridge.deliver_answer(
                            WebBridgeAnswer(id=rid, ok=True, result={"ok": True, "text": json.dumps(reply_obj)})
                        )

        shell_task = asyncio.create_task(_fake_tauri_shell())
        try:
            await asyncio.sleep(0.05)
            self.assertTrue(self.bridge.is_attached())

            opened = await self.bridge.open_window("freebuff_web")
            self.assertTrue(opened["open"])

            models = await list_web_models("freebuff_web", bridge=self.bridge)
            self.assertEqual([m["id"] for m in models], ["powerful"])
            self.assertEqual(models[0]["protocol"], "web_session")

            # Drive Codify's Conductor + use_skill end-to-end over WebSessionProvider
            skills = load_skills(str(self.root))
            called: list[str] = []
            progress: list[str] = []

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
            provider = WebSessionProvider("freebuff_web", bridge=self.bridge, timeout_s=10.0)
            cond = Conductor(
                provider=provider,
                model="powerful",
                tools=tools,
                dispatch={"use_skill": _use_skill},
                system_prompt="You are Codify.",
                workspace_root=str(self.root),
                on_text=progress.append,
            )
            answer = await cond.run("Check blast radius")
            self.assertEqual(called, ["blast-radius"])
            self.assertEqual(progress[0], "Loading blast-radius via Freebuff web session.")
            self.assertIn("blast-radius", answer)
        finally:
            stop.set()
            await shell_task


if __name__ == "__main__":
    unittest.main()
