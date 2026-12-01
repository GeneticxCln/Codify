"""Compact single-line key=value formatter for `inspect_symbol` tool output.

Designed to stay well below the conductor's 12,000-character tool-result cap
(`MAX_FORMAT_CHARS = 10_500`) while keeping health, risk, and miss diagnostics
ahead of detail rows so nothing load-bearing is ever truncated away.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

#: Hard ceiling below conductor's `MAX_TOOL_RESULT_CHARS` (12,000).
MAX_FORMAT_CHARS = 10_500

_NEEDS_QUOTE_RE = re.compile(r'[\s="\\\x00-\x1f]')


def kv_quote(raw: str) -> str:
    """Quote a value only when it contains whitespace, `=`, quotes, backslashes, or control chars."""
    if raw == "":
        return '""'
    if not _NEEDS_QUOTE_RE.search(raw):
        return raw
    escaped = (
        raw.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def kv_line(kind: str, fields: Sequence[tuple[str, Any]]) -> str:
    """Render one compact record line, omitting None, empty strings, and False booleans."""
    parts = [kind]
    for key, val in fields:
        if val is None or val is False:
            continue
        text = "true" if val is True else str(val)
        if text == "":
            continue
        parts.append(f"{key}={kv_quote(text)}")
    return " ".join(parts)


def _cap_lines(lines: list[str], budget: int = MAX_FORMAT_CHARS) -> str:
    out: list[str] = []
    used = 0
    for i, line in enumerate(lines):
        cost = len(line) + (1 if out else 0)
        if used + cost > budget - 80 and out:
            remaining = len(lines) - i
            out.append(kv_line("truncated", [("omitted_lines", remaining), ("reason", "output_cap")]))
            break
        out.append(line)
        used += cost
    return "\n".join(out)


def _format_miss(result: dict[str, Any]) -> str:
    lines: list[str] = []
    if result.get("graph_health") and result["graph_health"] != "current":
        lines.append(kv_line("graph", [("status", result["graph_health"])]))
    dym = result.get("did_you_mean") or []
    lines.append(
        kv_line(
            "miss",
            [
                ("target", result.get("target")),
                ("reason", result.get("reason", "symbol_not_found")),
                ("did_you_mean", ",".join(str(x) for x in dym) if dym else None),
            ],
        )
    )
    return "\n".join(lines)


def format_locate(result: dict[str, Any]) -> str:
    if not result.get("found"):
        return _format_miss(result)
    matches = result.get("matches") or []
    lines = [
        kv_line(
            "locate",
            [
                ("target", result.get("target")),
                ("shown", len(matches)),
                ("total", result.get("total")),
                ("ambiguous", bool(result.get("ambiguous"))),
                ("truncated", bool(result.get("truncated"))),
            ],
        )
    ]
    for m in matches:
        span = f"{m['line_start']}-{m['line_end']}" if m["line_end"] != m["line_start"] else str(m["line_start"])
        lines.append(
            kv_line(
                "symbol",
                [
                    ("id", m.get("id")),
                    ("name", m.get("qualified_name") or m.get("name")),
                    ("kind", m.get("kind")),
                    ("path", m.get("path")),
                    ("lines", span),
                    ("role", m.get("role") if m.get("role") != "production" else None),
                    ("sig", m.get("signature")),
                ],
            )
        )
    return _cap_lines(lines)


def format_read_symbol(result: dict[str, Any]) -> str:
    if not result.get("found"):
        return _format_miss(result)
    sym = result["symbol"]
    span = f"{sym['line_start']}-{sym['line_end']}"
    header = [
        kv_line(
            "read_symbol",
            [
                ("id", sym.get("id")),
                ("name", sym.get("qualified_name") or sym.get("name")),
                ("kind", sym.get("kind")),
                ("path", sym.get("path")),
                ("lines", span),
                ("role", sym.get("role") if sym.get("role") != "production" else None),
                ("ambiguous", bool(result.get("ambiguous"))),
                ("other_candidates", result.get("other_candidates") or None),
                ("truncated", bool(result.get("truncated"))),
            ],
        )
    ]
    body = str(result.get("text") or "")
    prefix = "\n".join(header) + "\n"
    remaining = max(200, MAX_FORMAT_CHARS - len(prefix) - 40)
    if len(body) > remaining:
        body = body[:remaining] + "\n... [symbol body truncated]"
    return prefix + body


def format_neighbors(result: dict[str, Any]) -> str:
    if not result.get("found"):
        return _format_miss(result)
    tgt = result["target"]
    rows = result.get("rows") or []
    span = f"{tgt['line_start']}-{tgt['line_end']}"
    lines = [
        kv_line(
            "neighbors",
            [
                ("id", tgt.get("id")),
                ("target", tgt.get("name")),
                ("kind", tgt.get("kind")),
                ("path", tgt.get("path")),
                ("lines", span),
                ("relation", result.get("relation")),
                ("shown", len(rows)),
                ("total", result.get("total")),
                ("ambiguous", bool(result.get("ambiguous"))),
                ("truncated", bool(result.get("truncated"))),
            ],
        )
    ]
    for r in rows:
        lines.append(
            kv_line(
                "edge",
                [
                    ("rel", r.get("relation")),
                    ("id", r.get("id")),
                    ("name", r.get("name")),
                    ("kind", r.get("kind")),
                    ("path", r.get("path")),
                    ("line", r.get("line_start")),
                    ("role", r.get("role") if r.get("role") != "production" else None),
                    ("tier", r.get("tier")),
                    ("via", r.get("via")),
                    ("depth", r.get("depth")),
                ],
            )
        )
    unresolved = result.get("unresolved_calls") or []
    if unresolved:
        lines.append(
            kv_line(
                "unresolved",
                [
                    ("count", result.get("unresolved_call_count", len(unresolved))),
                    ("names", ",".join(str(x) for x in unresolved)),
                ],
            )
        )
    for other in result.get("other_candidates") or []:
        lines.append(
            kv_line(
                "other_candidate",
                [
                    ("name", other.get("name")),
                    ("kind", other.get("kind")),
                    ("path", other.get("path")),
                    ("line", other.get("line_start")),
                ],
            )
        )
    return _cap_lines(lines)


def format_impact(result: dict[str, Any]) -> str:
    if not result.get("found"):
        return _format_miss(result)
    tgt = result["target"]
    lines: list[str] = []
    health = str(result.get("graph_health") or "current")
    if health != "current":
        lines.append(
            kv_line(
                "graph",
                [
                    ("status", health),
                    ("reason", result.get("health_reason")),
                ],
            )
        )
    lines.append(
        kv_line(
            "impact",
            [
                ("id", tgt.get("id")),
                ("target", tgt.get("name")),
                ("kind", tgt.get("kind")),
                ("path", tgt.get("path")),
                ("depth", result.get("depth")),
                ("risk", result.get("risk")),
                ("prod", result.get("production_dependents")),
                ("test", result.get("test_dependents")),
                ("files", result.get("affected_files")),
                ("overrides", result.get("overrides_count") or None),
                ("ambiguous", bool(result.get("ambiguous"))),
                ("truncated", bool(result.get("truncated"))),
                ("note", result.get("risk_note")),
            ],
        )
    )
    for m in result.get("top_members") or []:
        lines.append(
            kv_line(
                "top_member",
                [
                    ("name", m.get("name")),
                    ("kind", m.get("kind")),
                    ("callers", m.get("callers")),
                ],
            )
        )
    for d in result.get("dependents") or []:
        lines.append(
            kv_line(
                "dependent",
                [
                    ("depth", d.get("depth")),
                    ("via", d.get("via")),
                    ("id", d.get("id")),
                    ("name", d.get("name")),
                    ("kind", d.get("kind")),
                    ("path", d.get("path")),
                    ("line", d.get("line_start")),
                    ("role", d.get("role") if d.get("role") != "production" else None),
                ],
            )
        )
    return _cap_lines(lines)


def format_overview(result: dict[str, Any]) -> str:
    lines = [
        kv_line(
            "overview",
            [
                ("status", result.get("graph_health")),
                ("reason", result.get("health_reason") or None),
                ("files", result.get("files_indexed")),
                ("skipped", result.get("files_skipped") or None),
                ("parse_errors", result.get("parse_errors") or None),
                ("symbols", result.get("symbols_count")),
                ("edges", result.get("edges_count")),
                ("truncated", bool(result.get("truncated"))),
            ],
        )
    ]
    langs = result.get("languages") or {}
    if langs:
        lines.append(kv_line("languages", [(str(k), v) for k, v in langs.items()]))
    roles = result.get("roles") or {}
    if roles:
        lines.append(kv_line("roles", [(str(k), v) for k, v in roles.items()]))
    for area in result.get("areas") or []:
        lines.append(
            kv_line(
                "area",
                [
                    ("dir", area.get("dir")),
                    ("files", area.get("files")),
                    ("prod", area.get("production")),
                ],
            )
        )
    for hub in result.get("hubs") or []:
        lines.append(
            kv_line(
                "hub",
                [
                    ("fan_in", hub.get("fan_in")),
                    ("id", hub.get("id")),
                    ("name", hub.get("name")),
                    ("kind", hub.get("kind")),
                    ("path", hub.get("path")),
                    ("line", hub.get("line_start")),
                ],
            )
        )
    return _cap_lines(lines)
