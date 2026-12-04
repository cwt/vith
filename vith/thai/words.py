"""
Two-tier Thai/Lao syllable & word segmentation (libthai + TCC-lite
heuristic) and the word-span document walkers.

Split out of `vith/thai.py` (docs/bugs/075.md); `vith.thai` re-exports the
public names, so the import surface stays stable.
"""

import ctypes
import re
import sys
import threading
from bisect import bisect_left, bisect_right
from functools import lru_cache
from itertools import pairwise
from typing import Any, Callable, Pattern

from prompt_toolkit.document import Document

from .classify import (
    _THAI_BASE_CPS,
    is_combining_char,
    is_thai_base,
    is_thai_following_vowel,
    is_thai_leading_vowel,
    is_thai_or_lao,
    is_thai_right_attaching,
)
from .clusters import (  # noqa: F401
    current_line_and_col,
    next_cell_offset,
    prev_cell_offset,
    snap_to_cell_start,
)

# Shared by the Document/KeyProcessor patch wrappers in `vith/thai.py` and
# the ASCII fast-path delegates here (defined in this leaf module so both
# can import it without a cycle, docs/bugs/075.md).
_ORIGINAL_DOCUMENT_METHODS: dict[str, Callable[..., Any]] = {}
_ORIGINAL_KEY_PROCESSOR_METHODS: dict[str, Callable[..., Any]] = {}

# ---------------------------------------------------------------------------
# 3. Two-Tier Syllable & Word Segmentation (libthai + TCC-lite heuristic)
# ---------------------------------------------------------------------------

_LIBTHAI_PATHS: tuple[str, ...] = (
    "/opt/homebrew/lib/libthai.dylib",
    "/usr/local/lib/libthai.dylib",
    "/usr/lib/libthai.dylib",
    "/usr/local/lib64/libthai.so.0",
    "/usr/local/lib64/libthai.so",
    "/usr/local/lib/libthai.so.0",
    "/usr/local/lib/libthai.so",
    "/usr/lib64/libthai.so.0",
    "/usr/lib64/libthai.so",
    "/usr/lib/libthai.so.0",
    "/usr/lib/libthai.so",
    "/usr/lib/x86_64-linux-gnu/libthai.so.0",
    "/usr/lib/x86_64-linux-gnu/libthai.so",
    "/usr/lib/aarch64-linux-gnu/libthai.so.0",
    "/usr/lib/aarch64-linux-gnu/libthai.so",
    "/usr/lib/riscv64-linux-gnu/libthai.so.0",
    "/usr/lib/riscv64-linux-gnu/libthai.so",
    "libthai.so.0",
    "libthai.so",
    "libthai.dylib",
)


_UTF32_NATIVE = "utf-32-le" if sys.byteorder == "little" else "utf-32-be"


class _LibThaiWrapper:
    """
    Thread-safe wrapper around `libthai`'s wide-character word breaker
    (`th_brk_new`, `th_brk_wc_find_breaks`, `th_brk_delete`), ported from
    `szn/src/thai.zig:693-868`.
    """

    def __init__(self, lib: ctypes.CDLL, brk: int) -> None:
        self._lib = lib
        self._brk = ctypes.c_void_p(brk)
        self._call_lock = threading.Lock()

    def find_breaks(self, text: str) -> list[int]:
        n = len(text)
        if n <= 1:
            return []
        utf32_buf = (text + "\x00").encode(_UTF32_NATIVE)
        codepoints = (ctypes.c_uint32 * (n + 1)).from_buffer_copy(utf32_buf)
        pos_buf = (ctypes.c_int * n)()
        with self._call_lock:
            num_breaks = int(self._lib.th_brk_wc_find_breaks(self._brk, codepoints, pos_buf, n))
        if num_breaks <= 0:
            return []

        result: list[int] = []
        for i in range(num_breaks):
            raw = int(pos_buf[i])
            if 0 < raw < n:
                snapped = snap_to_cell_start(text, raw)
                if 0 < snapped < n and (not result or result[-1] != snapped):
                    result.append(snapped)
        return result


_libthai_lock = threading.Lock()
_libthai_initialized = False
_libthai_instance: _LibThaiWrapper | None = None


def _get_libthai() -> _LibThaiWrapper | None:
    """Lazily initialize and return the singleton `_LibThaiWrapper`, or `None`."""
    global _libthai_initialized, _libthai_instance
    if _libthai_initialized:
        return _libthai_instance

    with _libthai_lock:
        if _libthai_initialized:
            return _libthai_instance

        for path in _LIBTHAI_PATHS:
            try:
                lib = ctypes.CDLL(path)
                th_brk_new = lib.th_brk_new
                th_brk_new.argtypes = [ctypes.c_char_p]
                th_brk_new.restype = ctypes.c_void_p

                th_brk_delete = lib.th_brk_delete
                th_brk_delete.argtypes = [ctypes.c_void_p]
                th_brk_delete.restype = None

                th_brk_wc_find_breaks = lib.th_brk_wc_find_breaks
                th_brk_wc_find_breaks.argtypes = [
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_uint32),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.c_size_t,
                ]
                th_brk_wc_find_breaks.restype = ctypes.c_int

                brk = th_brk_new(None)
                if not brk:
                    continue

                _libthai_instance = _LibThaiWrapper(lib, int(brk))
                break
            except (OSError, AttributeError):
                continue

        _libthai_initialized = True
        return _libthai_instance


def find_thai_cluster_end(line: str, start: int) -> int:
    """
    Codepoint-indexed port of `szn/src/thai.zig:285-326` (`findThaiClusterEnd`).
    Each cell is `[base_cp + combining*]` advanced via `next_cell_offset(line, pos, 1)`:
      `[leading_vowel] + base (+ optional Ro Han รร) + [following_vowel*] + [right_attaching*]`
    """
    n = len(line)
    if start >= n:
        return start
    cp = ord(line[start])
    if not is_thai_or_lao(cp):
        return next_cell_offset(line, start, 1)

    first_cell_end = next_cell_offset(line, start, 1)
    pos = start

    if is_thai_leading_vowel(cp):
        pos = first_cell_end
        if pos >= n:
            return first_cell_end

    base_cp = ord(line[pos])
    if not is_thai_base(base_cp):
        return first_cell_end

    # Check for Thai Ro Han (รร, U+0E23 + U+0E23) following the base consonant.
    after_base = next_cell_offset(line, pos, 1)
    if after_base < n and ord(line[after_base]) == 0x0E23:
        r1_end = next_cell_offset(line, after_base, 1)
        # Ro Han requires the FIRST ร to be unmarked; a marked ร starts its
        # own cluster and must not swallow the next syllable (docs/bugs/226.md).
        if r1_end == after_base + 1 and r1_end < n and ord(line[r1_end]) == 0x0E23:
            pos = next_cell_offset(line, r1_end, 1)
        else:
            pos = after_base
    else:
        pos = after_base

    while pos < n and is_thai_following_vowel(ord(line[pos])):
        pos = next_cell_offset(line, pos, 1)

    while pos < n and is_thai_right_attaching(ord(line[pos])):
        pos = next_cell_offset(line, pos, 1)

    return pos


def _cluster_breaks_for_span(text: str, start: int, end: int) -> list[int]:
    """Step through `text[start:end]` using Tier 2 `find_thai_cluster_end`."""
    breaks: list[int] = []
    pos = start
    while pos < end:
        next_pos = find_thai_cluster_end(text, pos)
        if next_pos <= pos or next_pos > end:
            next_pos = min(end, next_cell_offset(text, pos, 1))
        pos = next_pos
        breaks.append(pos)
    return breaks


_NON_THAI_RE = re.compile(r"[^\u0e00-\u0e7f]")
_THAI_BASE_RE = re.compile(
    "[" + "".join(chr(cp) for cp in sorted(_THAI_BASE_CPS) if 0x0E00 <= cp <= 0x0E7F) + "]"
)


def find_thai_word_breaks(text: str, use_libthai: bool = True) -> list[int]:
    """
    Return the sorted boundary offsets `[0, ..., len(text)]` segmenting `text`
    into Thai dictionary words (Tier 1: `libthai`) or orthographic syllable
    clusters (Tier 2 fallback: `find_thai_cluster_end`).
    """
    n = len(text)
    if n == 0:
        return [0]

    libthai = _get_libthai() if use_libthai else None
    if (
        libthai is not None
        and _NON_THAI_RE.search(text) is None
        and _THAI_BASE_RE.search(text) is not None
    ):
        internal = libthai.find_breaks(text)
        return [0, *internal, n]

    return [0, *_cluster_breaks_for_span(text, 0, n)]


_WORD_CHUNK_RE = re.compile(r"([\u0e00-\u0eff]+|[a-zA-Z0-9_]+|[^a-zA-Z0-9_\s\u0e00-\u0eff]+)")
_BIG_WORD_CHUNK_RE = re.compile(r"([\u0e00-\u0eff]+|[^\s\u0e00-\u0eff]+)")


def _word_spans_for_line_uncached(line: str, WORD: bool = False) -> tuple[tuple[int, int], ...]:
    """
    Partition a single line into ``(start, end)`` word spans, splitting Thai
    and Lao runs via `find_thai_word_breaks` (cluster-aligned by
    `_cluster_aligned_spans`, docs/bugs/086.md).
    """
    regex = _BIG_WORD_CHUNK_RE if WORD else _WORD_CHUNK_RE
    spans: list[tuple[int, int]] = []
    for match in regex.finditer(line):
        m_start = match.start(0)
        m_end = match.end(0)
        chunk = match.group(0)
        if chunk and is_thai_or_lao(ord(chunk[0])):
            breaks = find_thai_word_breaks(chunk)
            for start_offset, end_offset in pairwise(breaks):
                if start_offset < end_offset:
                    spans.append((m_start + start_offset, m_start + end_offset))
        else:
            spans.append((m_start, m_end))
    spans = _cluster_aligned_spans(line, spans)
    return tuple(spans)


def _cluster_aligned_spans(line: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """
    Snap a raw span list onto cell-cluster boundaries (docs/bugs/086.md).

    The per-codepoint chunk regexes classify Latin vs Thai runs separately,
    so a mixed-script cluster (`Latin base + Thai/Lao combining mark`, or a
    generic `Mn` accent: ``'ab̶c'``) is emitted as two adjacent spans with the
    mark orphaned in the second one, violating the module contract that edits
    never slice a cluster in half. Re-anchor every span start/end on a
    cell-cluster boundary and merge spans that thereby touch.
    """
    n = len(line)
    if n == 0 or not spans or line.isascii():
        return spans
    adjusted: list[tuple[int, int]] = []
    for start, end in spans:
        if 0 < start < n and is_combining_char(line[start]):
            start = snap_to_cell_start(line, start)
        while end < n and is_combining_char(line[end]):
            end += 1
        if start >= end:
            continue
        if adjusted and adjusted[-1][1] > start:
            # Strict overlap only (a mark extension made the spans overlap):
            # spans that merely *touch* are Vi word boundaries and must stay
            # separate (docs/bugs/086.md).
            previous_start, previous_end = adjusted[-1]
            adjusted[-1] = (previous_start, max(previous_end, end))
        else:
            adjusted.append((start, end))
    return adjusted


# The span cache itself: word motions are pure functions of the (unchanged)
# line, so an LRU cache gives O(1) re-scans for repeat presses on the same
# text while using only line-sized keys. Megabyte single-line documents are
# bypassed: one cached entry for a 200k-codepoint line holds ~4.9 MB of
# spans (and re-scan cost O(line)), so an lru-full of those would pin
# gigabytes (docs/bugs/090.md).
_WORD_SPAN_CACHE_MAX_LINE = 65536


@lru_cache(maxsize=2048)
def _word_spans_for_line_cache(line: str, WORD: bool = False) -> tuple[tuple[int, int], ...]:
    return _word_spans_for_line_uncached(line, WORD)


def _word_spans_for_line(line: str, WORD: bool = False) -> tuple[tuple[int, int], ...]:
    # `@lru_cache` cannot wrap `_word_spans_for_line` directly because lines
    # exceeding `_WORD_SPAN_CACHE_MAX_LINE` must bypass cache storage before
    # `functools.lru_cache` inserts the key.
    if len(line) > _WORD_SPAN_CACHE_MAX_LINE:
        return _word_spans_for_line_uncached(line, WORD)
    return _word_spans_for_line_cache(line, WORD)


_word_spans_for_line.cache_clear = _word_spans_for_line_cache.cache_clear  # type: ignore[attr-defined]
_word_spans_for_line.cache_info = _word_spans_for_line_cache.cache_info  # type: ignore[attr-defined]


def _iter_word_spans(text: str, WORD: bool = False) -> list[tuple[int, int]]:
    """
    Full-document word spans as absolute ``(start, end)`` offsets.

    Composed from the cached per-line spans and kept as the reference
    implementation (used by the test suite to pin equivalence of the
    line-local motion walkers against the whole-text scan).
    """
    spans: list[tuple[int, int]] = []
    offset = 0
    for line in text.split("\n"):
        for start, end in _word_spans_for_line(line, WORD):
            spans.append((offset + start, offset + end))
        offset += len(line) + 1
    return spans


def _nth_forward_span(
    doc: Document,
    WORD: bool,
    line_start: int,
    spans: tuple[tuple[int, int], ...],
    start_idx: int,
    count: int,
) -> tuple[int, tuple[int, int]] | None:
    """
    Select the `count`-th span starting at `spans[start_idx]` on the cursor line
    in O(1), only materializing `doc.lines` / subsequent rows if `count` crosses
    onto later lines (docs/bugs/165.md).
    """
    if count <= 0:
        return None
    avail = len(spans) - start_idx
    if count <= avail:
        return line_start, spans[start_idx + count - 1]
    remaining = count - avail
    row = doc.cursor_position_row
    lines = doc.lines
    for r in range(row + 1, len(lines)):
        r_spans = _word_spans_for_line(lines[r], WORD)
        n_r = len(r_spans)
        if remaining <= n_r:
            return doc.translate_row_col_to_index(r, 0), r_spans[remaining - 1]
        remaining -= n_r
    return None


def _nth_backward_span(
    doc: Document,
    WORD: bool,
    line_start: int,
    spans: tuple[tuple[int, int], ...],
    end_count: int,
    count: int,
) -> tuple[int, tuple[int, int]] | None:
    """
    Select the `count`-th span walking backward from `spans[:end_count]` on the
    cursor line in O(1), only materializing `doc.lines` / earlier rows if
    `count` crosses onto earlier lines (docs/bugs/165.md).
    """
    if count <= 0:
        return None
    if count <= end_count:
        return line_start, spans[end_count - count]
    remaining = count - end_count
    row = doc.cursor_position_row
    lines = doc.lines
    for r in range(row - 1, -1, -1):
        r_spans = _word_spans_for_line(lines[r], WORD)
        n_r = len(r_spans)
        if remaining <= n_r:
            return doc.translate_row_col_to_index(r, 0), r_spans[n_r - remaining]
        remaining -= n_r
    return None


def find_next_word_beginning(doc: Document, count: int = 1, WORD: bool = False) -> int | None:
    """
    Thai/Lao-aware replacement for `Document.find_next_word_beginning`.
    Returns an offset relative to `doc.cursor_position`, or `None`.
    """
    if count < 0:
        return find_previous_word_beginning(doc, count=-count, WORD=WORD)
    if doc.text.isascii():
        orig = _ORIGINAL_DOCUMENT_METHODS.get("find_next_word_beginning")
        if orig is not None:
            return orig(doc, count=count, WORD=WORD)

    pos = doc.cursor_position
    line, col = current_line_and_col(doc)
    line_start = pos - col
    spans = _word_spans_for_line(line, WORD)
    # First span on the cursor line with `start > col` via O(log W) bisect.
    start_idx = bisect_left(spans, (col + 1, 0))
    found = _nth_forward_span(doc, WORD, line_start, spans, start_idx, count)
    if found is None:
        return None
    target_line_start, (span_start, _span_end) = found
    return target_line_start + span_start - pos


def find_next_word_ending(
    doc: Document,
    include_current_position: bool = False,
    count: int = 1,
    WORD: bool = False,
) -> int | None:
    """
    Thai/Lao-aware replacement for `Document.find_next_word_ending`.
    Returns an exclusive end offset relative to `doc.cursor_position`, or `None`.
    """
    if count < 0:
        return find_previous_word_ending(doc, count=-count, WORD=WORD)
    if doc.text.isascii():
        orig = _ORIGINAL_DOCUMENT_METHODS.get("find_next_word_ending")
        if orig is not None:
            return orig(
                doc,
                include_current_position=include_current_position,
                count=count,
                WORD=WORD,
            )

    pos = doc.cursor_position
    line, col = current_line_and_col(doc)
    line_start = pos - col
    spans = _word_spans_for_line(line, WORD)
    # First span starting strictly after `col`; only the immediately preceding
    # span (`idx - 1`, if any) can overlap or end after `col`.
    idx = bisect_right(spans, (col, len(line) + 1))
    start_idx = idx
    if idx > 0:
        prev_end = spans[idx - 1][1]
        if include_current_position:
            if prev_end > col:
                start_idx = idx - 1
        elif prev_cell_offset(line, prev_end, 1) > col:
            start_idx = idx - 1
    found = _nth_forward_span(doc, WORD, line_start, spans, start_idx, count)
    if found is None:
        return None
    target_line_start, (_span_start, span_end) = found
    return target_line_start + span_end - pos


def find_previous_word_beginning(doc: Document, count: int = 1, WORD: bool = False) -> int | None:
    """
    Thai/Lao-aware replacement for `Document.find_previous_word_beginning`.
    Returns an offset relative to `doc.cursor_position`, or `None`.
    """
    if count < 0:
        return find_next_word_beginning(doc, count=-count, WORD=WORD)
    if doc.text.isascii():
        orig = _ORIGINAL_DOCUMENT_METHODS.get("find_previous_word_beginning")
        if orig is not None:
            return orig(doc, count=count, WORD=WORD)

    pos = doc.cursor_position
    line, col = current_line_and_col(doc)
    line_start = pos - col
    spans = _word_spans_for_line(line, WORD)
    # Number of spans on the cursor line with `start < col` via O(log W) bisect.
    end_count = bisect_left(spans, (col, 0))
    found = _nth_backward_span(doc, WORD, line_start, spans, end_count, count)
    if found is None:
        return None
    target_line_start, (span_start, _span_end) = found
    return target_line_start + span_start - pos


def find_start_of_previous_word(
    doc: Document,
    count: int = 1,
    WORD: bool = False,
    pattern: Pattern[str] | None = None,
) -> int | None:
    """
    Thai/Lao-aware replacement for `Document.find_start_of_previous_word`
    (used by Vi `b`/`B` and `get_word_before_cursor`).
    """
    if pattern is not None or doc.text.isascii():
        orig = _ORIGINAL_DOCUMENT_METHODS.get("find_start_of_previous_word")
        if orig is not None:
            return orig(doc, count=count, WORD=WORD, pattern=pattern)
    return find_previous_word_beginning(doc, count=count, WORD=WORD)


def find_previous_word_ending(doc: Document, count: int = 1, WORD: bool = False) -> int | None:
    """
    Thai/Lao-aware replacement for `Document.find_previous_word_ending`
    (used by Vi `ge`/`gE`).
    """
    if count < 0:
        # Delegate symmetrically like upstream prompt_toolkit
        # (document.py:637-638) for full Document API parity (docs/bugs/071.md,
        # docs/bugs/112.md).
        return find_next_word_ending(doc, count=-count, WORD=WORD)
    if doc.text.isascii():
        orig = _ORIGINAL_DOCUMENT_METHODS.get("find_previous_word_ending")
        if orig is not None:
            return orig(doc, count=count, WORD=WORD)

    pos = doc.cursor_position
    line, col = current_line_and_col(doc)
    line_start = pos - col
    spans = _word_spans_for_line(line, WORD)
    # Spans with `start >= col` always have `end > col`; among those with
    # `start < col`, all before `idx - 1` have `end < col`.
    idx = bisect_left(spans, (col, 0))
    end_count = idx if (idx > 0 and spans[idx - 1][1] <= col) else max(0, idx - 1)
    found = _nth_backward_span(doc, WORD, line_start, spans, end_count, count)
    if found is None:
        return None
    target_line_start, (_span_start, span_end) = found
    return target_line_start + span_end - pos


def find_boundaries_of_current_word(
    doc: Document,
    WORD: bool = False,
    include_leading_whitespace: bool = False,
    include_trailing_whitespace: bool = False,
) -> tuple[int, int]:
    """
    Thai/Lao-aware replacement for `Document.find_boundaries_of_current_word`
    (used by `iw`, `aw`, `iW`, `aW`, `*`, `#`).
    """
    line, col = current_line_and_col(doc)
    if line.isascii():
        orig = _ORIGINAL_DOCUMENT_METHODS.get("find_boundaries_of_current_word")
        if orig is not None:
            return orig(
                doc,
                WORD=WORD,
                include_leading_whitespace=include_leading_whitespace,
                include_trailing_whitespace=include_trailing_whitespace,
            )

    n = len(line)
    if col >= n or line[col].isspace():
        if not include_leading_whitespace and not include_trailing_whitespace:
            return (0, 0)
        w_start = col
        w_end = col
        if include_leading_whitespace:
            while w_start > 0 and line[w_start - 1].isspace():
                w_start -= 1
        if include_trailing_whitespace:
            while w_end < n and line[w_end].isspace():
                w_end += 1
        return (w_start - col, w_end - col)

    spans = _word_spans_for_line(line, WORD)
    idx = bisect_right(spans, (col, n + 1)) - 1
    if idx >= 0:
        w_start, w_end = spans[idx]
        if w_start <= col < w_end:
            if include_leading_whitespace:
                while w_start > 0 and line[w_start - 1].isspace():
                    w_start -= 1
            if include_trailing_whitespace:
                while w_end < n and line[w_end].isspace():
                    w_end += 1
            return (w_start - col, w_end - col)
    return (0, 0)
