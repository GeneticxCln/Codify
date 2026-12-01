"""The librarian's abilities: bounded, read-only access to the workspace.

Why this module exists: the pipeline used to plan blind. The planner received a
title and a description, and the fixer then read only the paths that blind planner
had guessed — so if the guess was wrong, no agent ever saw the right file. The
librarian is the slot that actually looks, and this is what it is allowed to look
with.

Two rules hold everywhere in here:

1. **Nothing here can change the workspace.** Reads and searches are pure Python;
   `git` and `run` go through `SandboxService` in read-only mode, which is the one
   place command allowlisting happens (no second validator to drift).
2. **Every call is bounded and reports its own truncation.** A librarian that
   silently sees one third of a repository produces confident wrong answers, which
   is worse than producing none — so each result carries `truncated` and the counts
   behind it, and the prompt tells the model to say when it could not see enough.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from engine.fs import GIT_DIRNAME, FileSystemService, PathEscapeError
from engine.sandbox import CANCEL_POLL_S, CommandNotAllowed, SandboxService
from engine.spawn_guard import Limits, guarded_argv, guarded_env
from collections.abc import Iterator
from typing import Any, BinaryIO

# Per-read cap. Big enough for a real source file, small enough that one read
# cannot fill a context window on its own.
MAX_READ_CHARS = 8_000
# The read window a line-range request may span. A model asking for "lines
# 1000-4000" wants the rest of the file, not a denial; a model asking for the
# whole 20k-line file gets told to page. Bounded like every other tool here.
MAX_READ_LINES = 400
# Regex search guards: a model-supplied pattern is untrusted input, and a
# catastrophic backtracking pattern (nested quantifiers over a long line) can
# hang the whole engine. Three layers: a pattern-length ceiling, a per-file-line
# match deadline, and the existing file/byte/match caps.
MAX_REGEX_PATTERN = 200
PER_LINE_REGEX_SECONDS = 0.5
# The regex search's two clocks. The soft one is checked between files, inside the worker, and
# ends a search that is merely large. The hard one is the only thing that can end a search whose
# *single match* never returns: CPython's `re` cannot be interrupted and holds the GIL, so no
# thread and no deadline in the same process bounds it — the worker is killed instead. The
# difference is the worker's start-up and the time to ship the answer back.
REGEX_BUDGET_S = PER_LINE_REGEX_SECONDS * 4
REGEX_HARD_LIMIT_S = REGEX_BUDGET_S + 0.5
# By absolute path, never `-m engine.regex_worker`: same reason as the spawn guard's own.
REGEX_WORKER = str(Path(__file__).resolve().parent / "regex_worker.py")
MAX_ROUND_CHARS = 60_000
MAX_MATCHES = 40
# How far a line-range read will scan a file to place its window (and to count
# the file's true line total). A cap keeps a multi-GB log from being read in
# full just to answer "lines 4500-4600"; past it the count is a floor and the
# result is already marked truncated.
MAX_RANGE_SCAN_BYTES = 32_000_000
# Searches walk the tree in sorted order and stop at these. Reported, never silent.
MAX_FILES_SCANNED = 800
MAX_SCAN_BYTES = 200_000
MAX_TREE_ENTRIES = 120
READ_ONLY_TIMEOUT_S = 20

# Directories that are never source: version control internals and package caches.
# This is a structural exclusion (they are not the user's code), not a content
# filter — an allowlist of file *suffixes* would be the hardcoded-list mistake.
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build",
    "target", ".next", ".nuxt", ".cache", "vendor", ".idea", ".vscode",
}
_SKIP_DIR_CANONICAL: dict[str, str] = {name.casefold(): name for name in SKIP_DIRS}

# How many of the pruned directories a reply names before it counts the rest. There are twenty names in
# `SKIP_DIRS` and a workspace can nest them, so the header's job is to point at where an answer might be, not to
# enumerate a tree.
SHOWN_SKIPPED_DIRS = 8
MAX_INDEX_BYTES = 2_000_000


def looks_binary(sample: bytes) -> bool:
    """A NUL byte in the first block means this is not text worth quoting."""
    return b"\x00" in sample


def _walkable(dirnames: list[str], pruned: set[str]) -> list[str]:
    """The subdirectories of one level a walk descends into, recording the ones it refuses.

    `SKIP_DIRS` is a deliberate structural exclusion — build output, dependency trees, caches — and it used to be a
    silent one: a needle that lived only under `dist/` came back as `0 matches in N files`, with `files_skipped: 0`
    beside it saying nothing had been skipped, because those files were never in the walker's count of what it saw.
    A reader is owed the difference between "not there" and "not looked at", so every strategy reports the names it
    met on the way past.

    **The names reported are members of `SKIP_DIRS`, never workspace text**: a directory is added here because it
    matched that constant, so a header built from this set quotes this module's own vocabulary. A repository cannot
    put words of its own into the reply through it, however it names its directories.
    """
    kept: list[str] = []
    for name in dirnames:
        canonical = _SKIP_DIR_CANONICAL.get(name.casefold())
        if canonical is not None:
            pruned.add(canonical)
        else:
            kept.append(name)
    return sorted(kept)


def fts5_available() -> bool:
    """Can this interpreter's sqlite rank a MATCH query at all?

    Asked through a probe, never assumed: FTS5 is a compile-time option of
    SQLite, and the answer on this box proves nothing about the next one. The
    index itself is held in memory and discarded, so availability is the only
    durable fact the module needs.
    """
    import sqlite3 as _sqlite3

    try:
        conn = _sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
            return True
        except _sqlite3.Error:
            return False
        finally:
            conn.close()
    except _sqlite3.Error:
        return False


def is_text_name(name: str) -> bool:
    """False for a name that is not UTF-8 text: bytes on disk that `os.walk` could only keep as surrogate escapes.

    A file called `b"bad\\xffname.txt"` comes back from the walk as `'bad\\udcffname.txt'`, a `str` that no provider
    request, JSON response or SQLite binding can encode, and that no tool of this engine can name over the wire in the
    first place (a model's JSON cannot spell the byte, and a query string's invalid UTF-8 becomes U+FFFD). The walkers
    leave such a name, and a directory with one, out and count it; see `docs/04` section 4.0.
    """
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_outside_symlink(root: Path, path: Path) -> bool:
    """True when path is a symlink the walkers must not open: out of the workspace, or into git's metadata.

    os.walk does not follow dir symlinks by default, but a symlinked *file*
    is still opened and read — leaking /etc/passwd into match events. Skip
    those; read() already refuses them via fs.resolve(). A link that lands in `.git`
    is refused for the same reason `fs.resolve` refuses it: `.git/config` holds the
    remote's URL, and a URL can carry a token.
    """
    try:
        if not path.is_symlink():
            return False
        real = path.resolve(strict=True)
        if real != root and root not in real.parents:
            return True
        return any(part.casefold() == GIT_DIRNAME for part in real.relative_to(root).parts)
    except (OSError, RuntimeError):
        return True


def _is_plain_file(path: Path) -> bool:
    """True when path (followed through a symlink) is a regular file, the only thing that is safe to open to read.

    A FIFO reports size 0, so it passes every size check, and opening it for reading blocks until a writer
    appears, which in a workspace is never. The worker thread that opened it is gone for good, and a cancel
    cannot reach a thread stuck inside `open`. A socket or a device is no better.
    """
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def open_plain_file(path: Path, display_path: str | None = None) -> tuple[BinaryIO, os.stat_result]:
    """Open a regular file once with `O_NONBLOCK` and verify its inode via `fstat` on the open descriptor.

    Checking `stat(path)` before `open(path)` leaves a TOCTOU window where the path can be swapped for a FIFO,
    device, or directory between the check and the open, and opening a FIFO without `O_NONBLOCK` blocks forever.
    Opening once with `O_NONBLOCK` and inspecting `fstat(fd)` ties every check and every subsequent read to the
    exact same inode.
    """
    label = display_path if display_path is not None else str(path)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(f"{label} is a directory")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(
                f"{label} is not a regular file (a pipe, socket or device) and is not opened"
            )
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    return fh, st


def read_bounded_bytes(
    path: Path,
    max_bytes: int,
    *,
    hard_size_limit: int | None = None,
) -> tuple[bytes, os.stat_result, bool] | None:
    """Read at most `max_bytes` from one open regular-file descriptor.

    Returns `(data, stat_result, truncated)` or `None` when the path is not a readable regular file or exceeds
    `hard_size_limit`. Reading in bounded chunks directly from the open descriptor ensures even a growing file
    or size-0 pseudo-file cannot bypass the byte cap.
    """
    try:
        fh, st = open_plain_file(path)
    except (OSError, ValueError):
        return None
    with fh:
        if hard_size_limit is not None and st.st_size > hard_size_limit:
            return None
        chunks: list[bytes] = []
        total = 0
        truncated = False
        while total < max_bytes:
            step = min(65_536, max_bytes - total)
            chunk = fh.read(step)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total >= max_bytes:
            # Probe one extra byte so growing files or size-0 mounts still report truncation honestly.
            if fh.read(1):
                truncated = True
        if st.st_size > max_bytes:
            truncated = True
        return b"".join(chunks), st, truncated


_TOO_EXPENSIVE = "regex took over {seconds:.1f}s — pattern too expensive"


class RegexWorkerTimeout(ValueError):
    """The worker was killed at its hard limit. A `ValueError`, as it always was, so every caller that refuses on one still does."""


class RegexWorkerCancelled(ValueError):
    """The person cancelled while the worker ran, and the worker's whole group was killed. A `ValueError`, like the timeout."""


def text_lines(text: str) -> list[str]:
    """The lines of `text` as every line number in this module counts them: separated by `\n`, and nothing else.

    `str.splitlines` also breaks on a form feed, a vertical tab, the file/group/record separators, NEL, U+2028 and
    U+2029, none of which `read_file` counts when it finds a line by its newlines. Used for a window and for a hit,
    it put a hit at a line number `read_file` did not agree with and cut a window short of the line it said it had.
    A final newline ends the last line rather than starting an empty one, and a `\r` before the `\n` is dropped, so
    `$` still means the end of a line in a file that ends its lines with two characters.
    """
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def scan_regex(root_path: str, pattern: str, glob: str | None, budget_s: float) -> dict[str, Any]:
    """The regex walk itself: every file under `root_path`, every line, the model's pattern.

    This runs in `engine/regex_worker.py` and nowhere else — see `LibraryService._search_regex`
    for why it must not run in the engine's own process. Raises `TimeoutError` when the soft
    budget is spent between files; a single match that never returns is the caller's kill.
    """
    rx = re.compile(pattern, re.IGNORECASE)
    deadline = time.monotonic() + budget_s
    matches: list[dict[str, Any]] = []
    files_scanned = 0
    files_skipped = 0
    odd_names = 0
    pruned: set[str] = set()
    byte_capped = 0
    truncated = False
    stopped = ""
    root = Path(root_path).resolve()
    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = _walkable(dirnames, pruned)
        odd_names += sum(not is_text_name(d) for d in dirnames)
        dirnames[:] = [d for d in dirnames if is_text_name(d)]
        dirnames[:] = [d for d in dirnames if not _is_outside_symlink(root, Path(dirpath) / d)]
        for name in sorted(filenames):
            if time.monotonic() > deadline:
                raise TimeoutError()
            if not is_text_name(name):
                odd_names += 1
                continue
            full = Path(dirpath) / name
            if _is_outside_symlink(root, full):
                files_skipped += 1
                continue
            rel = str(full.relative_to(root_path))
            if glob and not fnmatch.fnmatch(rel, glob):
                continue
            if files_scanned >= MAX_FILES_SCANNED:
                truncated = True
                stopped = "files"
                break
            loaded = read_bounded_bytes(full, MAX_SCAN_BYTES, hard_size_limit=MAX_INDEX_BYTES)
            if loaded is None:
                files_skipped += 1
                continue
            raw, _st, was_capped = loaded
            if was_capped:
                byte_capped += 1
            if looks_binary(raw[:2048]):
                files_skipped += 1
                continue
            files_scanned += 1
            for lineno, line in enumerate(text_lines(raw.decode("utf-8", errors="replace")), 1):
                if rx.search(line):
                    matches.append({"path": rel, "line": lineno, "text": line.strip()[:240]})
                    if len(matches) > MAX_MATCHES:
                        # The same one-past-the-cap rule the substring strategy uses, so an exactly-full list is not
                        # reported as a cut one. The matching line itself is dropped with the rest.
                        truncated = True
                        stopped = "matches"
                        matches = matches[:MAX_MATCHES]
                        break
            if truncated:
                break
        if truncated:
            break
    result: dict[str, Any] = {
        "query": pattern,
        "glob": glob,
        "regex": True,
        "matches": matches,
        "files_scanned": files_scanned,
        "files_skipped": files_skipped,
        "truncated": truncated,
    }
    if odd_names:
        result["non_utf8_names"] = odd_names
    if pruned:
        result["skipped_dirs"] = sorted(pruned)
    if stopped:
        result["stopped"] = stopped
    if byte_capped:
        result["byte_capped"] = byte_capped
    return result


# The worker reads files and runs regexes; it needs a few hundred MiB at most. Its address space is capped so a pathological
# input (a pattern that builds a huge match, a profile that reads a pathological file) costs a `MemoryError` in the worker
# and not the machine's memory, and it writes nothing, so it leaves no core file.
REGEX_WORKER_ADDRESS_SPACE = 2 * 1024**3


def _regex_worker_limits(budget_s: float) -> Limits:
    # CPU time is a second line behind the wall-clock kill: a worker that is somehow still burning a core when its
    # clock should have ended it is stopped by the kernel as well.
    return Limits(address_space=REGEX_WORKER_ADDRESS_SPACE, cpu_seconds=int(budget_s) + 30, core_bytes=0)


def _wait_for_worker(
    proc: subprocess.Popen[str], payload: str, hard_limit: float, cancel: threading.Event | None,
) -> tuple[str, str]:
    """The worker's output, waiting at most `hard_limit` seconds and giving up the moment `cancel` is set.

    Without a signal this is the one `communicate(timeout=...)` it always was. With one, the same wait is taken in
    `CANCEL_POLL_S` slices (the poll a running command uses), so a Cancel stops a long worker where it runs rather
    than after its clock. The payload goes in the first slice only: `communicate` keeps what it has not written.
    """
    if cancel is None:
        return proc.communicate(payload, timeout=hard_limit)
    deadline = time.monotonic() + hard_limit
    pending: str | None = payload
    while True:
        if cancel.is_set():
            raise RegexWorkerCancelled("stopped: the goal was cancelled — the scan worker was killed")
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, hard_limit)
        try:
            return proc.communicate(pending, timeout=min(CANCEL_POLL_S, left))
        except subprocess.TimeoutExpired:
            pending = None


def _run_regex_worker(request: dict[str, Any], cancel: threading.Event | None = None) -> dict[str, Any]:
    """Run one regex scan in a worker process and return its reply, or raise ValueError.

    Under the spawn guard like every process this engine starts, in a session of its own so
    the kill takes the whole group, and with a hard clock: `SIGKILL`, not `SIGTERM` — a
    process stuck inside `re` has nothing to clean up and does not run a handler anyway.
    A `cancel` that is set kills it the same way and raises `RegexWorkerCancelled`.
    """
    proc = subprocess.Popen(  # noqa: S603 — argv is sys.executable and a script path computed from __file__; the model's pattern travels as JSON on stdin, never in an argv
        guarded_argv([sys.executable, REGEX_WORKER]),
        cwd=request["root"],
        # What a stdlib script needs to start, and nothing of the engine's environment.
        env=guarded_env(
            {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ},
            _regex_worker_limits(float(request["budget_s"])),
        ),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        # The hard limit is the request's own soft budget plus start-up/serialization headroom:
        # scan jobs serialize larger rule/finding payloads, so they get at least 2.0s headroom
        # while regex searches keep the tight 3s production ceiling.
        base_margin = REGEX_HARD_LIMIT_S - REGEX_BUDGET_S
        margin = max(base_margin, 2.0) if request.get("op") == "scan" else base_margin
        hard_limit = float(request["budget_s"]) + margin
        out, err = _wait_for_worker(proc, json.dumps(request), hard_limit, cancel)
    except subprocess.TimeoutExpired:
        SandboxService._kill_group(proc.pid, sig=signal.SIGKILL)
        try:
            proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        raise RegexWorkerTimeout(_TOO_EXPENSIVE.format(seconds=request["budget_s"])) from None
    except BaseException:
        SandboxService._kill_group(proc.pid, sig=signal.SIGKILL)
        try:
            proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        raise
    try:
        reply = json.loads(out)
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        detail = (err or out or "").strip()[-300:] or f"exit {proc.returncode}"
        raise ValueError(f"regex search failed: {detail}")
    return reply


class LibraryService:
    """Read-only reconnaissance for one workspace."""

    def __init__(self, root_path: str, settings: Any = None, sandbox: SandboxService | None = None):
        self.root = str(Path(root_path).resolve())
        self._fs = FileSystemService(self.root)
        self.settings = settings
        self._sandbox = sandbox

    # ── reading ────────────────────────────────────────────────────────────────

    def read(self, path: str, offset: int | None = None, limit: int | None = None) -> dict[str, Any]:
        """Read one workspace file, truncated to MAX_READ_CHARS.

        Line ranges: `offset` is the 1-based first line, `limit` the number of
        lines (capped at MAX_READ_LINES). Ranges are how a model reaches the
        bottom half of a large file — before this, a head-truncated read made
        everything past the cap *unreachable*, and the model had to pretend the
        rest did not exist.

        Path escape is refused by FileSystemService, so `../../etc/passwd` raises
        rather than leaking: the model asks, the engine decides.
        """
        resolved = self._fs.resolve(path)
        fh, st = open_plain_file(resolved, display_path=path)
        total_size = st.st_size
        rel = str(resolved.relative_to(self.root))
        with fh:
            if offset is not None or limit is not None:
                # Normalize: 1-based, bounded window, reported back so the model can
                # tell (and say) when it is seeing a slice rather than the file.
                return self._read_line_window(
                    fh, rel, total_size,
                    max(1, offset or 1), max(1, min(limit or MAX_READ_LINES, MAX_READ_LINES)),
                )
            # Read only the prefix the cap can use — a multi-GB log file is a real
            # workspace resident, and read_bytes() on it is an OOM for a window we
            # throw 3/4 of away. total_size answers "was it truncated" without
            # loading the rest.
            raw = fh.read(MAX_READ_CHARS * 4)
        decoded = raw.decode("utf-8", errors="replace")
        text = decoded[:MAX_READ_CHARS]
        return {
            "path": rel,
            "text": text,
            # A trailing newline ends the last line; it does not start an empty
            # one. `splitlines()` is not used because it also breaks on form
            # feeds and U+2028, while this answer counts `\n` like wc does.
            "lines": text.count("\n") + (0 if not text or text.endswith("\n") else 1),
            "bytes": total_size,
            # Two different limits: bytes not read (the 4x read cap) and
            # characters not shown (the text cap). Comparing total bytes to the
            # character cap called a complete multibyte file truncated.
            "truncated": total_size > len(raw) or len(decoded) > MAX_READ_CHARS,
        }

    def _read_line_window(
        self, fh: BinaryIO, rel: str, total_size: int, start: int, window: int,
    ) -> dict[str, Any]:
        """A line window taken from where the lines actually are.

        Seeks to the byte where line `start` begins instead of slicing the
        head-capped text: windowing the first MAX_READ_CHARS characters made
        any range past the cap come back empty — defeating the one thing line
        ranges exist for, reaching the bottom half of a file the head hides.
        Scanning streams in bounded chunks, so placing a window in a multi-GB
        file costs no more than the chunks actually read.
        """
        start_byte: int | None = None
        newlines_before = 0
        newlines_after_start = 0
        consumed = 0
        eof_seen = False
        last_bytes = b""
        window_raw = b""
        window_lines: list[str] = []

        # Pass 1: find the byte offset where line `start` begins.
        while True:
            chunk = fh.read(MAX_SCAN_BYTES)
            if chunk:
                last_bytes = chunk[-1:]
            count = chunk.count(b"\n")
            if newlines_before + count >= start - 1:
                # Walk to the (start-1)th newline inside this chunk; the
                # window starts on the byte after it.
                idx = -1
                for _ in range((start - 1) - newlines_before):
                    idx = chunk.index(b"\n", idx + 1)
                start_byte = consumed + idx + 1
                break
            newlines_before += count
            consumed += len(chunk)
            if not chunk:
                eof_seen = True
                break
            if consumed > MAX_RANGE_SCAN_BYTES:
                break

        if start_byte is None:
            # Line `start` is beyond EOF (or the scan cap stopped us):
            # an empty window either way, with the exact line count when
            # EOF was reached and a floor when the cap was.
            total = newlines_before
            if eof_seen and total_size > 0 and last_bytes != b"\n":
                total += 1
            return {
                "path": rel, "text": "", "lines": 0, "offset": start,
                "window": window, "total_lines": total, "truncated": True,
            }

        # Pass 2: the window itself, from the real line start.
        fh.seek(start_byte)
        window_raw = fh.read(MAX_READ_CHARS * 4)
        if window_raw:
            last_bytes = window_raw[-1:]
        window_lines = text_lines(window_raw.decode("utf-8", errors="replace"))
        newlines_after_start = window_raw.count(b"\n")

        # Pass 3 (bounded): finish counting to EOF so the "of N" label is
        # the file's real line total, not a guess from the head. Past the
        # cap it stays a floor; `truncated` already marks the view partial.
        scan_after = 0
        while True:
            chunk = fh.read(MAX_SCAN_BYTES)
            if not chunk:
                eof_seen = True
                break
            if chunk:
                last_bytes = chunk[-1:]
            newlines_after_start += chunk.count(b"\n")
            scan_after += len(chunk)
            if scan_after > MAX_RANGE_SCAN_BYTES:
                break

        total = (start - 1) + newlines_after_start
        if eof_seen and total_size > 0 and last_bytes != b"\n":
            total += 1
        # A window that hits the char cap still stops cleanly: slice, then
        # re-trim to MAX_READ_CHARS so one read cannot balloon the prompt.
        sliced = window_lines[:window]
        joined = "\n".join(sliced)
        char_truncated = len(joined) > MAX_READ_CHARS
        if char_truncated:
            text = joined[:MAX_READ_CHARS]
            # Count only the lines actually retained after char truncation so
            # callers paging through large files do not skip cut-off lines.
            shown = text.count("\n") + (0 if not text or text.endswith("\n") else 1)
        else:
            text = joined
            # Count the lines actually sliced, not newlines in the joined text:
            # an empty window is 0 lines (the old +1 turned an empty file read
            # into "1 line" and produced ranges like "lines 100-99").
            shown = len(sliced)
        return {
            "path": rel,
            "text": text,
            "lines": shown,
            "offset": start,
            "window": window,
            "total_lines": total,
            # Range reads never claim to be the whole file.
            "truncated": True,
            **({"char_truncated": True} if char_truncated else {}),
        }

    def _walk_files(self, depth: int | None, odd: list[int] | None = None) -> Iterator[str]:
        """Every file under the root as a relative path, directory by directory, skipping what is not source.

        `depth` stops the descent that many directories down (None: all the way). Never descends through a symlink that
        points outside the workspace, and never into `SKIP_DIRS`. A name that is not UTF-8 text (`is_text_name`) is left
        out, a directory with one with everything under it, and counted into `odd[0]` when the caller passes a list.
        """
        base_depth = len(Path(self.root).parts)
        root = Path(self.root).resolve()
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d.casefold() not in _SKIP_DIR_CANONICAL)
            if odd is not None:
                odd[0] += sum(not is_text_name(d) for d in dirnames)
            dirnames[:] = [d for d in dirnames if is_text_name(d)]
            # Never descend through a symlink pointing outside the workspace.
            kept = []
            for d in dirnames:
                full = Path(dirpath) / d
                try:
                    if full.is_symlink():
                        resolved_dir = full.resolve(strict=True)
                        if resolved_dir != root and root not in resolved_dir.parents:
                            continue
                except (OSError, RuntimeError):
                    continue
                kept.append(d)
            dirnames[:] = kept
            here = Path(dirpath)
            if depth is not None and len(here.parts) - base_depth >= depth:
                dirnames[:] = []
            for name in sorted(filenames):
                if not is_text_name(name):
                    if odd is not None:
                        odd[0] += 1
                    continue
                yield str((here / name).relative_to(self.root))

    def tree(self, depth: int = 2) -> dict[str, Any]:
        """A shallow listing, so the first librarian call starts from the real tree.

        Cheap orientation instead of a dozen blind reads: which top-level dirs
        exist, where the tests and manifests live.
        """
        entries: list[str] = []
        truncated = False
        odd = [0]
        for rel in self._walk_files(depth, odd):
            entries.append(rel)
            if len(entries) >= MAX_TREE_ENTRIES:
                truncated = True
                break
        result: dict[str, Any] = {"files": entries, "truncated": truncated, "limit": MAX_TREE_ENTRIES}
        if odd[0]:
            result["non_utf8_names"] = odd[0]
        return result

    def list_files(self, limit: int) -> dict[str, Any]:
        """Every file path, to the bottom of the tree, for the editor's quick-open.

        Not `tree`: that is orientation for a model (two levels, 120 names). A person looking for `src/a/b/c/handler.py`
        needs all of them, in an order that does not depend on where the walk stopped, so what is kept is sorted. A tree
        bigger than `limit` is cut where the walk reaches it and says so.
        """
        found: list[str] = []
        odd = [0]
        for rel in self._walk_files(None, odd):
            found.append(rel)
            if len(found) > limit:
                break
        truncated = len(found) > limit
        result: dict[str, Any] = {"files": sorted(found[:limit]), "truncated": truncated, "limit": limit}
        if odd[0]:
            result["non_utf8_names"] = odd[0]
        return result

    # ── searching ──────────────────────────────────────────────────────────────

    def search(
        self,
        query: str,
        glob: str | None = None,
        regex: bool = False,
        mode: str | None = None,
        cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Search across the workspace: literal substring, ranked keyword, or bounded regex.

        Literal is the default and stays: every real question ("where is this
        symbol called") is a substring question. `regex=True` opens pattern
        power for structural questions ("find every `except.*pass`"), under hard
        caps — see MAX_REGEX_PATTERN / PER_LINE_REGEX_SECONDS — because a
        model-supplied pattern is still untrusted input. An invalid or oversized
        pattern raises ValueError (refusal-information, not a crash).

        `mode="keyword"` is the second strategy: the same walk, indexed in
        memory and ranked by BM25, for multi-word questions substring answers
        badly ("how do we validate provider urls") — a line carrying only one of
        the words never matches a substring, and the ranking tells the model
        which hits are about the whole question rather than the commonest word.
        """
        needle = (query or "").strip()
        if not needle:
            raise ValueError("empty search query")
        if regex:
            return self._search_regex(needle, glob, cancel)
        if mode == "keyword":
            return self._search_keyword(needle, glob, cancel)
        if mode is not None:
            raise ValueError(f"unknown search mode: {mode!r}")
        return self._search_substring(needle, glob, cancel)

    def _search_substring(
        self, needle: str, glob: str | None, cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Literal case-insensitive substring: the original search, unchanged.

        Its result shape is load-bearing — the evidence checker reads
        `matches[].path` and `files_scanned` to decide which cited paths were
        actually seen — so nothing about it moved when the keyword strategy
        arrived beside it.
        """
        lowered = needle.lower()
        matches: list[dict[str, Any]] = []
        files_scanned = 0
        files_skipped = 0
        odd_names = 0
        pruned: set[str] = set()
        byte_capped = 0
        truncated = False
        stopped = ""
        root = Path(self.root).resolve()

        for dirpath, dirnames, filenames in os.walk(self.root):
            if cancel is not None and cancel.is_set():
                truncated = True
                stopped = "cancelled"
                break
            dirnames[:] = _walkable(dirnames, pruned)
            odd_names += sum(not is_text_name(d) for d in dirnames)
            dirnames[:] = [d for d in dirnames if is_text_name(d)]
            dirnames[:] = [d for d in dirnames if not _is_outside_symlink(root, Path(dirpath) / d)]
            for name in sorted(filenames):
                if cancel is not None and cancel.is_set():
                    truncated = True
                    stopped = "cancelled"
                    break
                if not is_text_name(name):
                    odd_names += 1
                    continue
                full = Path(dirpath) / name
                if _is_outside_symlink(root, full):
                    files_skipped += 1
                    continue
                rel = str(full.relative_to(self.root))
                if glob and not fnmatch.fnmatch(rel, glob):
                    continue
                if files_scanned >= MAX_FILES_SCANNED:
                    truncated = True
                    stopped = "files"
                    break
                loaded = read_bounded_bytes(full, MAX_SCAN_BYTES, hard_size_limit=MAX_INDEX_BYTES)
                if loaded is None:
                    files_skipped += 1
                    continue
                raw, _st, was_capped = loaded
                if was_capped:
                    byte_capped += 1
                if looks_binary(raw[:2048]):
                    files_skipped += 1
                    continue
                files_scanned += 1
                for lineno, line in enumerate(text_lines(raw.decode("utf-8", errors="replace")), 1):
                    if lowered in line.lower():
                        matches.append({"path": rel, "line": lineno, "text": line.strip()[:240]})
                        # One row past the cap is what makes the claim exact: a file holding exactly MAX_MATCHES hits
                        # is complete, and calling it truncated would be the same kind of untrue statement as the
                        # other direction. The extra row proves there is more; it is dropped, not shown.
                        if len(matches) > MAX_MATCHES:
                            truncated = True
                            stopped = "matches"
                            matches = matches[:MAX_MATCHES]
                            break
                if truncated:
                    break
            if truncated:
                break

        result: dict[str, Any] = {
            "query": needle,
            "glob": glob,
            "matches": matches,
            "files_scanned": files_scanned,
            "files_skipped": files_skipped,
            "truncated": truncated,
        }
        if odd_names:
            result["non_utf8_names"] = odd_names
        if pruned:
            result["skipped_dirs"] = sorted(pruned)
        if stopped:
            result["stopped"] = stopped
        if byte_capped:
            result["byte_capped"] = byte_capped
        return result

    def _search_keyword(
        self, query: str, glob: str | None, cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        """BM25-ranked keyword search over an in-memory FTS5 index.

        One walk under the same caps as the substring strategy, each scanned
        file's lines indexed as one FTS5 row so ranking happens per file rather
        than per line. The index lives only for this call and inside this
        process — there is no second artifact for a workspace watcher to go
        stale, and no store outside the workspace for stored text to leak into.

        Two honest limits. Multi-line constructs (a function split across ten
        lines) rank as scattered single-line mentions, so the line-anchored
        shape both other strategies return is lost to a per-file hit; and the
        fallback is real, not a flag: when FTS5 is absent the probe fails and
        the *literal substring* answer is computed and labelled as such, so an
        uninstallable index degrades the answer rather than refusing it.
        """
        import sqlite3 as _sqlite3

        if not fts5_available():
            result = self._search_substring(query, glob, cancel)
            result["strategy"] = "substring_fallback"
            result["fts5"] = False
            return result

        rows: list[tuple[str, str]] = []  # (path, whole file as one document)
        files_scanned = 0
        files_skipped = 0
        odd_names = 0
        pruned: set[str] = set()
        byte_capped = 0
        truncated = False
        stopped = ""
        root = Path(self.root).resolve()
        for dirpath, dirnames, filenames in os.walk(self.root):
            if cancel is not None and cancel.is_set():
                truncated = True
                stopped = "cancelled"
                break
            dirnames[:] = _walkable(dirnames, pruned)
            odd_names += sum(not is_text_name(d) for d in dirnames)
            dirnames[:] = [d for d in dirnames if is_text_name(d)]
            dirnames[:] = [d for d in dirnames if not _is_outside_symlink(root, Path(dirpath) / d)]
            for name in sorted(filenames):
                if cancel is not None and cancel.is_set():
                    truncated = True
                    stopped = "cancelled"
                    break
                if not is_text_name(name):
                    odd_names += 1
                    continue
                full = Path(dirpath) / name
                if _is_outside_symlink(root, full):
                    files_skipped += 1
                    continue
                rel = str(full.relative_to(self.root))
                if glob and not fnmatch.fnmatch(rel, glob):
                    continue
                if files_scanned >= MAX_FILES_SCANNED:
                    truncated = True
                    stopped = "files"
                    break
                loaded = read_bounded_bytes(full, MAX_SCAN_BYTES, hard_size_limit=MAX_INDEX_BYTES)
                if loaded is None:
                    files_skipped += 1
                    continue
                raw, _st, was_capped = loaded
                if was_capped:
                    byte_capped += 1
                if looks_binary(raw[:2048]):
                    files_skipped += 1
                    continue
                files_scanned += 1
                rows.append((rel, raw.decode("utf-8", errors="replace")))
            if truncated:
                break

        if stopped == "cancelled" or (cancel is not None and cancel.is_set()):
            cancelled_result: dict[str, Any] = {
                "query": query,
                "glob": glob,
                "matches": [],
                "files_scanned": files_scanned,
                "files_skipped": files_skipped,
                "truncated": True,
                "stopped": "cancelled",
                "strategy": "fts5_bm25",
                "fts5": True,
            }
            if odd_names:
                cancelled_result["non_utf8_names"] = odd_names
            if pruned:
                cancelled_result["skipped_dirs"] = sorted(pruned)
            if byte_capped:
                cancelled_result["byte_capped"] = byte_capped
            return cancelled_result

        conn: Any = None
        try:
            conn = _sqlite3.connect(":memory:")
            conn.execute("CREATE VIRTUAL TABLE docs USING fts5(path UNINDEXED, body)")
            conn.executemany("INSERT INTO docs VALUES (?, ?)", rows)
            # An explicit ORDER BY bm25: FTS5's default order for MATCH is
            # unspecified, and the ranking *is* this strategy's point.
            #
            # One more row than the cap is asked for, so "there were more" is an
            # answer rather than a guess: an answer that exactly fills the cap is
            # complete, and `truncated` stays false for it.
            hits = conn.execute(
                "SELECT path, bm25(docs) FROM docs WHERE docs MATCH ? "
                "ORDER BY bm25(docs) LIMIT ?",
                (query, MAX_MATCHES + 1),
            ).fetchall()
        except _sqlite3.Error:
            # A query FTS5 itself refuses (a stray operator in the terms, say)
            # — or the connection failing to open at all — falls back the same
            # way a missing module would: the answer is computed the plain way
            # and labelled. The probe proved availability a moment ago; a
            # probe is not a guarantee about this call.
            result = self._search_substring(query, glob, cancel)
            result["strategy"] = "substring_fallback"
            result["fts5"] = True
            return result
        finally:
            if conn is not None:
                conn.close()

        if len(hits) > MAX_MATCHES:
            # The LIMIT cut the answer. Say so, as the substring and regex
            # strategies do, or a model reads "40 matches" as every file that
            # contains the word. Which cap it was is named, so the header says
            # what happened rather than that something did.
            truncated = True
            stopped = "matches"
            hits = hits[:MAX_MATCHES]

        result = {
            "query": query,
            "glob": glob,
            "matches": [
                {"path": path, "line": 0, "text": "(file matched; pass to read_file)"}
                for path, _rank in hits
            ],
            "files_scanned": files_scanned,
            "files_skipped": files_skipped,
            "truncated": truncated,
            "strategy": "fts5_bm25",
            "fts5": True,
        }
        if odd_names:
            result["non_utf8_names"] = odd_names
        if pruned:
            result["skipped_dirs"] = sorted(pruned)
        if stopped:
            result["stopped"] = stopped
        if byte_capped:
            result["byte_capped"] = byte_capped
        return result

    def _search_regex(self, pattern: str, glob: str | None, cancel: threading.Event | None = None) -> dict[str, Any]:
        """Bounded regex search: the literal walker with pattern guards.

        Same walker shape as `search` — SKIP_DIRS, binary sniff, byte caps, and the same `skipped_dirs` account of
        the directories the walk refused — so the two report identically. A pattern that runs over the time budget aborts the whole search
        with ValueError (reported to the model as a refusal, the same way an invalid pattern
        is) rather than hanging the engine or silently returning partial results.

        The match itself runs in `engine/regex_worker.py`, a process of its own that this
        method kills at `REGEX_HARD_LIMIT_S`. It cannot run here: a match holds the GIL and
        cannot be interrupted, so a thread — which is what this used to be called on — freezes
        the event loop, the health probe and Cancel for as long as the pattern takes.
        """
        if len(pattern) > MAX_REGEX_PATTERN:
            raise ValueError(f"regex pattern too long (>{MAX_REGEX_PATTERN} chars)")
        try:
            # Compiling is safe and fast; *matching* is the part that is not. Checking the
            # syntax here spares a process for the commonest mistake a model makes.
            re.compile(pattern, re.IGNORECASE)
        except (re.error, OverflowError, RecursionError) as exc:
            # `a{99999999999}` is an OverflowError and a deeply nested group a RecursionError, neither of
            # which is a `re.error`; left alone they end the goal instead of refusing the pattern.
            raise ValueError(f"invalid regex: {exc}") from exc

        reply = _run_regex_worker({
            "root": str(Path(self.root).resolve()),
            "pattern": pattern,
            "glob": glob,
            "budget_s": REGEX_BUDGET_S,
        }, cancel)
        if reply.get("ok"):
            result: dict[str, Any] = reply["result"]
            return result
        if reply.get("error") == "timeout":
            raise ValueError(_TOO_EXPENSIVE.format(seconds=REGEX_BUDGET_S))
        raise ValueError(f"invalid regex: {reply.get('error')}")

    # ── commands (through the one allowlist) ──────────────────────────────

    def git(self, args: list[str], *, cancel: threading.Event | None = None) -> dict[str, Any]:
        """Read-only git: history, diffs, blame. Writes are refused by the sandbox."""
        return self._command(["git", *[str(a) for a in args]], cancel=cancel)

    def run(self, argv: list[str], *, cancel: threading.Event | None = None) -> dict[str, Any]:
        """A read-only inspect command (ls, wc, read-only git)."""
        return self._command([str(a) for a in argv], cancel=cancel)

    def _command(self, argv: list[str], *, cancel: threading.Event | None = None) -> dict[str, Any]:
        # Raises CommandNotAllowed; the caller records the refusal and moves on
        # rather than failing the goal, exactly like the verifier's refusals.
        sandbox = self._sandbox if self._sandbox is not None else SandboxService(settings=self.settings)
        return sandbox.run_command(
            self.root, argv, timeout_s=READ_ONLY_TIMEOUT_S, mode="read_only",
            cancel=cancel, network=False,
        )


def format_read(result: dict[str, Any]) -> str:
    """Render a read for the model, including the part it must know about."""
    if "offset" in result:
        # A line-range read announces its slice: what it saw, of how many lines.
        # An empty window must not do the range math — lines-1 with lines=0
        # produced nonsense like "lines 50-49".
        if result.get("lines", 0) == 0:
            head = (
                f"--- {result['path']} (line {result['offset']} requested — empty range)"
            )
            return f"{head} of {result['total_lines']}"
        note = f" [truncated at {MAX_READ_CHARS} chars]" if result.get("char_truncated") else ""
        head = (
            f"--- {result['path']} lines {result['offset']}-{result['offset'] + result['lines'] - 1} "
            f"of {result['total_lines']}{note}"
        )
        body = result["text"]
        return f"{head}\n{body}" if body else f"{head} (empty range)"
    note = f" [truncated at {MAX_READ_CHARS} chars]" if result["truncated"] else ""
    return f"--- {result['path']} ({result['lines']} lines){note}\n{result['text']}"


def format_search(result: dict[str, Any]) -> str:
    kind = "regex" if result.get("regex") else "search"
    # No nested same-quote f-string: the inner expression needs Python 3.12 to
    # parse, while pyproject declares >=3.10 — the engine failed to import at
    # all on 3.10/3.11. Plain concatenation parses everywhere.
    glob_note = (" glob=" + str(result["glob"])) if result["glob"] else ""
    head = (
        f"--- {kind} {result['query']!r}"
        f"{glob_note}: "
        f"{len(result['matches'])} matches in {result['files_scanned']} files"
    )
    # The keyword strategy says what it did, because the shape of its answer is
    # different and a model that assumes line hits will misread a file hit.
    strategy = result.get("strategy")
    if strategy == "fts5_bm25":
        head += " — ranked by keyword (BM25), whole files, not lines"
    elif strategy == "substring_fallback":
        head += " — keyword index unavailable; literal substring results instead"
    if result["truncated"]:
        # Which cap ended it, when the walk knows. Three different facts used to read as the same word: a search
        # that listed every match there was and a search that never opened the later files both said "partial", and
        # the reader's next move differs — `glob` narrows the walk, nothing narrows a list of everything.
        why = str(result.get("stopped") or "")
        if why == "files":
            head += (
                f" (TRUNCATED — the walk stopped at its limit of {MAX_FILES_SCANNED} files, "
                "so later files were not searched; narrow it with `glob`)"
            )
        elif why == "matches":
            head += (
                f" (TRUNCATED — the limit of {MAX_MATCHES} matches was reached, "
                "so later matches are not listed)"
            )
        else:
            head += " (TRUNCATED — results are partial)"
    # Files longer than `MAX_SCAN_BYTES` are searched only in their first slice of bytes, and that used to be as
    # silent as the pruned directories: a needle past the slice in a large file came back as no match at all.
    if result.get("byte_capped"):
        capped = int(result["byte_capped"])
        head += (
            f"; {capped} file{'s' if capped != 1 else ''} read only in part "
            f"(the first {MAX_SCAN_BYTES:,} bytes of each were searched)"
        )
    if result["files_skipped"]:
        skipped = result["files_skipped"]
        head += f", {skipped} unreadable or binary file{'s' if skipped != 1 else ''} skipped"
    # The directories the walk refused, named. Without this the header's counts describe only the files that were
    # opened, and a reader takes "0 matches in 412 files" as an answer about the workspace: a needle living in
    # `dist/`, `vendor/` or `node_modules/` reads as absent, and `files_skipped: 0` says nothing was skipped. The
    # consequence is spelled out because it is the whole point of the clause.
    pruned = [str(name) for name in (result.get("skipped_dirs") or [])]
    if pruned:
        shown = ", ".join(pruned[:SHOWN_SKIPPED_DIRS])
        if len(pruned) > SHOWN_SKIPPED_DIRS:
            shown += f" and {len(pruned) - SHOWN_SKIPPED_DIRS} more"
        head += (
            f"; not searched: {shown} (directories this search skips by name — "
            "nothing inside them is in this result)"
        )
    if result.get("non_utf8_names"):
        odd = result["non_utf8_names"]
        # A search cut short never reached the names after the cut, so its count is a floor, and says so.
        floor = "at least " if result.get("truncated") else ""
        head += (
            f"; {floor}{odd} name{'s' if odd != 1 else ''} that {'are' if odd != 1 else 'is'} not valid UTF-8 left out, "
            "so not searched"
        )
    lines = [head]
    lines += [f"{m['path']}:{m['line']}: {m['text']}" for m in result["matches"]]
    return "\n".join(lines)


def format_command(result: dict[str, Any], *, keep: str = "head") -> str:
    """A command's result as text a model reads.

    `keep="head"` (the default) is for output whose start is the point: a `git log`, an `ls`, a search. `keep="tail"`
    is for a command that runs something, which prints its reason for failing last: a test runner's failed assertion,
    a traceback's final frame, the summary line. The conductor's `run_command` asks for the tail; it used to get the
    first 2,500 characters of a long run, which are progress dots (see `command_tail`).
    """
    argv = " ".join(result.get("argv") or [])
    out = (result.get("stdout") or "").strip()
    err = (result.get("stderr") or "").strip()
    cut = _end if keep == "tail" else _head
    if out and err:
        # Both, labelled. This used to print stdout *or* stderr, so a run that printed a banner on stdout and
        # its traceback on stderr showed the banner and hid the reason it failed.
        body = f"stdout:\n{cut(out, 2_500)}\nstderr:\n{cut(err, 1_500)}"
    else:
        body = cut(out or err, 4_000)
    return f"--- $ {argv} (exit {result.get('exit_code')})\n{body}"


def _end(text: str, limit: int) -> str:
    """The last `limit` characters, with a first line that says the start was cut."""
    if len(text) <= limit:
        return text
    return "… (output truncated; the end follows)\n" + text[-limit:]


def _head(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n… (output truncated)"


def _tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return "…" + text[-limit:]


def command_tail(result: dict[str, Any], limit: int = 2_000) -> str:
    """The end of what a command printed, for whoever has to act on a failure. Empty when it printed nothing.

    The *end*, not the start: a test runner puts its reason (the failed assertion, the traceback's last
    frame, the summary line) last, and the head of a long run is progress dots. Stderr gets up to half the
    budget and stdout the rest, so a command that is noisy on one stream cannot push the other out.
    """
    out = (result.get("stdout") or "").strip()
    err = (result.get("stderr") or "").strip()
    if not out and not err:
        return ""
    err_budget = min(len(err), limit // 2)
    out_budget = min(len(out), limit - err_budget)
    parts = []
    if out:
        parts.append(f"stdout:\n{_tail(out, out_budget)}")
    if err:
        parts.append(f"stderr:\n{_tail(err, err_budget)}")
    return "\n".join(parts)


__all__ = [
    "LibraryService",
    "CommandNotAllowed",
    "PathEscapeError",
    "format_read",
    "format_search",
    "format_command",
    "command_tail",
    "fts5_available",
    "MAX_READ_CHARS",
    "MAX_ROUND_CHARS",
]


# ── workspace knowledge ──────────────────────────────────────────────────────

# The file a workspace writes down what a previous run learned, and the only
# name it is read under. Deliberately not a dotted config, not a cache, and not
# in `~/.codify`: this is knowledge *about this repository*, it belongs in the
# repository, it is reviewed in a diff, and it dies with the clone.
ROOT_KNOWLEDGE_MD = "CODIFY.md"

# A prior, not an input. Large enough for a real architecture note, small enough
# that it cannot crowd out the workspace the librarian is about to read — and it
# is capped here rather than by the model's cooperation, because the whole risk
# of trusting a file is that it grows.
MAX_KNOWLEDGE_CHARS = 8_000

# A path-shaped token in a backtick pair is how prose names a file. Only
# backticked ones count: a bare "src/app.py" in running text is too weak a
# signal to call a knowledge file stale over.
_PATH_TOKEN = re.compile(r"`([^`\n]{1,200})`")


def _cited_paths(text: str) -> list[str]:
    """Path-shaped tokens in `text`, deduplicated, in first-seen order."""
    found: list[str] = []
    for raw in _PATH_TOKEN.findall(text):
        token = raw.strip()
        # A path needs a separator to be a path here, and a trailing period or
        # comma is prose punctuation rather than part of the name.
        token = token.rstrip(".,;:")
        if "/" not in token or token.startswith(("http://", "https://")):
            continue
        if token not in found:
            found.append(token)
    return found


def read_knowledge(
    root: str, tree_files: set[str] | None = None,
) -> dict[str, Any] | None:
    """The workspace's own knowledge, or None when it has none.

    Returns a dict rather than a bare string because every consumer needs the
    same three facts alongside the text: how much of it was read, whether it was
    cut short, and whether it names files this workspace no longer has.

    That last one is the whole reason this is not just "read the file". A
    knowledge file is written once and read for months; the repository moves
    under it. Paths it names that are gone from the tree are reported as stale
    so the librarian is told which parts of the prior to distrust, instead of
    being handed a confident description of a module that was deleted in March.

    `tree_files` is the librarian's own depth-limited listing, so "stale" here
    means "not in what we were shown" — a path deeper than the listing is
    reported, which is a mild false positive the prompt is careful about. Pass
    `None` for a caller with no listing: that is *no opinion*, and it must not
    degrade into an empty one, because "this file names nothing that exists" is
    a finding about a repository, and a caller that never looked would be
    reporting it anyway.
    """
    text = FileSystemService(root).read_text_or_none(ROOT_KNOWLEDGE_MD)
    if text is None or not text.strip():
        return None

    truncated = len(text) > MAX_KNOWLEDGE_CHARS
    if truncated:
        text = text[:MAX_KNOWLEDGE_CHARS]

    named = _cited_paths(text)
    stale = [p for p in named if p not in tree_files] if tree_files is not None else []
    return {
        "path": ROOT_KNOWLEDGE_MD,
        "text": text,
        "chars": len(text),
        "truncated": truncated,
        "paths": named[:20],
        "stale_paths": stale[:10],
    }


def format_knowledge(knowledge: dict[str, Any] | None) -> str:
    """Render the prior for a prompt, labelled so it cannot be read as fact.

    The wording is the load-bearing part. A prior that arrives without its
    caveats is a hallucination with a citation, and the librarian's evidence
    pack is built on the opposite premise — that a path in it was actually seen.
    """
    if not knowledge:
        return "(none — this workspace has written down nothing yet)"
    lines = [
        f"--- {knowledge['path']} — what a PREVIOUS run of Codify concluded ---",
        "This is a prior, NOT evidence. It was written by an earlier run and the "
        "repository may have moved since. Nothing in it is verified: a path named "
        "below is a claim about a file, and you have not opened it.",
    ]
    stale = knowledge.get("stale_paths") or []
    if stale:
        shown = ", ".join(stale[:5])
        lines += [
            "",
            f"STALE — do not rely on these: {shown}",
            f"The knowledge file names {len(stale)} path(s) that were NOT in the tree "
            "listing you were given. Either they were deleted, renamed or moved, or "
            "they are deeper than the listing reaches. Treat every claim about them "
            "as wrong until you open the file yourself and see it.",
        ]
    lines += ["", knowledge["text"], f"--- end {knowledge['path']} ---"]
    if knowledge.get("truncated"):
        lines.append(
            f"(truncated at {MAX_KNOWLEDGE_CHARS} of {len(knowledge['text'])}+ chars — "
            "the rest of that file was not read)"
        )
    lines.append(
        "Use it to aim your reads — a prior naming the right file saves a round. "
        "Cite nothing from it as evidence: every path in your pack must be one you "
        "opened, matched or saw listed."
    )
    return "\n".join(lines)
