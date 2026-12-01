"""Targeted tests for the conductor's `inspect_symbol` tool and compact key=value formatting."""

from __future__ import annotations

import unittest
from typing import Any

from tests import hermetic  # noqa: F401 — throwaway state dir; see tests/hermetic.py

from engine.chat_prompts import CONDUCTOR_SYSTEM_PROMPT
from engine.code_graph_format import MAX_FORMAT_CHARS, format_impact, format_locate, kv_line, kv_quote
from engine.conductor import BASE_TOOLS, MAX_TOOL_RESULT_CHARS, STEP_TOOLS
from engine.conductor_tools import ConductorTools
from engine.skills import load_skills
from engine.toolcall import ToolReply
from tests.test_conductor import ConductorTestCase, _call, _ToolProvider


class TestCompactFormatter(unittest.TestCase):
    def test_kv_quoting_and_default_omission(self) -> None:
        self.assertEqual(kv_quote("plain"), "plain")
        self.assertEqual(kv_quote("two words"), '"two words"')
        self.assertEqual(kv_quote('a="b"\nc'), '"a=\\"b\\"\\nc"')
        line = kv_line("symbol", [("id", "12345678"), ("empty", ""), ("none", None), ("flag", False), ("ok", True)])
        self.assertEqual(line, "symbol id=12345678 ok=true")

    def test_formatter_stays_below_conductor_tool_result_cap(self) -> None:
        self.assertLess(MAX_FORMAT_CHARS, MAX_TOOL_RESULT_CHARS)
        huge = {
            "found": True,
            "target": "foo",
            "total": 400,
            "truncated": False,
            "ambiguous": True,
            "matches": [
                {
                    "id": f"{i:08x}",
                    "name": "foo",
                    "qualified_name": f"Cls{i}.foo",
                    "kind": "method",
                    "path": f"src/deep/module_{i}/file_{i}.py",
                    "line_start": 10,
                    "line_end": 50,
                    "role": "production",
                    "signature": f"def foo(self, arg_{i}: int) -> str",
                }
                for i in range(400)
            ],
        }
        rendered = format_locate(huge)
        self.assertLessEqual(len(rendered), MAX_FORMAT_CHARS)
        self.assertIn("truncated omitted_lines=", rendered)

    def test_format_impact_puts_degraded_health_and_risk_unknown_first(self) -> None:
        rendered = format_impact(
            {
                "found": True,
                "target": {"id": "a1b2c3d4", "name": "Foo", "kind": "class", "path": "src/foo.py"},
                "ambiguous": False,
                "graph_health": "degraded",
                "health_reason": "graph has no cross-file or call edges",
                "depth": 2,
                "risk": "unknown",
                "risk_note": "Withheld (degraded): graph is incomplete",
                "production_dependents": 0,
                "test_dependents": 0,
                "affected_files": 0,
                "top_members": [],
                "overrides_count": 0,
                "truncated": False,
                "dependents": [],
            }
        )
        lines = rendered.splitlines()
        self.assertTrue(lines[0].startswith("graph status=degraded"))
        self.assertIn("risk=unknown", lines[1])


class TestInspectSymbolConductorTool(ConductorTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        (self.repo / "app").mkdir(exist_ok=True)
        (self.repo / "app" / "__init__.py").write_text("", encoding="utf-8")
        (self.repo / "app" / "base.py").write_text(
            "class Store:\n"
            "    def save(self, item: str) -> None:\n"
            "        pass\n",
            encoding="utf-8",
        )
        (self.repo / "app" / "sql_store.py").write_text(
            "from app.base import Store\n\n"
            "class SqlStore(Store):\n"
            "    def save(self, item: str) -> None:\n"
            "        self._write(item)\n\n"
            "    def _write(self, item: str) -> None:\n"
            "        pass\n",
            encoding="utf-8",
        )
        (self.repo / "app" / "service.py").write_text(
            "from app.sql_store import SqlStore\n\n"
            "def persist(store: SqlStore, item: str) -> None:\n"
            "    store.save(item)\n",
            encoding="utf-8",
        )

    def _table(self) -> dict[str, Any]:
        return self._dispatch(self.goal.id)

    async def test_registration_menu_and_prompt_contracts(self) -> None:
        self.assertIn("inspect_symbol", [t.name for t in BASE_TOOLS])
        self.assertNotIn("inspect_symbol", [t.name for t in STEP_TOOLS])
        self.assertIn("inspect_symbol", ConductorTools.NAMES)
        self.assertIn("inspect_symbol", self._table())
        self.assertIn("`inspect_symbol`", CONDUCTOR_SYSTEM_PROMPT)
        self.assertIn("risk=unknown", CONDUCTOR_SYSTEM_PROMPT)

        executor = self._executor(_ToolProvider())
        self.assertIn("inspect_symbol", [t.name for t in executor.conductor_menu(self.goal.id)()])

        # Upgraded skills declare inspect_symbol cleanly
        skills = load_skills(str(self.repo))
        blast = skills.get("blast-radius")
        explain = skills.get("explain-code")
        assert blast is not None and explain is not None
        self.assertIn("inspect_symbol", blast.moves)
        self.assertIn("inspect_symbol", explain.moves)

    async def test_all_five_actions_and_diagnostics_work_end_to_end(self) -> None:
        handler = self._table()["inspect_symbol"]

        overview = await handler({"action": "overview"})
        self.assertIn("overview status=current", overview)
        self.assertIn("python=", overview)

        locate = await handler({"action": "locate", "target": "SqlStore"})
        self.assertIn("locate target=SqlStore", locate)
        self.assertIn("path=app/sql_store.py", locate)

        read_out = await handler({"action": "read", "target": "SqlStore.save"})
        self.assertIn("read_symbol", read_out)
        self.assertIn("self._write(item)", read_out)

        neighbors = await handler({"action": "neighbors", "target": "SqlStore.save", "relation": "all"})
        self.assertIn("rel=caller", neighbors)
        self.assertIn("name=persist", neighbors)
        self.assertIn("rel=callee", neighbors)
        self.assertIn("name=SqlStore._write", neighbors)
        self.assertIn("rel=overrides", neighbors)
        self.assertIn("name=Store.save", neighbors)

        impact = await handler({"action": "impact", "target": "SqlStore"})
        self.assertIn("impact ", impact)
        self.assertIn("prod=", impact)
        self.assertIn("name=persist", impact)

        # Miss diagnostics
        miss = await handler({"action": "locate", "target": "SqlStor"})
        self.assertIn("miss target=SqlStor", miss)
        self.assertIn("did_you_mean=", miss)
        self.assertIn("SqlStore", miss)

        # Validation errors never crash
        bad_action = await handler({"action": "delete_everything"})
        self.assertIn("error code=invalid_action", bad_action)
        missing_tgt = await handler({"action": "locate"})
        self.assertIn("error code=missing_target", missing_tgt)

    async def test_conductor_can_use_inspect_symbol_read_only_before_approval(self) -> None:
        provider = _ToolProvider(
            [
                ToolReply(tool_calls=[_call("inspect_symbol", action="neighbors", target="SqlStore.save", relation="callers")]),
                ToolReply(text="SqlStore.save is called by persist in app/service.py."),
            ]
        )
        executor = self._executor(provider)
        res = await executor._conduct(self.goal.id, self.goal, str(self.repo))
        self.assertTrue(res.finished)
        self.assertIn("persist", res.answer or "")


if __name__ == "__main__":
    unittest.main()
