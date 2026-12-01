"""Targeted unit and integration tests for the incremental SQLite code graph (`engine/code_graph.py`)."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from tests import hermetic  # noqa: F401 — throwaway state dir; see tests/hermetic.py

from engine import db as db_mod
from engine.code_graph import CodeGraphService


def _create_workspace(conn: sqlite3.Connection, root: Path, ws_id: str = "ws-1") -> str:
    conn.execute(
        "INSERT INTO workspaces (id, name, root_path, created_at) VALUES (?, ?, ?, ?)",
        (ws_id, "demo", str(root), time.time()),
    )
    conn.commit()
    return ws_id


class TestCodeGraphIndexingAndQueries(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "repo"
        self.root.mkdir()
        self.db_path = Path(self.tmp.name).resolve() / "codify.db"
        self.conn = db_mod.connect(self.db_path)
        self.ws_id = _create_workspace(self.conn, self.root)
        self.graph = CodeGraphService(self.conn)

        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (self.root / "pkg" / "base.py").write_text(
            "class Handler:\n"
            "    def process(self, data: str) -> str:\n"
            "        return data\n",
            encoding="utf-8",
        )
        (self.root / "pkg" / "impl_a.py").write_text(
            "from pkg.base import Handler\n"
            "from pkg.util import sanitize\n\n"
            "class AlphaHandler(Handler):\n"
            "    def process(self, data: str) -> str:\n"
            "        clean = sanitize(data)\n"
            "        return super().process(clean)\n",
            encoding="utf-8",
        )
        (self.root / "pkg" / "impl_b.py").write_text(
            "from pkg.base import Handler\n\n"
            "class BetaHandler(Handler):\n"
            "    def process(self, data: str) -> str:\n"
            "        return data.upper()\n",
            encoding="utf-8",
        )
        (self.root / "pkg" / "util.py").write_text(
            "def sanitize(text: str) -> str:\n"
            "    return external_clean(text)\n",
            encoding="utf-8",
        )
        (self.root / "pkg" / "caller.py").write_text(
            "from pkg.impl_a import AlphaHandler\n\n"
            "def run_pipeline(h: AlphaHandler, sanitize) -> str:\n"
            "    # Parameter `sanitize` shadows pkg.util.sanitize (local_callee)\n"
            "    sanitize('x')\n"
            "    return h.process('hello')\n",
            encoding="utf-8",
        )
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_handler.py").write_text(
            "from pkg.impl_a import AlphaHandler\n\n"
            "def test_alpha() -> None:\n"
            "    a = AlphaHandler()\n"
            "    a.process('ok')\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_full_sync_builds_symbols_edges_and_leaves_zero_workspace_dotfiles(self) -> None:
        stats = self.graph.sync(self.ws_id, str(self.root))
        self.assertTrue(stats.full_rebuild)
        self.assertEqual(stats.files_parsed, 7)
        self.assertEqual(stats.parse_errors, 0)
        # Zero workspace dotfiles written
        self.assertFalse(any(p.name.startswith(".") for p in self.root.iterdir()))

        health = self.graph.health(self.ws_id, str(self.root))
        self.assertEqual(health.status, "current")
        self.assertGreater(health.symbols_count, 5)
        self.assertGreater(health.edges_count, 5)

    def test_neighbors_callers_callees_imports_overrides_and_local_shadow_filter(self) -> None:
        self.graph.sync(self.ws_id, str(self.root))

        # `AlphaHandler.process` is called by `run_pipeline` (production) and `test_alpha` (test)
        nb = self.graph.neighbors(self.ws_id, "AlphaHandler.process", relation="callers")
        self.assertTrue(nb["found"])
        caller_names = {r["name"] for r in nb["rows"]}
        self.assertIn("run_pipeline", caller_names)
        self.assertNotIn("test_alpha", caller_names)  # excluded by default

        nb_with_tests = self.graph.neighbors(
            self.ws_id, "AlphaHandler.process", relation="callers", include_tests=True
        )
        self.assertIn("test_alpha", {r["name"] for r in nb_with_tests["rows"]})

        # Overrides: AlphaHandler.process overrides Handler.process and has sibling BetaHandler.process
        ov = self.graph.neighbors(self.ws_id, "AlphaHandler.process", relation="overrides")
        rels = {(r["relation"], r["name"]) for r in ov["rows"]}
        self.assertIn(("overrides", "Handler.process"), rels)
        self.assertIn(("sibling", "BetaHandler.process"), rels)

        # Negative control: `run_pipeline(h, sanitize)` has parameter `sanitize` shadowing pkg.util.sanitize
        san_callers = self.graph.neighbors(self.ws_id, "sanitize", relation="callers")
        san_caller_names = {r["name"] for r in san_callers["rows"]}
        self.assertIn("AlphaHandler.process", san_caller_names)
        self.assertNotIn("run_pipeline", san_caller_names)

        # Unresolved external calls are reported honestly
        util_nb = self.graph.neighbors(self.ws_id, "sanitize", relation="callees")
        self.assertIn("external_clean", util_nb["unresolved_calls"])
        self.assertEqual(util_nb["unresolved_call_count"], 1)

    def test_incremental_sync_noop_touch_body_edit_signature_edit_and_delete(self) -> None:
        first = self.graph.sync(self.ws_id, str(self.root))
        self.assertTrue(first.full_rebuild)

        # 1. No-op sync parses nothing
        noop = self.graph.sync(self.ws_id, str(self.root))
        self.assertFalse(noop.full_rebuild)
        self.assertEqual(noop.files_parsed, 0)
        self.assertEqual(noop.dependents_reresolved, 0)

        # 2. Touch-only (mtime bumped, identical bytes) parses nothing
        util_path = self.root / "pkg" / "util.py"
        st = util_path.stat()
        os.utime(util_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
        touched = self.graph.sync(self.ws_id, str(self.root))
        self.assertEqual(touched.files_parsed, 0)

        # 3. Body-only edit (same exported signature) re-parses ONLY that 1 file, 0 dependents
        util_path.write_text(
            "def sanitize(text: str) -> str:\n"
            "    return external_clean(text.strip())\n",
            encoding="utf-8",
        )
        body_edit = self.graph.sync(self.ws_id, str(self.root))
        self.assertEqual(body_edit.files_parsed, 1)
        self.assertEqual(body_edit.dependents_reresolved, 0)

        # 4. Rename `sanitize` -> `clean_text` changes summary_sig -> dependent `impl_a.py` re-resolves!
        util_path.write_text(
            "def clean_text(text: str) -> str:\n"
            "    return text.strip()\n",
            encoding="utf-8",
        )
        sig_edit = self.graph.sync(self.ws_id, str(self.root))
        self.assertEqual(sig_edit.files_parsed, 1)
        self.assertGreaterEqual(sig_edit.dependents_reresolved, 1)
        # Old symbol is gone and caller edge is cleaned up
        self.assertFalse(self.graph.locate(self.ws_id, "sanitize")["found"])

        # 5. Deleting a file removes its symbols & edges and updates dependents
        (self.root / "pkg" / "impl_b.py").unlink()
        deleted = self.graph.sync(self.ws_id, str(self.root))
        self.assertEqual(deleted.files_deleted, 1)
        self.assertFalse(self.graph.locate(self.ws_id, "BetaHandler")["found"])

        # 6. Explicit invalidation marks file stale and forces re-read on next sync
        self.graph.invalidate_paths(self.ws_id, ["pkg/base.py"])
        self.assertEqual(self.graph.health(self.ws_id).status, "stale")
        resync = self.graph.sync(self.ws_id, str(self.root))
        self.assertEqual(resync.files_parsed, 0)  # SHA-256 unchanged, mtime refreshed cleanly
        self.assertEqual(self.graph.health(self.ws_id).status, "current")

    def test_locate_diversity_miss_diagnostics_and_read_symbol(self) -> None:
        self.graph.sync(self.ws_id, str(self.root))

        # Ambiguous symbol (`process` exists in 3 files) returns round-robin across files
        loc = self.graph.locate(self.ws_id, "process")
        self.assertTrue(loc["found"])
        self.assertTrue(loc["ambiguous"])
        paths = {m["path"] for m in loc["matches"]}
        self.assertEqual(paths, {"pkg/base.py", "pkg/impl_a.py", "pkg/impl_b.py"})

        # Exact symbol read returns just the symbol lines
        read_res = self.graph.read_symbol(self.ws_id, str(self.root), "AlphaHandler.process")
        self.assertTrue(read_res["found"])
        self.assertIn("def process", read_res["text"])
        self.assertIn("super().process", read_res["text"])
        self.assertNotIn("class AlphaHandler", read_res["text"])

        # Miss with close spelling gives did_you_mean
        miss = self.graph.locate(self.ws_id, "AlphaHandlr", root_path=str(self.root))
        self.assertFalse(miss["found"])
        self.assertEqual(miss["reason"], "symbol_not_found")
        self.assertIn("AlphaHandler", miss["did_you_mean"])

        # Text present in source but not extracted as a symbol gives `symbol_not_extracted`
        not_ext = self.graph.locate(self.ws_id, "external_clean", root_path=str(self.root))
        self.assertFalse(not_ext["found"])
        self.assertEqual(not_ext["reason"], "symbol_not_extracted")

    def test_impact_and_degraded_graph_risk_unknown_safety(self) -> None:
        self.graph.sync(self.ws_id, str(self.root))

        # Container impact aggregates member callers
        imp = self.graph.impact(self.ws_id, "AlphaHandler", root_path=str(self.root))
        self.assertTrue(imp["found"])
        self.assertEqual(imp["graph_health"], "current")
        self.assertGreaterEqual(imp["production_dependents"], 1)
        self.assertGreaterEqual(imp["test_dependents"], 1)
        self.assertIn(imp["risk"], ("low", "medium", "high", "critical"))

        # Simulate a hollowed/degraded graph (delete edges) -> MUST withhold risk as "unknown"
        with self.conn:
            self.conn.execute("DELETE FROM code_edges WHERE workspace_id = ?", (self.ws_id,))
        degraded_imp = self.graph.impact(self.ws_id, "AlphaHandler", root_path=str(self.root))
        self.assertTrue(degraded_imp["found"])
        self.assertEqual(degraded_imp["graph_health"], "degraded")
        self.assertEqual(degraded_imp["risk"], "unknown")
        self.assertIn("Withheld", degraded_imp["risk_note"])

    def test_overview_and_workspace_cascade_delete_and_fifo_safety(self) -> None:
        # FIFO inside repo must not hang sync
        os.mkfifo(self.root / "pkg" / "hang.py")
        self.graph.sync(self.ws_id, str(self.root))
        ov = self.graph.overview(self.ws_id, str(self.root))
        self.assertEqual(ov["graph_health"], "current")
        self.assertIn("python", ov["languages"])
        self.assertIn("production", ov["roles"])
        self.assertTrue(ov["areas"])
        self.assertTrue(ov["hubs"])

        # Deleting the workspace cascades cleanly to all code_* tables
        with self.conn:
            self.conn.execute("DELETE FROM workspaces WHERE id = ?", (self.ws_id,))
        for tbl in ("code_files", "code_symbols", "code_edges", "code_graph_meta"):
            cnt = self.conn.execute(f"SELECT COUNT(*) AS n FROM {tbl}").fetchone()["n"]  # noqa: S608
            self.assertEqual(cnt, 0, f"{tbl} was not cleaned up by ON DELETE CASCADE")

    def test_skips_hidden_dirs_and_nested_git_worktrees(self) -> None:
        # Hidden worktree/tool dirs and nested git checkouts must not duplicate repository symbols.
        nested_hidden = self.root / ".worktree" / "pkg"
        nested_hidden.mkdir(parents=True)
        (nested_hidden / "base.py").write_text("class Handler:\n    pass\n", encoding="utf-8")

        nested_repo = self.root / "subcheckout"
        (nested_repo / ".git").mkdir(parents=True)
        (nested_repo / "dup.py").write_text("class Handler:\n    pass\n", encoding="utf-8")

        self.graph.sync(self.ws_id, str(self.root))
        loc = self.graph.locate(self.ws_id, "Handler")
        self.assertTrue(loc["found"])
        self.assertEqual([m["path"] for m in loc["matches"]], ["pkg/base.py"])

    def test_backward_compatible_migration_on_existing_db(self) -> None:
        # Simulate an older schema_version=1 database without code_* tables
        legacy_path = Path(self.tmp.name).resolve() / "legacy.db"
        raw = sqlite3.connect(legacy_path)
        raw.execute("CREATE TABLE workspaces (id TEXT PRIMARY KEY, name TEXT NOT NULL, root_path TEXT NOT NULL UNIQUE, created_at REAL NOT NULL)")
        raw.execute("INSERT INTO workspaces VALUES ('old-ws', 'old', '/tmp/old', 1.0)")
        raw.execute("PRAGMA user_version = 1")
        raw.commit()
        raw.close()

        conn2 = db_mod.connect(legacy_path)
        try:
            row = conn2.execute("SELECT name FROM workspaces WHERE id = 'old-ws'").fetchone()
            self.assertEqual(row["name"], "old")
            ver = conn2.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(ver, db_mod.SCHEMA_VERSION)
            # Additive tables exist and are queryable
            self.assertEqual(conn2.execute("SELECT COUNT(*) FROM code_symbols").fetchone()[0], 0)
        finally:
            conn2.close()


if __name__ == "__main__":
    unittest.main()
