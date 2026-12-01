"""Incremental structural code graph persisted in `~/.codify/codify.db`.

Indexes workspace source files into `code_files`, `code_symbols`, `code_edges`,
and `code_graph_meta` using the zero-dependency extractors in `engine/code_extract.py`
and the six-bucket classifier in `engine/file_roles.py`.

Design invariants:
- Single SQLite database (`codify.db`) — zero external servers, zero Docker, zero
  hidden dotfiles written inside user workspaces.
- Incremental by `(mtime_ns, size_bytes)` + SHA-256 content digest + per-file
  `summary_sig`, re-resolving only changed files and their affected dependents.
- Safe single-FD `O_NONBLOCK` + `fstat` reads (`engine.library.read_bounded_bytes`),
  workspace symlink containment, and explicit coverage/truncation/health reporting.
- Honest blast-radius risk: whenever graph health is `degraded` or `partial`,
  `impact()` refuses to claim `risk="low"` and returns `risk="unknown"`.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import posixpath
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from engine.code_extract import (
    DEFAULT_REGISTRY,
    EXTRACTOR_VERSION,
    ExtractedCall,
    ExtractedFile,
    ExtractedImport,
    ExtractorRegistry,
    language_for_path,
)
from engine.file_roles import classify_file_role
from engine.library import (
    LibraryService,
    _is_outside_symlink,
    _walkable,
    is_text_name,
    looks_binary,
    read_bounded_bytes,
)

#: Hard caps keeping indexing fast and bounded on very large repositories.
MAX_INDEXED_FILES = 4_000
MAX_GRAPH_FILE_BYTES = 512_000
UNRESOLVED_CALLS_CAP = 20
MAX_OVERRIDE_DEPTH = 5
MAX_OVERRIDE_TYPES = 32
MAX_IMPACT_DEPTH = 3

CONTAINER_KINDS: frozenset[str] = frozenset({"file", "class", "interface", "trait"})
TYPE_KINDS: frozenset[str] = frozenset({"class", "interface", "trait"})
_ROLE_PRIORITY: dict[str, int] = {
    "production": 0,
    "tooling": 1,
    "test": 2,
    "fixture": 3,
    "generated": 4,
    "external": 5,
}


def file_node_id(workspace_id: str, rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lower()
    return hashlib.sha256(f"{workspace_id}:file:{norm}".encode()).hexdigest()[:16]


def symbol_node_id(workspace_id: str, rel_path: str, qualified_name: str) -> str:
    norm = rel_path.replace("\\", "/").lower()
    return hashlib.sha256(f"{workspace_id}:sym:{norm}:{qualified_name}".encode()).hexdigest()[:16]


def _import_stem_of_path(rel_path: str) -> str:
    posix = rel_path.replace("\\", "/")
    base = posixpath.basename(posix)
    stem, _ = posixpath.splitext(base)
    if stem in ("index", "__init__", "mod"):
        parent = posixpath.basename(posixpath.dirname(posix))
        return parent or stem
    return stem


def _module_key_of_path(rel_path: str) -> str:
    posix = rel_path.replace("\\", "/")
    no_ext, _ = posixpath.splitext(posix)
    if no_ext.endswith(("/__init__", "/index", "/mod")):
        no_ext = posixpath.dirname(no_ext)
    return no_ext.replace("/", ".").strip(".")


def _summary_signature(extracted: ExtractedFile) -> str:
    """Hash everything other files can bind to: declared names, bases, exports, and imports."""
    bindings: list[str] = []
    for sym in extracted.symbols:
        bindings.append(f"s:{sym.name}:{sym.qualified_name}:{sym.kind}:{','.join(sym.bases)}")
    for exp in extracted.exports:
        bindings.append(f"e:{exp}")
    for imp in extracted.imports:
        names = ",".join(f"{a}>{b}" for a, b in imp.imported_names)
        bindings.append(f"i:{imp.raw}:{imp.target_stem}:{names}")
    bindings.sort()
    payload = "\n".join(bindings).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:24]


def _collect_refs(extracted: ExtractedFile) -> list[str]:
    """Sorted unique identifier/stem tokens this file depends on for dependent invalidation."""
    refs: set[str] = set()
    for imp in extracted.imports:
        if imp.target_stem:
            refs.add(imp.target_stem)
        for orig, alias in imp.imported_names:
            if orig and orig != "*":
                refs.add(orig)
            if alias and alias != "*":
                refs.add(alias)
    for sym in extracted.symbols:
        for base in sym.bases:
            refs.add(base)
            if "." in base:
                refs.add(base.split(".")[-1])
    for call in extracted.calls:
        if call.local_callee:
            continue
        refs.add(call.callee_name)
        if "." in call.callee_name:
            head, tail = call.callee_name.rsplit(".", 1)
            refs.add(head)
            refs.add(tail)
        if call.receiver_type:
            refs.add(call.receiver_type)
    return sorted(refs)


def _serialize_imports(imports: tuple[ExtractedImport, ...]) -> str:
    return json.dumps(
        [
            {
                "raw": i.raw,
                "stem": i.target_stem,
                "names": [list(p) for p in i.imported_names],
                "rel": i.is_relative,
                "lvl": i.relative_level,
            }
            for i in imports
        ],
        separators=(",", ":"),
    )


def _serialize_calls(calls: tuple[ExtractedCall, ...]) -> str:
    return json.dumps(
        [
            {
                "caller": c.caller_qname,
                "callee": c.callee_name,
                "recv": c.receiver_name,
                "rtype": c.receiver_type,
                "bare": c.bare_call,
                "mem": c.member_call,
                "loc": c.local_callee,
            }
            for c in calls
        ],
        separators=(",", ":"),
    )


@dataclass(frozen=True)
class SyncStats:
    """Exact telemetry for one `sync()` run (used for diagnostics and incremental benchmarks)."""

    files_total: int
    files_parsed: int
    files_unchanged: int
    files_deleted: int
    dependents_reresolved: int
    files_skipped: int
    parse_errors: int
    truncated: bool
    full_rebuild: bool
    duration_ms: float


@dataclass(frozen=True)
class GraphHealth:
    """Honest freshness and completeness assessment of a workspace graph."""

    status: str  # "current" | "stale" | "partial" | "degraded"
    files_indexed: int
    files_skipped: int
    parse_errors: int
    symbols_count: int
    edges_count: int
    truncated: bool
    reason: str = ""


class CodeGraphService:
    """Manages incremental indexing and read-only structural queries in `codify.db`."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        registry: ExtractorRegistry | None = None,
        *,
        max_files: int = MAX_INDEXED_FILES,
    ) -> None:
        self._conn = conn
        self._registry = registry or DEFAULT_REGISTRY
        self._max_files = max_files

    # ── invalidation ─────────────────────────────────────────────────────────

    def invalidate_paths(self, workspace_id: str, rel_paths: list[str]) -> int:
        """Mark specific workspace paths stale so the next sync re-reads them regardless of mtime granularity."""
        if not rel_paths:
            return 0
        normalized = [p.replace("\\", "/").lstrip("/") for p in rel_paths if p]
        count = 0
        with self._conn:
            for rel in normalized:
                cur = self._conn.execute(
                    "UPDATE code_files SET mtime_ns = -1 WHERE workspace_id = ? AND rel_path = ?",
                    (workspace_id, rel),
                )
                count += cur.rowcount
        return count

    # ── workspace discovery ──────────────────────────────────────────────────

    def _discover_files(
        self, root_path: str
    ) -> tuple[dict[str, tuple[Path, int, int]], list[str], int, bool]:
        """Walk workspace under standard exclusions; returns `(files_by_rel, py_inits, skipped, truncated)`."""
        root = Path(root_path).resolve()
        discovered: dict[str, tuple[Path, int, int]] = {}
        py_inits: list[str] = []
        skipped = 0
        truncated = False
        pruned: set[str] = set()

        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = _walkable(dirnames, pruned)
            kept_dirs: list[str] = []
            for d in dirnames:
                if not is_text_name(d):
                    skipped += 1
                    continue
                # Skip hidden tool/cache/worktree directories (e.g. .claude, .worktrees, .direnv)
                # and nested git checkouts/worktrees that would duplicate the repository's symbols.
                if d.startswith("."):
                    continue
                sub = Path(dirpath) / d
                if _is_outside_symlink(root, sub):
                    skipped += 1
                    continue
                if (sub / ".git").exists():
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                if not is_text_name(name):
                    skipped += 1
                    continue
                full = Path(dirpath) / name
                if _is_outside_symlink(root, full):
                    skipped += 1
                    continue
                rel = full.relative_to(root).as_posix()
                if name == "__init__.py":
                    py_inits.append(rel)
                if language_for_path(rel) is None:
                    continue
                if len(discovered) >= self._max_files:
                    truncated = True
                    break
                try:
                    st = full.stat()
                except OSError:
                    skipped += 1
                    continue
                if st.st_size > MAX_GRAPH_FILE_BYTES:
                    skipped += 1
                    continue
                discovered[rel] = (full, st.st_mtime_ns, st.st_size)
            if truncated:
                break
        return discovered, sorted(py_inits), skipped, truncated

    # ── incremental sync ─────────────────────────────────────────────────────

    def sync(self, workspace_id: str, root_path: str, *, force: bool = False) -> SyncStats:
        """Incrementally synchronize a workspace's structural graph into `codify.db`."""
        t0 = time.perf_counter()
        discovered, py_inits, files_skipped, truncated = self._discover_files(root_path)

        meta_row = self._conn.execute(
            "SELECT extractor_version, python_packages_json FROM code_graph_meta WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()
        full_rebuild = (
            force
            or meta_row is None
            or str(meta_row["extractor_version"]) != EXTRACTOR_VERSION
        )
        old_py_inits: set[str] = set()
        if meta_row is not None:
            try:
                old_py_inits = set(json.loads(meta_row["python_packages_json"] or "[]"))
            except ValueError:
                old_py_inits = set()

        existing_rows = self._conn.execute(
            "SELECT rel_path, mtime_ns, size_bytes, sha256, summary_sig, parse_error, "
            "imports_json, calls_json, exports_json, refs_json, language, role "
            "FROM code_files WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchall()
        existing: dict[str, dict[str, Any]] = {str(r["rel_path"]): dict(r) for r in existing_rows}

        deleted_paths = sorted(set(existing) - set(discovered))
        if full_rebuild:
            candidate_paths = sorted(discovered)
        else:
            candidate_paths = [
                rel
                for rel, (_full, mtime_ns, size_bytes) in discovered.items()
                if rel not in existing
                or existing[rel]["mtime_ns"] != mtime_ns
                or existing[rel]["size_bytes"] != size_bytes
            ]

        # Fast-path exit when nothing on disk changed and extractor/packages match.
        py_init_diff = old_py_inits.symmetric_difference(set(py_inits))
        if not full_rebuild and not deleted_paths and not candidate_paths and not py_init_diff:
            parse_errors = sum(1 for r in existing.values() if r["parse_error"])
            with self._conn:
                self._conn.execute(
                    "UPDATE code_graph_meta SET files_indexed = ?, files_skipped = ?, "
                    "parse_errors = ?, truncated = ?, last_sync_at = ? WHERE workspace_id = ?",
                    (len(existing), files_skipped, parse_errors, int(truncated), time.time(), workspace_id),
                )
            return SyncStats(
                files_total=len(existing),
                files_parsed=0,
                files_unchanged=len(existing),
                files_deleted=0,
                dependents_reresolved=0,
                files_skipped=files_skipped,
                parse_errors=parse_errors,
                truncated=truncated,
                full_rebuild=False,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # Read & parse changed/added files (re-checking SHA-256 so touch-only edits skip re-parsing).
        parsed_files: dict[str, tuple[ExtractedFile, int, int, str, str, float, str, list[str]]] = {}
        touch_only: list[tuple[int, int, str]] = []
        changed_binding_names: set[str] = set()
        changed_paths_for_deps: set[str] = set(deleted_paths)

        # Capture symbol names from deleted files so their dependents re-resolve.
        if deleted_paths:
            for rel in deleted_paths:
                for row in self._conn.execute(
                    "SELECT name, qualified_name FROM code_symbols "
                    "WHERE workspace_id = ? AND rel_path = ? AND kind != 'file'",
                    (workspace_id, rel),
                ).fetchall():
                    changed_binding_names.add(str(row["name"]))
                    changed_binding_names.add(str(row["qualified_name"]))

        for rel in candidate_paths:
            full, mtime_ns, size_bytes = discovered[rel]
            loaded = read_bounded_bytes(full, MAX_GRAPH_FILE_BYTES, hard_size_limit=MAX_GRAPH_FILE_BYTES)
            if loaded is None:
                files_skipped += 1
                continue
            raw, st, _capped = loaded
            if looks_binary(raw[:2048]):
                files_skipped += 1
                continue
            digest = hashlib.sha256(raw).hexdigest()
            prev = existing.get(rel)
            if not full_rebuild and prev is not None and prev["sha256"] == digest:
                touch_only.append((st.st_mtime_ns, st.st_size, rel))
                continue
            source = raw.decode("utf-8", errors="replace")
            extracted = self._registry.extract(rel, source)
            if extracted is None:
                continue
            role_info = classify_file_role(rel, source)
            sig = _summary_signature(extracted)
            refs = _collect_refs(extracted)
            parsed_files[rel] = (
                extracted,
                st.st_mtime_ns,
                st.st_size,
                digest,
                role_info.role,
                role_info.confidence,
                sig,
                refs,
            )
            if prev is None or prev["summary_sig"] != sig:
                after_bindings: dict[str, set[str]] = {}
                for sym in extracted.symbols:
                    bkey = f"{sym.name}\0{sym.qualified_name}\0{sym.kind}\0{','.join(sym.bases)}"
                    after_bindings[bkey] = {sym.name, sym.qualified_name}
                if prev is None:
                    changed_paths_for_deps.add(rel)
                    for names in after_bindings.values():
                        changed_binding_names.update(names)
                else:
                    before_bindings: dict[str, set[str]] = {}
                    for row in self._conn.execute(
                        "SELECT name, qualified_name, kind, bases_json FROM code_symbols "
                        "WHERE workspace_id = ? AND rel_path = ? AND kind != 'file'",
                        (workspace_id, rel),
                    ).fetchall():
                        try:
                            b_list = json.loads(row["bases_json"] or "[]")
                        except ValueError:
                            b_list = []
                        bkey = f"{row['name']}\0{row['qualified_name']}\0{row['kind']}\0{','.join(str(x) for x in b_list)}"
                        before_bindings[bkey] = {str(row["name"]), str(row["qualified_name"])}
                    for k, names in before_bindings.items():
                        if k not in after_bindings:
                            changed_binding_names.update(names)
                    for k, names in after_bindings.items():
                        if k not in before_bindings:
                            changed_binding_names.update(names)
                    if prev["imports_json"] != _serialize_imports(extracted.imports):
                        changed_paths_for_deps.add(rel)

        now = time.time()
        with self._conn:
            if full_rebuild:
                self._conn.execute("DELETE FROM code_edges WHERE workspace_id = ?", (workspace_id,))
                self._conn.execute("DELETE FROM code_symbols WHERE workspace_id = ?", (workspace_id,))
                self._conn.execute("DELETE FROM code_files WHERE workspace_id = ?", (workspace_id,))
            else:
                for mtime_ns, size_bytes, rel in touch_only:
                    self._conn.execute(
                        "UPDATE code_files SET mtime_ns = ?, size_bytes = ? WHERE workspace_id = ? AND rel_path = ?",
                        (mtime_ns, size_bytes, workspace_id, rel),
                    )
                for rel in deleted_paths:
                    self._conn.execute(
                        "DELETE FROM code_edges WHERE workspace_id = ? AND (src_path = ? OR dst_path = ?)",
                        (workspace_id, rel, rel),
                    )
                    self._conn.execute(
                        "DELETE FROM code_symbols WHERE workspace_id = ? AND rel_path = ?",
                        (workspace_id, rel),
                    )
                    self._conn.execute(
                        "DELETE FROM code_files WHERE workspace_id = ? AND rel_path = ?",
                        (workspace_id, rel),
                    )

            # Upsert changed/parsed files & their symbols.
            for rel, (extracted, mtime_ns, size_bytes, digest, role, role_conf, sig, refs) in parsed_files.items():
                if not full_rebuild:
                    self._conn.execute(
                        "DELETE FROM code_edges WHERE workspace_id = ? AND src_path = ?",
                        (workspace_id, rel),
                    )
                    self._conn.execute(
                        "DELETE FROM code_symbols WHERE workspace_id = ? AND rel_path = ?",
                        (workspace_id, rel),
                    )
                self._conn.execute(
                    """INSERT OR REPLACE INTO code_files (
                        workspace_id, rel_path, mtime_ns, size_bytes, sha256, language,
                        role, role_confidence, parse_error, extractor_version, summary_sig,
                        imports_json, calls_json, exports_json, refs_json, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        workspace_id,
                        rel,
                        mtime_ns,
                        size_bytes,
                        digest,
                        extracted.language,
                        role,
                        role_conf,
                        int(extracted.parse_error),
                        EXTRACTOR_VERSION,
                        sig,
                        _serialize_imports(extracted.imports),
                        _serialize_calls(extracted.calls),
                        json.dumps(list(extracted.exports), separators=(",", ":")),
                        json.dumps(refs, separators=(",", ":")),
                        now,
                    ),
                )
                # File anchor node
                fid = file_node_id(workspace_id, rel)
                max_line = max((s.line_end for s in extracted.symbols), default=1)
                self._conn.execute(
                    """INSERT OR REPLACE INTO code_symbols (
                        id, workspace_id, rel_path, name, qualified_name, kind, container,
                        line_start, line_end, role, signature, bases_json,
                        unresolved_calls_json, unresolved_call_count
                    ) VALUES (?, ?, ?, ?, ?, 'file', NULL, 1, ?, ?, ?, '[]', '[]', 0)""",
                    (fid, workspace_id, rel, posixpath.basename(rel), rel, max_line, role, rel),
                )
                for sym in extracted.symbols:
                    sid = symbol_node_id(workspace_id, rel, sym.qualified_name)
                    self._conn.execute(
                        """INSERT OR REPLACE INTO code_symbols (
                            id, workspace_id, rel_path, name, qualified_name, kind, container,
                            line_start, line_end, role, signature, bases_json,
                            unresolved_calls_json, unresolved_call_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 0)""",
                        (
                            sid,
                            workspace_id,
                            rel,
                            sym.name,
                            sym.qualified_name,
                            sym.kind,
                            sym.container,
                            sym.line_start,
                            sym.line_end,
                            role,
                            sym.signature,
                            json.dumps(list(sym.bases), separators=(",", ":")),
                        ),
                    )

            # Determine which files need edge resolution.
            if full_rebuild:
                paths_to_resolve = sorted(parsed_files)
                dependents_count = 0
            else:
                dependent_paths = self._find_dependents(
                    workspace_id,
                    changed_binding_names,
                    changed_paths_for_deps,
                    exclude=set(parsed_files),
                    changed_py_inits=py_init_diff,
                )
                dependents_count = len(dependent_paths)
                paths_to_resolve = sorted(set(parsed_files) | dependent_paths)

            if paths_to_resolve:
                self._resolve_edges_for_paths(workspace_id, paths_to_resolve)

            counts = self._conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(parse_error), 0) AS errs "
                "FROM code_files WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            total_files = int(counts["n"]) if counts else 0
            parse_errors = int(counts["errs"]) if counts else 0
            self._conn.execute(
                """INSERT OR REPLACE INTO code_graph_meta (
                    workspace_id, extractor_version, files_indexed, files_skipped,
                    parse_errors, truncated, python_packages_json, last_sync_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    workspace_id,
                    EXTRACTOR_VERSION,
                    total_files,
                    files_skipped,
                    parse_errors,
                    int(truncated),
                    json.dumps(py_inits, separators=(",", ":")),
                    now,
                ),
            )

        return SyncStats(
            files_total=total_files,
            files_parsed=len(parsed_files),
            files_unchanged=max(0, total_files - len(parsed_files)),
            files_deleted=len(deleted_paths),
            dependents_reresolved=dependents_count,
            files_skipped=files_skipped,
            parse_errors=parse_errors,
            truncated=truncated,
            full_rebuild=full_rebuild,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    def _find_dependents(
        self,
        workspace_id: str,
        changed_names: set[str],
        changed_paths: set[str],
        *,
        exclude: set[str],
        changed_py_inits: set[str],
    ) -> set[str]:
        """Find untouched files whose references or imports may resolve differently after a change."""
        if not changed_names and not changed_paths and not changed_py_inits:
            return set()
        stems = {_import_stem_of_path(p) for p in changed_paths if _import_stem_of_path(p)}
        py_pkg_dirs: list[str] = []
        for init_rel in changed_py_inits:
            d = posixpath.dirname(init_rel)
            py_pkg_dirs.append("" if d in ("", ".") else f"{d}/")

        dependents: set[str] = set()
        rows = self._conn.execute(
            "SELECT rel_path, language, refs_json, imports_json FROM code_files WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchall()
        for row in rows:
            rel = str(row["rel_path"])
            if rel in exclude:
                continue
            if py_pkg_dirs and row["language"] == "python":
                if any(not d or rel.startswith(d) for d in py_pkg_dirs):
                    dependents.add(rel)
                    continue
            try:
                refs = set(json.loads(row["refs_json"] or "[]"))
            except ValueError:
                refs = set()
            if changed_names and (refs & changed_names):
                dependents.add(rel)
                continue
            if stems and (refs & stems):
                dependents.add(rel)
                continue
        return dependents

    def _resolve_edges_for_paths(self, workspace_id: str, target_paths: list[str]) -> None:
        """Resolve `CONTAINS`, `IMPORTS`, `EXTENDS`, and `CALLS` edges for `target_paths` against workspace symbols."""
        # Build lightweight lookup tables across all indexed files in this workspace.
        all_files = [
            dict(r)
            for r in self._conn.execute(
                "SELECT rel_path, language, role, imports_json, calls_json FROM code_files WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchall()
        ]
        files_by_rel: dict[str, dict[str, Any]] = {str(f["rel_path"]): f for f in all_files}
        files_by_modkey: dict[str, list[str]] = {}
        files_by_stem: dict[str, list[str]] = {}
        for rel in files_by_rel:
            mk = _module_key_of_path(rel)
            if mk:
                files_by_modkey.setdefault(mk, []).append(rel)
            st = _import_stem_of_path(rel)
            if st:
                files_by_stem.setdefault(st, []).append(rel)

        all_symbols = [
            dict(r)
            for r in self._conn.execute(
                "SELECT id, rel_path, name, qualified_name, kind, container, role, bases_json "
                "FROM code_symbols WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchall()
        ]
        syms_by_path: dict[str, list[dict[str, Any]]] = {}
        syms_by_path_qname: dict[tuple[str, str], dict[str, Any]] = {}
        syms_by_path_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
        syms_by_name: dict[str, list[dict[str, Any]]] = {}
        syms_by_qname: dict[str, list[dict[str, Any]]] = {}
        bases_by_type_name: dict[str, list[str]] = {}

        for sym in all_symbols:
            rel = str(sym["rel_path"])
            syms_by_path.setdefault(rel, []).append(sym)
            if sym["kind"] == "file":
                continue
            name = str(sym["name"])
            qname = str(sym["qualified_name"])
            syms_by_path_qname[(rel, qname)] = sym
            syms_by_path_name.setdefault((rel, name), []).append(sym)
            syms_by_name.setdefault(name, []).append(sym)
            syms_by_qname.setdefault(qname, []).append(sym)
            if sym["kind"] in TYPE_KINDS:
                try:
                    bases = json.loads(sym["bases_json"] or "[]")
                except ValueError:
                    bases = []
                if bases:
                    bases_by_type_name.setdefault(name, []).extend(str(b) for b in bases)

        def resolve_import_target(src_rel: str, imp: dict[str, Any]) -> str | None:
            raw = str(imp.get("raw") or "")
            stem = str(imp.get("stem") or "")
            is_rel = bool(imp.get("rel"))
            lvl = int(imp.get("lvl") or 0)
            src_dir = posixpath.dirname(src_rel)

            if is_rel:
                if raw.startswith(".") and "/" not in raw:
                    # Python relative import: `.foo` or `..bar`
                    up = max(0, lvl - 1)
                    base_dir = src_dir
                    for _ in range(up):
                        base_dir = posixpath.dirname(base_dir)
                    mod_tail = raw.lstrip(".").replace(".", "/")
                    candidate_base = posixpath.normpath(posixpath.join(base_dir, mod_tail)) if mod_tail else base_dir
                else:
                    # JS/TS/C relative path (`./foo`, `../bar/baz`)
                    clean_raw = raw
                    if clean_raw.startswith(("crate::", "self::", "super::")):
                        clean_raw = clean_raw.replace("::", "/")
                        if clean_raw.startswith("crate/"):
                            clean_raw = clean_raw[len("crate/") :]
                        elif clean_raw.startswith("self/"):
                            clean_raw = posixpath.join(src_dir, clean_raw[len("self/") :])
                        elif clean_raw.startswith("super/"):
                            clean_raw = posixpath.join(posixpath.dirname(src_dir), clean_raw[len("super/") :])
                    else:
                        clean_raw = posixpath.normpath(posixpath.join(src_dir, clean_raw))
                    candidate_base = clean_raw

                candidate_no_ext, _ = posixpath.splitext(candidate_base)
                for ext in (".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".java", ".c", ".cpp", ".h", ".hpp"):
                    for probe in (
                        f"{candidate_base}{ext}",
                        f"{candidate_no_ext}{ext}",
                        f"{candidate_no_ext}/__init__{ext}",
                        f"{candidate_no_ext}/index{ext}",
                        f"{candidate_no_ext}/mod{ext}",
                    ):
                        norm = probe.lstrip("./")
                        if norm in files_by_rel and norm != src_rel:
                            return norm

            # Module-path match (`engine.db` -> `engine/db.py`)
            dotted = raw.replace("/", ".").replace("::", ".").strip(".")
            for probe_key in (dotted, re_strip_ext(dotted)):
                hits = [p for p in files_by_modkey.get(probe_key, []) if p != src_rel]
                if hits:
                    return sorted(hits, key=lambda p: _ROLE_PRIORITY.get(str(files_by_rel[p]["role"]), 9))[0]

            # Stem fallback ONLY when unambiguous within workspace (preferring same top-level dir / production).
            if stem:
                candidates = [p for p in files_by_stem.get(stem, []) if p != src_rel]
                if len(candidates) == 1:
                    return candidates[0]
                if candidates:
                    same_dir = [p for p in candidates if posixpath.dirname(p) == src_dir]
                    if len(same_dir) == 1:
                        return same_dir[0]
            return None

        def pick_best(cands: list[dict[str, Any]]) -> dict[str, Any] | None:
            if not cands:
                return None
            if len(cands) == 1:
                return cands[0]
            ranked = sorted(
                cands,
                key=lambda s: (_ROLE_PRIORITY.get(str(s["role"]), 9), str(s["rel_path"]), int(s["id"][:6], 16)),
            )
            # Only resolve when top production candidate is uniquely best by role.
            if _ROLE_PRIORITY.get(str(ranked[0]["role"]), 9) < _ROLE_PRIORITY.get(str(ranked[1]["role"]), 9):
                return ranked[0]
            return None

        def resolve_typed_method(
            cur_rel: str,
            type_name: str,
            method_name: str,
            cur_bindings: dict[str, tuple[str, str]],
            cur_imports: list[str],
        ) -> tuple[dict[str, Any] | None, str, float]:
            """Resolve `Type.method`, walking local bases if not defined directly on `Type`."""
            queue: deque[str] = deque([type_name])
            visited: set[str] = set()
            steps = 0
            while queue and steps < 8:
                cur = queue.popleft()
                if cur in visited:
                    continue
                visited.add(cur)
                steps += 1
                qkey = f"{cur}.{method_name}"
                # Same file first
                hit = syms_by_path_qname.get((cur_rel, qkey))
                if hit is not None:
                    return hit, "type", 0.96
                # Explicit binding for the type
                if cur in cur_bindings:
                    dst_r, orig = cur_bindings[cur]
                    hit = syms_by_path_qname.get((dst_r, f"{orig}.{method_name}"))
                    if hit is not None:
                        return hit, "type", 0.95
                # Imported files
                imp_hits = [
                    syms_by_path_qname[(dst_r, qkey)]
                    for dst_r in cur_imports
                    if (dst_r, qkey) in syms_by_path_qname
                ]
                chosen = pick_best(imp_hits)
                if chosen is not None:
                    return chosen, "type", 0.9
                # Global unique qualified match
                chosen = pick_best(syms_by_qname.get(qkey, []))
                if chosen is not None:
                    return chosen, "type", 0.8
                for base in bases_by_type_name.get(cur, []):
                    queue.append(base.split(".")[-1])
            return None, "", 0.0

        edge_rows: list[tuple[str, str, str, str, str, str, float, str]] = []
        unresolved_updates: list[tuple[str, int, str]] = []

        for rel in target_paths:
            frow = files_by_rel.get(rel)
            if frow is None:
                continue
            self._conn.execute(
                "DELETE FROM code_edges WHERE workspace_id = ? AND src_path = ?",
                (workspace_id, rel),
            )
            fid = file_node_id(workspace_id, rel)
            file_syms = syms_by_path.get(rel, [])

            # 1. CONTAINS edges (file -> top-level symbols, class -> methods)
            class_id_by_name: dict[str, str] = {
                str(s["name"]): str(s["id"]) for s in file_syms if s["kind"] in TYPE_KINDS
            }
            for s in file_syms:
                if s["kind"] == "file":
                    continue
                parent_id = class_id_by_name.get(str(s["container"]), fid) if s["container"] else fid
                edge_rows.append((workspace_id, parent_id, str(s["id"]), "CONTAINS", rel, rel, 1.0, "same_file"))

            # 2. IMPORTS edges + explicit imported symbol bindings
            try:
                imports_list = json.loads(frow["imports_json"] or "[]")
            except ValueError:
                imports_list = []
            imported_files: list[str] = []
            explicit_bindings: dict[str, tuple[str, str]] = {}  # local_alias -> (dst_rel, orig_name)
            for imp in imports_list:
                dst_rel = resolve_import_target(rel, imp)
                if dst_rel is not None:
                    if dst_rel not in imported_files:
                        imported_files.append(dst_rel)
                    edge_rows.append(
                        (
                            workspace_id,
                            fid,
                            file_node_id(workspace_id, dst_rel),
                            "IMPORTS",
                            rel,
                            dst_rel,
                            0.95,
                            "import",
                        )
                    )
                    for pair in imp.get("names") or []:
                        if len(pair) == 2 and pair[0] != "*":
                            explicit_bindings[str(pair[1])] = (dst_rel, str(pair[0]))

            # 3. EXTENDS edges (class/interface/trait -> base types)
            for s in file_syms:
                if s["kind"] not in TYPE_KINDS:
                    continue
                try:
                    bases = json.loads(s["bases_json"] or "[]")
                except ValueError:
                    bases = []
                for base_raw in bases:
                    base_name = str(base_raw).split(".")[-1]
                    target_sym: dict[str, Any] | None = None
                    tier = ""
                    conf = 0.0
                    # (a) Explicit import binding
                    if base_name in explicit_bindings:
                        dst_r, orig = explicit_bindings[base_name]
                        cands = [x for x in syms_by_path_name.get((dst_r, orig), []) if x["kind"] in TYPE_KINDS]
                        if cands:
                            target_sym, tier, conf = cands[0], "binding", 0.98
                    # (b) Same file
                    if target_sym is None:
                        cands = [
                            x
                            for x in syms_by_path_name.get((rel, base_name), [])
                            if x["kind"] in TYPE_KINDS and x["id"] != s["id"]
                        ]
                        if cands:
                            target_sym, tier, conf = cands[0], "same_file", 0.98
                    # (c) Imported files
                    if target_sym is None:
                        imp_cands = [
                            x
                            for dst_r in imported_files
                            for x in syms_by_path_name.get((dst_r, base_name), [])
                            if x["kind"] in TYPE_KINDS
                        ]
                        chosen = pick_best(imp_cands)
                        if chosen is not None:
                            target_sym, tier, conf = chosen, "import", 0.9
                    # (d) Global unambiguous type
                    if target_sym is None:
                        glob_cands = [
                            x
                            for x in syms_by_name.get(base_name, [])
                            if x["kind"] in TYPE_KINDS and x["id"] != s["id"]
                        ]
                        chosen = pick_best(glob_cands)
                        if chosen is not None:
                            target_sym, tier, conf = chosen, "global", 0.7
                    if target_sym is not None:
                        edge_rows.append(
                            (
                                workspace_id,
                                str(s["id"]),
                                str(target_sym["id"]),
                                "EXTENDS",
                                rel,
                                str(target_sym["rel_path"]),
                                conf,
                                tier,
                            )
                        )

            # 4. CALLS edges (tiered resolution + unresolved_calls honesty)
            try:
                calls_list = json.loads(frow["calls_json"] or "[]")
            except ValueError:
                calls_list = []

            unresolved_by_src: dict[str, list[str]] = {}
            unresolved_seen: dict[str, set[str]] = {}

            for call in calls_list:
                caller_q = call.get("caller")
                caller_sym = syms_by_path_qname.get((rel, str(caller_q))) if caller_q else None
                src_id = str(caller_sym["id"]) if caller_sym is not None else fid
                callee = str(call.get("callee") or "")
                if not callee:
                    continue
                if call.get("loc"):
                    # Shadows a parameter/local variable — cannot bind to a workspace symbol.
                    continue

                bare = bool(call.get("bare"))
                member = bool(call.get("mem"))
                rtype = call.get("rtype")
                recv = call.get("recv")

                dst_sym: dict[str, Any] | None = None
                tier = ""
                conf = 0.0

                # Tier 1: Typed receiver (`Type.method`)
                if rtype and "." in callee:
                    tname, mname = callee.rsplit(".", 1)
                    dst_sym, tier, conf = resolve_typed_method(
                        rel, tname, mname, explicit_bindings, imported_files
                    )

                # Tier 2: Explicit import binding (`from mod import foo as alias` or `alias.fn()`)
                if dst_sym is None and not member:
                    if recv and recv in explicit_bindings:
                        dst_r, _orig = explicit_bindings[recv]
                        mname = callee.split(".")[-1]
                        cands = [x for x in syms_by_path_name.get((dst_r, mname), []) if x["container"] is None]
                        if cands:
                            dst_sym, tier, conf = cands[0], "binding", 0.95
                    elif callee in explicit_bindings:
                        dst_r, orig = explicit_bindings[callee]
                        cands = [x for x in syms_by_path_name.get((dst_r, orig), []) if x["container"] is None]
                        if cands:
                            dst_sym, tier, conf = cands[0], "binding", 0.95

                # Tier 3: Same-file top-level symbol (bare calls)
                if dst_sym is None and not member and "." not in callee:
                    cands = [
                        x
                        for x in syms_by_path_name.get((rel, callee), [])
                        if x["container"] is None and x["id"] != src_id
                    ]
                    if cands:
                        dst_sym, tier, conf = cands[0], "same_file", 0.95

                # Tier 4: Imported files (honoring bare vs member scope discipline)
                if dst_sym is None:
                    leaf = callee.split(".")[-1]
                    call_imp_cands: list[dict[str, Any]] = []
                    for dst_r in imported_files:
                        for x in syms_by_path_name.get((dst_r, leaf), []):
                            if bare and x["container"] is not None:
                                continue
                            if member and x["container"] is None:
                                continue
                            call_imp_cands.append(x)
                    chosen = pick_best(call_imp_cands)
                    if chosen is not None:
                        dst_sym, tier, conf = chosen, "import", 0.85

                # Tier 5: Unambiguous global fallback (only when single clear production target)
                if dst_sym is None:
                    leaf = callee.split(".")[-1]
                    glob_cands = []
                    for x in syms_by_name.get(leaf, []):
                        if x["id"] == src_id:
                            continue
                        if bare and x["container"] is not None:
                            continue
                        if member and x["container"] is None:
                            continue
                        glob_cands.append(x)
                    chosen = pick_best(glob_cands)
                    if chosen is not None:
                        dst_sym, tier, conf = chosen, "global", 0.65

                if dst_sym is not None and str(dst_sym["id"]) != src_id:
                    edge_rows.append(
                        (
                            workspace_id,
                            src_id,
                            str(dst_sym["id"]),
                            "CALLS",
                            rel,
                            str(dst_sym["rel_path"]),
                            conf,
                            tier,
                        )
                    )
                else:
                    bucket = unresolved_seen.setdefault(src_id, set())
                    if callee not in bucket:
                        bucket.add(callee)
                        unresolved_by_src.setdefault(src_id, []).append(callee)

            for src_id, names in unresolved_by_src.items():
                unresolved_updates.append(
                    (
                        json.dumps(names[:UNRESOLVED_CALLS_CAP], separators=(",", ":")),
                        len(names),
                        src_id,
                    )
                )

        if edge_rows:
            self._conn.executemany(
                """INSERT OR REPLACE INTO code_edges (
                    workspace_id, src_id, dst_id, predicate, src_path, dst_path, confidence, tier
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                edge_rows,
            )
        if unresolved_updates:
            self._conn.executemany(
                "UPDATE code_symbols SET unresolved_calls_json = ?, unresolved_call_count = ? WHERE id = ?",
                unresolved_updates,
            )

    # ── health & freshness ───────────────────────────────────────────────────

    def health(self, workspace_id: str, root_path: str | None = None) -> GraphHealth:
        """Report honest completeness/freshness status of the workspace's graph."""
        meta = self._conn.execute(
            "SELECT extractor_version, files_indexed, files_skipped, parse_errors, truncated, last_sync_at "
            "FROM code_graph_meta WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()
        if meta is None:
            return GraphHealth(
                status="degraded",
                files_indexed=0,
                files_skipped=0,
                parse_errors=0,
                symbols_count=0,
                edges_count=0,
                truncated=False,
                reason="workspace has not been indexed yet",
            )
        files_indexed = int(meta["files_indexed"])
        files_skipped = int(meta["files_skipped"])
        parse_errors = int(meta["parse_errors"])
        truncated = bool(meta["truncated"])
        sym_row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM code_symbols WHERE workspace_id = ? AND kind != 'file'",
            (workspace_id,),
        ).fetchone()
        edge_row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM code_edges WHERE workspace_id = ? AND predicate != 'CONTAINS'",
            (workspace_id,),
        ).fetchone()
        all_edge_row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM code_edges WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()
        symbols_count = int(sym_row["n"]) if sym_row else 0
        edges_count = int(edge_row["n"]) if edge_row else 0
        all_edges_count = int(all_edge_row["n"]) if all_edge_row else 0

        if str(meta["extractor_version"]) != EXTRACTOR_VERSION:
            return GraphHealth(
                status="stale",
                files_indexed=files_indexed,
                files_skipped=files_skipped,
                parse_errors=parse_errors,
                symbols_count=symbols_count,
                edges_count=edges_count,
                truncated=truncated,
                reason="extractor version changed since last sync",
            )
        if (
            files_indexed == 0
            or (symbols_count > 0 and all_edges_count == 0)
            or (files_indexed >= 2 and symbols_count >= 5 and edges_count == 0)
        ):
            return GraphHealth(
                status="degraded",
                files_indexed=files_indexed,
                files_skipped=files_skipped,
                parse_errors=parse_errors,
                symbols_count=symbols_count,
                edges_count=edges_count,
                truncated=truncated,
                reason="graph has no cross-file or call edges",
            )
        if truncated or (files_indexed > 0 and parse_errors / max(1, files_indexed) > 0.25):
            reason = (
                f"index hit file cap ({self._max_files})"
                if truncated
                else f"{parse_errors} of {files_indexed} files had parse errors"
            )
            return GraphHealth(
                status="partial",
                files_indexed=files_indexed,
                files_skipped=files_skipped,
                parse_errors=parse_errors,
                symbols_count=symbols_count,
                edges_count=edges_count,
                truncated=truncated,
                reason=reason,
            )
        # Quick spot check for stale invalidated files (mtime_ns = -1).
        inv_row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM code_files WHERE workspace_id = ? AND mtime_ns < 0",
            (workspace_id,),
        ).fetchone()
        if inv_row and int(inv_row["n"]) > 0:
            return GraphHealth(
                status="stale",
                files_indexed=files_indexed,
                files_skipped=files_skipped,
                parse_errors=parse_errors,
                symbols_count=symbols_count,
                edges_count=edges_count,
                truncated=truncated,
                reason=f"{int(inv_row['n'])} file(s) invalidated since last sync",
            )
        return GraphHealth(
            status="current",
            files_indexed=files_indexed,
            files_skipped=files_skipped,
            parse_errors=parse_errors,
            symbols_count=symbols_count,
            edges_count=edges_count,
            truncated=truncated,
        )

    # ── query helpers: resolution, diversity, miss diagnostics ───────────────

    def _round_robin_by_file(self, rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        """Rank candidates with role priority and round-robin file diversity so one noisy file doesn't crowd out others."""
        ordered = sorted(
            rows,
            key=lambda r: (
                _ROLE_PRIORITY.get(str(r["role"]), 9),
                0 if r["kind"] in TYPE_KINDS else 1,
                str(r["rel_path"]),
                int(r["line_start"]),
            ),
        )
        buckets: dict[str, deque[dict[str, Any]]] = {}
        bucket_order: list[str] = []
        for r in ordered:
            key = str(r["rel_path"])
            if key not in buckets:
                buckets[key] = deque()
                bucket_order.append(key)
            buckets[key].append(r)

        out: list[dict[str, Any]] = []
        while len(out) < limit and bucket_order:
            next_order: list[str] = []
            for key in bucket_order:
                if len(out) >= limit:
                    break
                out.append(buckets[key].popleft())
                if buckets[key]:
                    next_order.append(key)
            bucket_order = next_order
        return out

    def _query_candidates(
        self,
        workspace_id: str,
        target: str,
        *,
        kind: str | None = None,
        path: str | None = None,
        include_tests: bool = False,
    ) -> list[dict[str, Any]]:
        clean = target.strip()
        if not clean:
            return []
        params: list[Any] = [workspace_id]
        clauses = ["workspace_id = ?"]
        # Match by id prefix (8+ hex), exact qualified_name, exact name, or file path.
        if len(clean) >= 8 and all(c in "0123456789abcdefABCDEF" for c in clean):
            clauses.append("(id LIKE ? OR name = ? OR qualified_name = ?)")
            params.extend([f"{clean.lower()}%", clean, clean])
        elif "." in clean and "/" not in clean:
            clauses.append("(qualified_name = ? OR name = ?)")
            params.extend([clean, clean])
        elif "/" in clean:
            norm = clean.replace("\\", "/").lstrip("./")
            clauses.append("(rel_path = ? OR rel_path LIKE ?)")
            params.extend([norm, f"%/{norm}"])
        else:
            clauses.append("(name = ? OR qualified_name = ?)")
            params.extend([clean, clean])

        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if path:
            norm_p = path.replace("\\", "/").lstrip("./")
            clauses.append("(rel_path = ? OR rel_path LIKE ?)")
            params.extend([norm_p, f"%{norm_p}%"])
        if not include_tests:
            clauses.append("role NOT IN ('test', 'fixture')")

        sql = (
            "SELECT id, rel_path, name, qualified_name, kind, container, line_start, line_end, "
            "role, signature, unresolved_calls_json, unresolved_call_count "
            "FROM code_symbols WHERE " + " AND ".join(clauses)  # noqa: S608
        )
        rows = [dict(r) for r in self._conn.execute(sql, params).fetchall()]
        # If non-test filter found nothing, retry including tests so we don't hide a test-only symbol silently.
        if not rows and not include_tests:
            return self._query_candidates(workspace_id, target, kind=kind, path=path, include_tests=True)
        return rows

    def _diagnose_miss(
        self, workspace_id: str, root_path: str | None, target: str, path: str | None = None
    ) -> dict[str, Any]:
        """Classify why a target was not found and offer bounded `did_you_mean` suggestions."""
        all_names = [
            str(r["name"])
            for r in self._conn.execute(
                "SELECT DISTINCT name FROM code_symbols WHERE workspace_id = ? AND kind != 'file' LIMIT 5000",
                (workspace_id,),
            ).fetchall()
        ]
        suggestions = difflib.get_close_matches(target, all_names, n=5, cutoff=0.6)
        if not suggestions:
            lowered = target.lower()
            suggestions = [n for n in all_names if lowered in n.lower()][:5]

        reason = "symbol_not_found"
        meta = self._conn.execute(
            "SELECT files_indexed, truncated FROM code_graph_meta WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()
        if meta is None or int(meta["files_indexed"]) == 0:
            reason = "workspace_not_indexed"
        elif path:
            norm = path.replace("\\", "/").lstrip("./")
            row = self._conn.execute(
                "SELECT 1 FROM code_files WHERE workspace_id = ? AND (rel_path = ? OR rel_path LIKE ?)",
                (workspace_id, norm, f"%{norm}%"),
            ).fetchone()
            if row is None:
                reason = "file_not_indexed"
        if reason == "symbol_not_found" and root_path:
            # Check whether the text exists in source (helps tell "parser didn't extract it" from "doesn't exist").
            lib = LibraryService(root_path)
            try:
                sub = lib.search(target, glob=path)
                if sub.get("matches"):
                    reason = "symbol_not_extracted"
            except ValueError:
                pass
        return {
            "found": False,
            "target": target,
            "reason": reason,
            "did_you_mean": suggestions,
        }

    # ── public query operations ──────────────────────────────────────────────

    def locate(
        self,
        workspace_id: str,
        target: str,
        *,
        root_path: str | None = None,
        kind: str | None = None,
        path: str | None = None,
        include_tests: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        rows = self._query_candidates(
            workspace_id, target, kind=kind, path=path, include_tests=include_tests
        )
        if not rows:
            return self._diagnose_miss(workspace_id, root_path, target, path=path)
        shown = self._round_robin_by_file(rows, limit)
        return {
            "found": True,
            "target": target,
            "total": len(rows),
            "truncated": len(rows) > len(shown),
            "ambiguous": len(rows) > 1,
            "matches": [
                {
                    "id": str(r["id"])[:8],
                    "name": str(r["name"]),
                    "qualified_name": str(r["qualified_name"]),
                    "kind": str(r["kind"]),
                    "path": str(r["rel_path"]),
                    "line_start": int(r["line_start"]),
                    "line_end": int(r["line_end"]),
                    "role": str(r["role"]),
                    "signature": str(r["signature"]),
                }
                for r in shown
            ],
        }

    def read_symbol(
        self,
        workspace_id: str,
        root_path: str,
        target: str,
        *,
        kind: str | None = None,
        path: str | None = None,
        include_tests: bool = False,
    ) -> dict[str, Any]:
        rows = self._query_candidates(
            workspace_id, target, kind=kind, path=path, include_tests=include_tests
        )
        if not rows:
            return self._diagnose_miss(workspace_id, root_path, target, path=path)
        ranked = self._round_robin_by_file(rows, 5)
        chosen = ranked[0]
        line_start = max(1, int(chosen["line_start"]))
        line_end = max(line_start, int(chosen["line_end"]))
        span = line_end - line_start + 1
        lib = LibraryService(root_path)
        window = lib.read(str(chosen["rel_path"]), offset=line_start, limit=span)
        return {
            "found": True,
            "target": target,
            "ambiguous": len(rows) > 1,
            "other_candidates": len(rows) - 1,
            "symbol": {
                "id": str(chosen["id"])[:8],
                "name": str(chosen["name"]),
                "qualified_name": str(chosen["qualified_name"]),
                "kind": str(chosen["kind"]),
                "path": str(chosen["rel_path"]),
                "line_start": line_start,
                "line_end": line_end,
                "role": str(chosen["role"]),
                "signature": str(chosen["signature"]),
            },
            "text": window["text"],
            "lines": window["lines"],
            "total_lines": window.get("total_lines", line_end),
            "truncated": bool(window.get("char_truncated")) or span > window["lines"],
        }

    def _resolve_single(
        self,
        workspace_id: str,
        root_path: str | None,
        target: str,
        *,
        kind: str | None = None,
        path: str | None = None,
        include_tests: bool = False,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any] | None]:
        rows = self._query_candidates(
            workspace_id, target, kind=kind, path=path, include_tests=include_tests
        )
        if not rows:
            return None, [], self._diagnose_miss(workspace_id, root_path, target, path=path)
        ranked = self._round_robin_by_file(rows, 8)
        return ranked[0], ranked[1:], None

    def _override_family(self, workspace_id: str, sym: dict[str, Any]) -> list[dict[str, Any]]:
        """Walk `EXTENDS` up to 5 levels up/down (capped at 32 types) to find base/derived/sibling methods."""
        if sym["kind"] != "method" or not sym.get("container"):
            return []
        method_name = str(sym["name"])
        owner_row = self._conn.execute(
            "SELECT id, name, kind, rel_path FROM code_symbols "
            "WHERE workspace_id = ? AND rel_path = ? AND name = ? AND kind IN ('class', 'interface', 'trait')",
            (workspace_id, str(sym["rel_path"]), str(sym["container"])),
        ).fetchone()
        if owner_row is None:
            return []
        owner_id = str(owner_row["id"])

        def walk_types(start_id: str, direction: str) -> list[tuple[str, int]]:
            seen: set[str] = {start_id}
            out: list[tuple[str, int]] = []
            q: deque[tuple[str, int]] = deque([(start_id, 0)])
            while q and len(out) < MAX_OVERRIDE_TYPES:
                cur, depth = q.popleft()
                if depth >= MAX_OVERRIDE_DEPTH:
                    continue
                if direction == "up":
                    sql = "SELECT dst_id AS nxt FROM code_edges WHERE workspace_id = ? AND src_id = ? AND predicate = 'EXTENDS'"
                else:
                    sql = "SELECT src_id AS nxt FROM code_edges WHERE workspace_id = ? AND dst_id = ? AND predicate = 'EXTENDS'"
                for r in self._conn.execute(sql, (workspace_id, cur)).fetchall():
                    nxt = str(r["nxt"])
                    if nxt not in seen:
                        seen.add(nxt)
                        out.append((nxt, depth + 1))
                        q.append((nxt, depth + 1))
            return out

        ancestors = walk_types(owner_id, "up")
        descendants = walk_types(owner_id, "down")
        results: list[dict[str, Any]] = []
        seen_ids: set[str] = {str(sym["id"])}

        def find_method_on_type(type_id: str) -> dict[str, Any] | None:
            trow = self._conn.execute(
                "SELECT name, kind, rel_path FROM code_symbols WHERE id = ?", (type_id,)
            ).fetchone()
            if trow is None:
                return None
            mrow = self._conn.execute(
                "SELECT id, name, qualified_name, kind, rel_path, line_start, line_end, role "
                "FROM code_symbols WHERE workspace_id = ? AND rel_path = ? AND container = ? AND name = ?",
                (workspace_id, str(trow["rel_path"]), str(trow["name"]), method_name),
            ).fetchone()
            if mrow is None:
                return None
            out = dict(mrow)
            out["owner_name"] = str(trow["name"])
            out["owner_kind"] = str(trow["kind"])
            return out

        base_root_ids: list[tuple[str, str]] = []
        for anc_id, depth in ancestors:
            hit = find_method_on_type(anc_id)
            if hit and str(hit["id"]) not in seen_ids:
                seen_ids.add(str(hit["id"]))
                rel_kind = "implements" if hit["owner_kind"] in ("interface", "trait") else "overrides"
                results.append(
                    {
                        "relation": rel_kind,
                        "id": str(hit["id"])[:8],
                        "name": str(hit["qualified_name"]),
                        "kind": str(hit["kind"]),
                        "path": str(hit["rel_path"]),
                        "line_start": int(hit["line_start"]),
                        "role": str(hit["role"]),
                        "depth": depth,
                    }
                )
                base_root_ids.append((anc_id, str(hit["owner_name"])))

        for desc_id, depth in descendants:
            hit = find_method_on_type(desc_id)
            if hit and str(hit["id"]) not in seen_ids:
                seen_ids.add(str(hit["id"]))
                results.append(
                    {
                        "relation": "overridden_by",
                        "id": str(hit["id"])[:8],
                        "name": str(hit["qualified_name"]),
                        "kind": str(hit["kind"]),
                        "path": str(hit["rel_path"]),
                        "line_start": int(hit["line_start"]),
                        "role": str(hit["role"]),
                        "depth": depth,
                    }
                )

        # Sibling implementations of the same ancestor base method
        for base_id, base_name in base_root_ids[:4]:
            for sib_id, depth in walk_types(base_id, "down"):
                if sib_id == owner_id:
                    continue
                hit = find_method_on_type(sib_id)
                if hit and str(hit["id"]) not in seen_ids:
                    seen_ids.add(str(hit["id"]))
                    results.append(
                        {
                            "relation": "sibling",
                            "via": base_name,
                            "id": str(hit["id"])[:8],
                            "name": str(hit["qualified_name"]),
                            "kind": str(hit["kind"]),
                            "path": str(hit["rel_path"]),
                            "line_start": int(hit["line_start"]),
                            "role": str(hit["role"]),
                            "depth": depth,
                        }
                    )
        return results

    def neighbors(
        self,
        workspace_id: str,
        target: str,
        *,
        root_path: str | None = None,
        relation: str = "all",
        kind: str | None = None,
        path: str | None = None,
        include_tests: bool = False,
        limit: int = 30,
    ) -> dict[str, Any]:
        chosen, others, miss = self._resolve_single(
            workspace_id, root_path, target, kind=kind, path=path, include_tests=include_tests
        )
        if miss is not None or chosen is None:
            return miss or {"found": False, "target": target, "reason": "symbol_not_found", "did_you_mean": []}

        sym_id = str(chosen["id"])
        rel_path = str(chosen["rel_path"])
        fid = file_node_id(workspace_id, rel_path)
        want = {relation} if relation != "all" else {"callers", "callees", "imports", "imported_by", "overrides"}
        rows_out: list[dict[str, Any]] = []

        def fetch_sym(sid: str) -> dict[str, Any] | None:
            r = self._conn.execute(
                "SELECT id, name, qualified_name, kind, rel_path, line_start, role FROM code_symbols WHERE id = ?",
                (sid,),
            ).fetchone()
            return dict(r) if r is not None else None

        def keep_role(role: str) -> bool:
            return include_tests or role not in ("test", "fixture")

        if "callers" in want:
            for e in self._conn.execute(
                "SELECT src_id, confidence, tier FROM code_edges WHERE workspace_id = ? AND dst_id = ? AND predicate = 'CALLS'",
                (workspace_id, sym_id),
            ).fetchall():
                s = fetch_sym(str(e["src_id"]))
                if s and keep_role(str(s["role"])):
                    rows_out.append(
                        {
                            "relation": "caller",
                            "id": str(s["id"])[:8],
                            "name": str(s["qualified_name"]),
                            "kind": str(s["kind"]),
                            "path": str(s["rel_path"]),
                            "line_start": int(s["line_start"]),
                            "role": str(s["role"]),
                            "tier": str(e["tier"]),
                        }
                    )

        if "callees" in want:
            for e in self._conn.execute(
                "SELECT dst_id, confidence, tier FROM code_edges WHERE workspace_id = ? AND src_id = ? AND predicate = 'CALLS'",
                (workspace_id, sym_id),
            ).fetchall():
                s = fetch_sym(str(e["dst_id"]))
                if s and keep_role(str(s["role"])):
                    rows_out.append(
                        {
                            "relation": "callee",
                            "id": str(s["id"])[:8],
                            "name": str(s["qualified_name"]),
                            "kind": str(s["kind"]),
                            "path": str(s["rel_path"]),
                            "line_start": int(s["line_start"]),
                            "role": str(s["role"]),
                            "tier": str(e["tier"]),
                        }
                    )

        if "imports" in want:
            for e in self._conn.execute(
                "SELECT dst_id, dst_path FROM code_edges WHERE workspace_id = ? AND src_id = ? AND predicate = 'IMPORTS'",
                (workspace_id, fid),
            ).fetchall():
                s = fetch_sym(str(e["dst_id"]))
                if s and keep_role(str(s["role"])):
                    rows_out.append(
                        {
                            "relation": "imports",
                            "id": str(s["id"])[:8],
                            "name": str(s["qualified_name"]),
                            "kind": "file",
                            "path": str(s["rel_path"]),
                            "line_start": 1,
                            "role": str(s["role"]),
                        }
                    )

        if "imported_by" in want:
            for e in self._conn.execute(
                "SELECT src_id, src_path FROM code_edges WHERE workspace_id = ? AND dst_id = ? AND predicate = 'IMPORTS'",
                (workspace_id, fid),
            ).fetchall():
                s = fetch_sym(str(e["src_id"]))
                if s and keep_role(str(s["role"])):
                    rows_out.append(
                        {
                            "relation": "imported_by",
                            "id": str(s["id"])[:8],
                            "name": str(s["qualified_name"]),
                            "kind": "file",
                            "path": str(s["rel_path"]),
                            "line_start": 1,
                            "role": str(s["role"]),
                        }
                    )

        if "overrides" in want:
            for ov in self._override_family(workspace_id, chosen):
                if keep_role(str(ov["role"])):
                    rows_out.append(ov)

        rows_out.sort(key=lambda r: (r["relation"], _ROLE_PRIORITY.get(str(r["role"]), 9), r["path"], r["line_start"]))
        try:
            unresolved = json.loads(chosen.get("unresolved_calls_json") or "[]")
        except ValueError:
            unresolved = []

        return {
            "found": True,
            "target": {
                "id": sym_id[:8],
                "name": str(chosen["qualified_name"]),
                "kind": str(chosen["kind"]),
                "path": rel_path,
                "line_start": int(chosen["line_start"]),
                "line_end": int(chosen["line_end"]),
                "role": str(chosen["role"]),
            },
            "ambiguous": bool(others),
            "other_candidates": [
                {"name": str(o["qualified_name"]), "kind": str(o["kind"]), "path": str(o["rel_path"]), "line_start": int(o["line_start"])}
                for o in others[:4]
            ],
            "relation": relation,
            "total": len(rows_out),
            "truncated": len(rows_out) > limit,
            "rows": rows_out[:limit],
            "unresolved_calls": unresolved,
            "unresolved_call_count": int(chosen.get("unresolved_call_count") or 0),
        }

    def impact(
        self,
        workspace_id: str,
        target: str,
        *,
        root_path: str | None = None,
        kind: str | None = None,
        path: str | None = None,
        depth: int = 2,
        include_tests: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Blast-radius analysis with container aggregation and degraded-graph `risk="unknown"` safety."""
        health = self.health(workspace_id, root_path)
        chosen, others, miss = self._resolve_single(
            workspace_id, root_path, target, kind=kind, path=path, include_tests=include_tests
        )
        if miss is not None or chosen is None:
            res = miss or {"found": False, "target": target, "reason": "symbol_not_found", "did_you_mean": []}
            res["graph_health"] = health.status
            return res

        clamped_depth = max(1, min(depth, MAX_IMPACT_DEPTH))
        sym_id = str(chosen["id"])
        sym_kind = str(chosen["kind"])
        rel_path = str(chosen["rel_path"])

        # Seed IDs: for a container (class/file/interface/trait), include its CONTAINS members too.
        seed_ids: list[str] = [sym_id]
        member_caller_counts: list[dict[str, Any]] = []
        if sym_kind in CONTAINER_KINDS:
            members = self._conn.execute(
                "SELECT id, qualified_name, kind, line_start FROM code_symbols "
                "WHERE id IN (SELECT dst_id FROM code_edges WHERE workspace_id = ? AND src_id = ? AND predicate = 'CONTAINS')",
                (workspace_id, sym_id),
            ).fetchall()
            for m in members:
                mid = str(m["id"])
                seed_ids.append(mid)
                cnt_row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM code_edges WHERE workspace_id = ? AND dst_id = ? AND predicate = 'CALLS'",
                    (workspace_id, mid),
                ).fetchone()
                cnt = int(cnt_row["n"]) if cnt_row else 0
                if cnt > 0:
                    member_caller_counts.append(
                        {"name": str(m["qualified_name"]), "kind": str(m["kind"]), "callers": cnt}
                    )
            member_caller_counts.sort(key=lambda x: (-x["callers"], x["name"]))

        # BFS upstream over CALLS, IMPORTS, and EXTENDS edges.
        visited: set[str] = set(seed_ids)
        queue: deque[tuple[str, int]] = deque((sid, 0) for sid in seed_ids)
        dependents: list[dict[str, Any]] = []
        prod_count = 0
        test_count = 0
        affected_files: set[str] = set()

        while queue:
            cur, d = queue.popleft()
            if d >= clamped_depth:
                continue
            for edge in self._conn.execute(
                "SELECT src_id, predicate FROM code_edges "
                "WHERE workspace_id = ? AND dst_id = ? AND predicate IN ('CALLS', 'IMPORTS', 'EXTENDS')",
                (workspace_id, cur),
            ).fetchall():
                src_id = str(edge["src_id"])
                if src_id in visited:
                    continue
                visited.add(src_id)
                srow = self._conn.execute(
                    "SELECT id, qualified_name, kind, rel_path, line_start, role FROM code_symbols WHERE id = ?",
                    (src_id,),
                ).fetchone()
                if srow is None:
                    continue
                role = str(srow["role"])
                if role in ("test", "fixture"):
                    test_count += 1
                else:
                    prod_count += 1
                    affected_files.add(str(srow["rel_path"]))
                if include_tests or role not in ("test", "fixture"):
                    dependents.append(
                        {
                            "id": src_id[:8],
                            "name": str(srow["qualified_name"]),
                            "kind": str(srow["kind"]),
                            "path": str(srow["rel_path"]),
                            "line_start": int(srow["line_start"]),
                            "role": role,
                            "via": str(edge["predicate"]).lower(),
                            "depth": d + 1,
                        }
                    )
                queue.append((src_id, d + 1))

        # Overrides also count as blast-radius risk for methods.
        overrides = self._override_family(workspace_id, chosen)

        # Risk classification — WITHHELD as "unknown" when graph health is degraded/partial/stale!
        if health.status in ("degraded", "partial", "stale"):
            risk = "unknown"
            risk_note = (
                f"Withheld ({health.status}): {health.reason or 'graph is incomplete'}, "
                "so low caller counts must not be treated as safe to change."
            )
        else:
            fan = prod_count + len(overrides)
            if fan >= 15 or len(affected_files) >= 8:
                risk = "critical"
            elif fan >= 6 or len(affected_files) >= 4:
                risk = "high"
            elif fan >= 2 or len(affected_files) >= 2:
                risk = "medium"
            else:
                risk = "low"
            risk_note = (
                f"{prod_count} production dependent(s) across {len(affected_files)} file(s), "
                f"{test_count} test dependent(s), {len(overrides)} override(s)."
            )

        dependents.sort(key=lambda r: (r["depth"], _ROLE_PRIORITY.get(str(r["role"]), 9), r["path"], r["line_start"]))
        return {
            "found": True,
            "target": {
                "id": sym_id[:8],
                "name": str(chosen["qualified_name"]),
                "kind": sym_kind,
                "path": rel_path,
                "line_start": int(chosen["line_start"]),
                "line_end": int(chosen["line_end"]),
                "role": str(chosen["role"]),
            },
            "ambiguous": bool(others),
            "graph_health": health.status,
            "health_reason": health.reason,
            "depth": clamped_depth,
            "risk": risk,
            "risk_note": risk_note,
            "production_dependents": prod_count,
            "test_dependents": test_count,
            "affected_files": len(affected_files),
            "top_members": member_caller_counts[:5],
            "overrides_count": len(overrides),
            "total_shown_pool": len(dependents),
            "truncated": len(dependents) > limit,
            "dependents": dependents[:limit],
        }

    def overview(self, workspace_id: str, root_path: str | None = None, *, limit: int = 15) -> dict[str, Any]:
        """Structural summary of the workspace: directories, language/role counts, top hubs, and health."""
        health = self.health(workspace_id, root_path)
        files = self._conn.execute(
            "SELECT rel_path, language, role FROM code_files WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchall()
        by_dir: dict[str, dict[str, int]] = {}
        by_lang: dict[str, int] = {}
        by_role: dict[str, int] = {}
        for f in files:
            rel = str(f["rel_path"])
            top = rel.split("/", 1)[0] if "/" in rel else "."
            entry = by_dir.setdefault(top, {"files": 0, "production": 0})
            entry["files"] += 1
            if str(f["role"]) == "production":
                entry["production"] += 1
            lang = str(f["language"])
            by_lang[lang] = by_lang.get(lang, 0) + 1
            role = str(f["role"])
            by_role[role] = by_role.get(role, 0) + 1

        # Top hubs by incoming CALLS / IMPORTS / EXTENDS from production files
        hubs_rows = self._conn.execute(
            """SELECT s.id, s.qualified_name, s.kind, s.rel_path, s.line_start, s.role, COUNT(*) AS fan_in
               FROM code_edges e
               JOIN code_symbols s ON s.id = e.dst_id
               WHERE e.workspace_id = ? AND e.predicate IN ('CALLS', 'IMPORTS', 'EXTENDS')
                 AND s.role = 'production'
               GROUP BY s.id
               ORDER BY fan_in DESC, s.rel_path ASC
               LIMIT ?""",
            (workspace_id, limit),
        ).fetchall()

        top_dirs = sorted(by_dir.items(), key=lambda kv: (-kv[1]["files"], kv[0]))[:limit]
        return {
            "graph_health": health.status,
            "health_reason": health.reason,
            "files_indexed": health.files_indexed,
            "files_skipped": health.files_skipped,
            "parse_errors": health.parse_errors,
            "symbols_count": health.symbols_count,
            "edges_count": health.edges_count,
            "truncated": health.truncated,
            "languages": dict(sorted(by_lang.items(), key=lambda kv: (-kv[1], kv[0]))),
            "roles": dict(sorted(by_role.items(), key=lambda kv: (-kv[1], kv[0]))),
            "areas": [{"dir": d, "files": info["files"], "production": info["production"]} for d, info in top_dirs],
            "hubs": [
                {
                    "id": str(r["id"])[:8],
                    "name": str(r["qualified_name"]),
                    "kind": str(r["kind"]),
                    "path": str(r["rel_path"]),
                    "line_start": int(r["line_start"]),
                    "fan_in": int(r["fan_in"]),
                }
                for r in hubs_rows
            ],
        }


def re_strip_ext(dotted: str) -> str:
    for suffix in (".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".java", ".c", ".cpp", ".h", ".hpp"):
        if dotted.endswith(suffix):
            return dotted[: -len(suffix)]
    return dotted
