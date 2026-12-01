"""Six-bucket file role classification for structural indexing and code search.

Classifies workspace-relative paths into one of six mutually exclusive roles:
`production`, `test`, `fixture`, `generated`, `external`, or `tooling`.

Why this lives in its own module: symbol navigation, blast-radius analysis, and code
scanning all need to distinguish production code from test doubles, fixtures, generated
stubs, vendored dependencies, and build scripts — without duplicating brittle heuristics.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

ROLES: tuple[str, ...] = ("production", "test", "fixture", "generated", "external", "tooling")
_TIE_ORDER: tuple[str, ...] = ("fixture", "test", "generated", "external", "tooling")

_DATA_EXT_RE = re.compile(r"\.(?:ya?ml|json|toml|md|txt|xml|proto|graphql)$", re.IGNORECASE)

_TEST_PATH_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/__tests__/", re.IGNORECASE), "path:__tests__"),
    (re.compile(r"/tests?/", re.IGNORECASE), "path:tests/"),
    (re.compile(r"/specs?/", re.IGNORECASE), "path:spec/"),
    (re.compile(r"/src/test/", re.IGNORECASE), "path:src/test/"),
    (re.compile(r"/testing/", re.IGNORECASE), "path:testing/"),
    (re.compile(r"/e2e/", re.IGNORECASE), "path:e2e/"),
    (re.compile(r"/[^/]*\.tests?/", re.IGNORECASE), "path:.Tests/"),
)

_TEST_FILE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\.test\.[^.]+$", re.IGNORECASE), "filename:.test."),
    (re.compile(r"\.spec\.[^.]+$", re.IGNORECASE), "filename:.spec."),
    (re.compile(r"Tests?\.[^.]+$"), "filename:Test(s)."),
    (re.compile(r"Spec\.(?:scala|groovy|kt|kts)$"), "filename:Spec."),
    (re.compile(r"_test\.[^.]+$", re.IGNORECASE), "filename:_test."),
    (re.compile(r"_spec\.[^.]+$", re.IGNORECASE), "filename:_spec."),
    (re.compile(r"^test_[^/]*\.py$"), "filename:test_*.py"),
    (re.compile(r"^conftest\.py$"), "filename:conftest.py"),
)

_TEST_SOURCE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"""from\s+['"](?:jest|vitest|mocha|chai|sinon|jasmine|@testing-library)"""), "import:js_test"),
    (re.compile(r"""require\(\s*['"](?:jest|vitest|mocha|chai|sinon|jasmine)['"]\s*\)"""), "import:js_test_require"),
    (re.compile(r"(?:^|\n)\s*(?:import|from)\s+(?:pytest|unittest)\b"), "import:python_test"),
    (re.compile(r"(?:^|\n)\s*#\[cfg\(test\)\]"), "attr:rust_cfg_test"),
    (re.compile(r"(?:^|\n)\s*import\s+org\.(?:junit|testng|mockito|scalatest)\b"), "import:jvm_test"),
    (re.compile(r"(?:^|\n)\s*using\s+(?:NUnit\.Framework|Xunit|Microsoft\.VisualStudio\.TestTools\.UnitTesting)\b"), "import:dotnet_test"),
)

_GO_TESTING_IMPORT_RE = re.compile(r"""^import\s*(?:\([^)]*"testing"|"testing")""", re.MULTILINE)

_FIXTURE_PATH_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/fixtures?/", re.IGNORECASE), "path:fixtures/"),
    (re.compile(r"/__fixtures__/", re.IGNORECASE), "path:__fixtures__/"),
    (re.compile(r"/__mocks__/", re.IGNORECASE), "path:__mocks__/"),
    (re.compile(r"/test/resources/", re.IGNORECASE), "path:test/resources/"),
    (re.compile(r"/testdata/", re.IGNORECASE), "path:testdata/"),
)

# Whole-word boundaries avoid matching production names like `resample.py` or `Stubborn.java`.
_FIXTURE_FILE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|[._-])fixtures?(?:[._-]|$)", re.IGNORECASE), "filename:fixture"),
    (re.compile(r"\.mock\.[^.]+$", re.IGNORECASE), "filename:.mock."),
    (re.compile(r"(?:^|[._-])(?:stubs?|Stubs?|STUBS?)(?:[._-]|$)|^Stub[A-Z]"), "filename:stub"),
    (re.compile(r"(?:^|[._-])(?:fakes?|Fakes?|FAKES?)(?:[._-]|$)|^Fake[A-Z]"), "filename:fake"),
    (re.compile(r"(?:^|[._-])samples?(?:[._-]|$)", re.IGNORECASE), "filename:sample"),
)

_GENERATED_PATH_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/generated/", re.IGNORECASE), "path:generated/"),
    (re.compile(r"/gen/", re.IGNORECASE), "path:gen/"),
    (re.compile(r"/\.gen/", re.IGNORECASE), "path:.gen/"),
)

_GENERATED_FILE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\.pb\.[^.]+$"), "filename:.pb."),
    (re.compile(r"_pb2\.py$"), "filename:_pb2.py"),
    (re.compile(r"\.gen\.[^.]+$"), "filename:.gen."),
    (re.compile(r"_generated\.[^.]+$"), "filename:_generated."),
    (re.compile(r"\.min\.(?:js|css)$", re.IGNORECASE), "filename:.min."),
    (re.compile(r"\.map$", re.IGNORECASE), "filename:.map"),
    (re.compile(r"(?:^package-lock\.json$|\.lock$)", re.IGNORECASE), "filename:lockfile"),
)

_GENERATED_SOURCE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^//\s*Code generated\b", re.MULTILINE), "marker:code_generated"),
    (re.compile(r"^//\s*DO NOT EDIT\b", re.MULTILINE), "marker:do_not_edit"),
    (re.compile(r"^#\s*Code generated\b", re.MULTILINE), "marker:code_generated_hash"),
    (re.compile(r"^#\s*DO NOT EDIT\b", re.MULTILINE), "marker:do_not_edit_hash"),
    (re.compile(r"^/\*\s*Generated by\b", re.MULTILINE), "marker:generated_by"),
    (re.compile(r"^(?://|/\*|#)\s*AUTO-GENERATED\b", re.MULTILINE | re.IGNORECASE), "marker:auto_generated"),
)

_EXTERNAL_PATH_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/vendor/", re.IGNORECASE), "path:vendor/"),
    (re.compile(r"/third[-_]?party/", re.IGNORECASE), "path:third_party/"),
    (re.compile(r"/extern/", re.IGNORECASE), "path:extern/"),
)

_TOOLING_PATH_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/scripts?/", re.IGNORECASE), "path:scripts/"),
    (re.compile(r"/tools?/", re.IGNORECASE), "path:tools/"),
    (re.compile(r"/ci/", re.IGNORECASE), "path:ci/"),
    (re.compile(r"/\.github/", re.IGNORECASE), "path:.github/"),
    (re.compile(r"/dev/", re.IGNORECASE), "path:dev/"),
)

_TOOLING_FILE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:GNU)?Makefile$", re.IGNORECASE), "filename:Makefile"),
    (re.compile(r"^Dockerfile[^/]*$", re.IGNORECASE), "filename:Dockerfile"),
    (re.compile(r"^docker-compose[^/]*\.ya?ml$", re.IGNORECASE), "filename:docker-compose"),
    (re.compile(r"\.config\.[^.]+$", re.IGNORECASE), "filename:.config."),
    (re.compile(r"^tsconfig[^/]*\.json$", re.IGNORECASE), "filename:tsconfig.json"),
    (re.compile(r"^\.eslintrc", re.IGNORECASE), "filename:.eslintrc"),
    (re.compile(r"^build\.[^.]+$", re.IGNORECASE), "filename:build."),
    (re.compile(r"^migrate\.[^.]+$", re.IGNORECASE), "filename:migrate."),
)


@dataclass(frozen=True)
class FileRole:
    """Classification verdict for one workspace file."""

    role: str
    confidence: float
    signals: tuple[str, ...]

    @property
    def is_non_production(self) -> bool:
        return self.role != "production"


def classify_file_role(rel_path: str, source: str = "") -> FileRole:
    """Classify a workspace-relative path (plus optional source head) into one of six roles.

    Checks path patterns, filename patterns, and optional source markers/imports.
    On a score tie, more specific non-production buckets win in order:
    `fixture > test > generated > external > tooling`.
    """
    posix = rel_path.replace("\\", "/").lstrip("/")
    normalized = f"/{posix}"
    filename = os.path.basename(posix)
    is_data = bool(_DATA_EXT_RE.search(filename))
    head = source[:4096] if source else ""

    scores: dict[str, float] = {}
    signals: dict[str, list[str]] = {}

    def apply(
        bucket: str,
        rules: tuple[tuple[re.Pattern[str], str], ...],
        subject: str,
        weight: float,
        skip_signal: str | None = None,
    ) -> None:
        for rx, sig in rules:
            if skip_signal is not None and sig == skip_signal:
                continue
            if rx.search(subject):
                scores[bucket] = scores.get(bucket, 0.0) + weight
                signals.setdefault(bucket, []).append(sig)
                return

    # Test
    apply("test", _TEST_PATH_RULES, normalized, 0.8, skip_signal="path:spec/" if is_data else None)
    apply("test", _TEST_FILE_RULES, filename, 0.9)
    if head:
        if filename.endswith(".go") and _GO_TESTING_IMPORT_RE.search(head):
            scores["test"] = scores.get("test", 0.0) + 0.5
            signals.setdefault("test", []).append("import:go_testing")
        else:
            apply("test", _TEST_SOURCE_RULES, head, 0.5)

    # Fixture
    apply("fixture", _FIXTURE_PATH_RULES, normalized, 0.8)
    apply("fixture", _FIXTURE_FILE_RULES, filename, 0.6)

    # Generated
    apply("generated", _GENERATED_PATH_RULES, normalized, 0.7)
    apply("generated", _GENERATED_FILE_RULES, filename, 0.8)
    if head:
        apply("generated", _GENERATED_SOURCE_RULES, head, 0.9)

    # External
    apply("external", _EXTERNAL_PATH_RULES, normalized, 0.9)

    # Tooling
    apply("tooling", _TOOLING_PATH_RULES, normalized, 0.6)
    apply("tooling", _TOOLING_FILE_RULES, filename, 0.7)

    best_role: str | None = None
    best_score = 0.0
    for candidate in _TIE_ORDER:
        score = scores.get(candidate, 0.0)
        if score > best_score:
            best_role = candidate
            best_score = score

    if best_role is not None and best_score >= 0.5:
        return FileRole(
            role=best_role,
            confidence=round(min(best_score, 1.0), 2),
            signals=tuple(signals.get(best_role, ())),
        )
    return FileRole(role="production", confidence=0.5, signals=())
