"""
Thai/Lao + English word-boundary line wrapping for both editor soft-wraps
(`:set wrap` + `:set linebreak`, including `:vsp`/`:sp` and `:render` source
panes) and Rich `:render` preview panes (`Markdown`, `RST`, `CSV`/`TSV`
tables, `JSON`, `Syntax`).

Reuses the two-tier Thai/Lao word breaker (`find_thai_word_breaks` in
`vith/thai/words.py`: Tier 1 `libthai` dictionary segmentation, Tier 2
`find_thai_cluster_end` orthographic syllable fallback) so visual wrapping
matches Vi `w`/`b`/`e` word boundaries.
"""

from __future__ import annotations

import logging
import re
import threading
from bisect import bisect_right
from functools import lru_cache
from itertools import pairwise
from typing import Any, Callable, Iterable

from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import AnyFormattedText, StyleAndTextTuples, to_formatted_text
from prompt_toolkit.formatted_text.utils import fragment_list_to_text
from prompt_toolkit.layout.screen import Char, Screen, WritePosition
from prompt_toolkit.utils import get_cwidth

try:
    from prompt_toolkit.layout.containers import _CHAR_CACHE as _PtkCharCache
except ImportError:  # pragma: no cover - private cache may be renamed upstream
    _PtkCharCache = None  # type: ignore[assignment,misc]

try:
    from prompt_toolkit.token import ZeroWidthEscape as _PtkZeroWidthEscape
except ImportError:  # pragma: no cover - token may be renamed upstream
    _PtkZeroWidthEscape = "[ZeroWidthEscape]"  # type: ignore[assignment,misc]

from .classify import is_combining_char
from .clusters import _VS16_NARROW_BASES, _vsaw_enabled, snap_to_cell_start
from .patches import _verify_signature, note_document_text
from .words import find_thai_word_breaks

__all__ = (
    "compute_soft_wrap_breaks",
    "copy_body_word_wrap",
    "get_word_wrap_line_height",
    "install_rich_thai_wrap_patch",
    "segment_wrap_tokens",
)

logger = logging.getLogger(__name__)

_HAS_THAI_RE = re.compile(r"[\u0e00-\u0eff]")
_WS_OR_NONWS_RE = re.compile(r"(\s+|\S+)")
_WRAP_SUBRUN_RE = re.compile(r"([\u0e00-\u0e7f]+|[\u0e80-\u0eff]+|[^\u0e00-\u0eff]+)")
_RICH_WORD_RE = re.compile(r"\s*\S+\s*")

# Punctuation that should stay glued to the preceding word (never stranded at
# the beginning of a wrapped visual line).
_CLOSING_PUNCT = frozenset(".,!?;:)]}”’»›…ๆฯ๚๛")
# Punctuation that should stay glued to the following word (never stranded at
# the end of a wrapped visual line).
_OPENING_PUNCT = frozenset("([{“‘«‹")
# Symmetric delimiter characters (quotes, Markdown emphasis/code markers) that
# attach inward at the outer edges of a non-whitespace chunk.
_EDGE_DELIM_PUNCT = frozenset("\"'`*~_")
_OPENING_OR_EDGE_PUNCT = _OPENING_PUNCT | _EDGE_DELIM_PUNCT
_CLOSING_OR_EDGE_PUNCT = _CLOSING_PUNCT | _EDGE_DELIM_PUNCT

# Thai PAIYANNOI (ฯ, U+0E2F) / Lao ELLIPSIS (ຯ, U+0EAF) attaches backward
# after a word (e.g. "มากฯ"), or forward when starting an abbreviation ("ฯลฯ").
_THAI_ELLIPSIS_CHARS = frozenset("\u0e2f\u0eaf")

_CHAR_DISPLAY_MAPPINGS: dict[str, str] = Char.display_mappings
_WRAP_CACHE_MAX_LINE = 65536


def _char_display_width(ch: str) -> int:
    """Display width of a single codepoint matching `prompt_toolkit.layout.screen.Char`."""
    if " " <= ch <= "~":
        return 1
    mapped = _CHAR_DISPLAY_MAPPINGS.get(ch)
    if mapped is not None:
        return get_cwidth(mapped)
    return get_cwidth(ch)


def _next_display_cluster(text: str, pos: int, limit: int, vsaw: bool) -> tuple[int, int]:
    """
    Return `(end_pos, cell_width)` for one visual display cluster starting at
    `pos` within `text[:limit]`, matching `Window._copy_body` + VS16 rules.
    """
    ch = text[pos]
    idx = pos + 1
    w = _char_display_width(ch)
    has_vs16 = False
    while idx < limit and _char_display_width(text[idx]) == 0:
        if text[idx] == "\ufe0f":
            has_vs16 = True
        idx += 1
    if vsaw and has_vs16 and ord(ch) in _VS16_NARROW_BASES and w < 2:
        w += 1
    return idx, w


def _span_display_width(text: str, start: int, end: int, vsaw: bool) -> int:
    """Total terminal cell width of `text[start:end]` matching `Char` + VS16 rules."""
    if start >= end:
        return 0
    sub = text[start:end]
    if sub.isascii():
        if sub.isprintable():
            return end - start
        return sum(_char_display_width(ch) for ch in sub)
    total = 0
    i = start
    while i < end:
        i, cw = _next_display_cluster(text, i, end, vsaw)
        total += cw
    return total


def _fragments_display_width(fragments: StyleAndTextTuples, vsaw: bool) -> int:
    """Display width of `prompt_toolkit` formatted text fragments (ignoring ZeroWidthEscape)."""
    plain = fragment_list_to_text(fragments)
    if not plain:
        return 0
    return _span_display_width(plain, 0, len(plain), vsaw)


def _align_spans_to_clusters(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Snap span boundaries so combining marks never split from their base cell."""
    n = len(text)
    if n == 0 or not spans or text.isascii():
        return spans
    aligned: list[tuple[int, int]] = []
    for start, end in spans:
        if 0 < start < n and is_combining_char(text[start]):
            start = snap_to_cell_start(text, start)
        while end < n and is_combining_char(text[end]):
            end += 1
        if start >= end:
            continue
        if aligned and aligned[-1][1] > start:
            prev_s, prev_e = aligned[-1]
            aligned[-1] = (prev_s, max(prev_e, end))
        else:
            aligned.append((start, end))
    return aligned


def _attach_punctuation_spans(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """
    Glue punctuation tokens inside a single non-whitespace chunk onto their
    neighboring word so opening/closing marks and Thai `ๆ`/`ฯ` never strand
    awkwardly across wrapped lines.
    """
    if len(spans) <= 1:
        return spans

    # Pass 1: attach opening punctuation (and leading edge delimiters / leading
    # Thai ellipsis `ฯ` in `ฯลฯ`) forward onto the following word.
    forward_merged: list[tuple[int, int]] = []
    i = 0
    count = len(spans)
    while i < count:
        s, e = spans[i]
        tok = text[s:e]
        attach_fwd = False
        if i + 1 < count:
            if all(ch in _OPENING_PUNCT for ch in tok):
                attach_fwd = True
            elif i == 0 and (
                all(ch in _OPENING_OR_EDGE_PUNCT for ch in tok)
                or all(ch in _THAI_ELLIPSIS_CHARS for ch in tok)
            ):
                attach_fwd = True
        if attach_fwd:
            # Chain any consecutive opening tokens onto the next word token.
            j = i + 1
            while j + 1 < count:
                ns, ne = spans[j]
                ntok = text[ns:ne]
                if all(ch in _OPENING_PUNCT for ch in ntok):
                    j += 1
                else:
                    break
            forward_merged.append((s, spans[j][1]))
            i = j + 1
        else:
            forward_merged.append((s, e))
            i += 1

    if len(forward_merged) <= 1:
        return forward_merged

    # Pass 2: attach closing punctuation (and trailing edge delimiters at chunk
    # end) backward onto the preceding word.
    result: list[tuple[int, int]] = [forward_merged[0]]
    last_idx = len(forward_merged) - 1
    for idx in range(1, len(forward_merged)):
        s, e = forward_merged[idx]
        tok = text[s:e]
        if all(ch in _CLOSING_PUNCT for ch in tok) or (
            idx == last_idx and all(ch in _CLOSING_OR_EDGE_PUNCT for ch in tok)
        ):
            prev_s, _prev_e = result[-1]
            result[-1] = (prev_s, e)
        else:
            result.append((s, e))

    return result


def _segment_non_ws_chunk(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """
    Partition a single non-whitespace chunk `text[start:end]` into wrappable
    word spans, splitting Thai/Lao runs via `find_thai_word_breaks` while
    preserving non-Thai words intact and gluing punctuation cleanly.
    """
    chunk = text[start:end]
    if chunk.isascii() or _HAS_THAI_RE.search(chunk) is None:
        return [(start, end)]

    raw_spans: list[tuple[int, int]] = []
    for sub_match in _WRAP_SUBRUN_RE.finditer(chunk):
        sub_s = start + sub_match.start(0)
        sub_e = start + sub_match.end(0)
        sub = sub_match.group(0)
        cp = ord(sub[0])
        if 0x0E00 <= cp <= 0x0EFF:
            breaks = find_thai_word_breaks(sub)
            for a, b in pairwise(breaks):
                if a < b:
                    raw_spans.append((sub_s + a, sub_s + b))
        else:
            raw_spans.append((sub_s, sub_e))

    aligned = _align_spans_to_clusters(text, raw_spans)
    return _attach_punctuation_spans(text, aligned)


def segment_wrap_tokens(text: str) -> list[tuple[int, int, bool]]:
    """
    Partition `text` into `(start, end, is_space)` tokens for word-boundary
    wrapping across Thai, Lao, English, and mixed text.
    """
    tokens: list[tuple[int, int, bool]] = []
    has_thai = not text.isascii() and _HAS_THAI_RE.search(text) is not None
    for match in _WS_OR_NONWS_RE.finditer(text):
        m_start = match.start(0)
        m_end = match.end(0)
        if text[m_start].isspace():
            tokens.append((m_start, m_end, True))
        elif has_thai:
            for s, e in _segment_non_ws_chunk(text, m_start, m_end):
                tokens.append((s, e, False))
        else:
            tokens.append((m_start, m_end, False))
    return tokens


# ---------------------------------------------------------------------------
# 1. Editor Soft-Wrap Break Calculation (prompt_toolkit Window + UIContent)
# ---------------------------------------------------------------------------


def _compute_soft_wrap_breaks_uncached(
    text: str,
    width: int,
    prefix0_width: int,
    cont_prefix_width: int,
    vsaw: bool,
) -> tuple[int, ...] | None:
    """
    Compute sorted codepoint offsets where `text` should soft-wrap inside a
    window of `width` cells. Returns `None` if prefixes leave no room (`>= width`).
    """
    if width <= 0 or not text:
        return ()
    if prefix0_width >= width or cont_prefix_width >= width:
        return None

    # Fast path: single-row printable ASCII never needs tokenization.
    if text.isascii() and text.isprintable():
        if prefix0_width + len(text) <= width:
            return ()
    else:
        if prefix0_width + _span_display_width(text, 0, len(text), vsaw) <= width:
            return ()

    breaks: list[int] = []
    x = prefix0_width
    row_start_x = prefix0_width
    row_has_word = False

    def start_new_row(at_col: int) -> None:
        nonlocal x, row_start_x, row_has_word
        breaks.append(at_col)
        row_start_x = cont_prefix_width
        x = cont_prefix_width
        row_has_word = False

    for tok_start, tok_end, is_space in segment_wrap_tokens(text):
        if is_space:
            pos = tok_start
            while pos < tok_end:
                next_pos, cw = _next_display_cluster(text, pos, tok_end, vsaw)
                if x + cw > width and x > row_start_x:
                    start_new_row(pos)
                x += cw
                pos = next_pos
            continue

        tok_w = _span_display_width(text, tok_start, tok_end, vsaw)
        if x + tok_w <= width:
            x += tok_w
            row_has_word = True
            continue

        # Word doesn't fit in the remaining space on the current row. Move it
        # onto a new row whenever there is already a word on this row, OR when
        # the word fits cleanly on a fresh continuation row (avoiding blank
        # leading-indent rows before an overlong identifier/URL).
        if x > row_start_x and (row_has_word or cont_prefix_width + tok_w <= width):
            start_new_row(tok_start)
            if x + tok_w <= width:
                x += tok_w
                row_has_word = True
                continue

        # Single word exceeds available row capacity: fold by display clusters
        # so base characters and combining marks are never separated.
        pos = tok_start
        while pos < tok_end:
            next_pos, cw = _next_display_cluster(text, pos, tok_end, vsaw)
            if x + cw > width and x > row_start_x:
                start_new_row(pos)
            x += cw
            row_has_word = True
            pos = next_pos

    return tuple(breaks)


@lru_cache(maxsize=2048)
def _compute_soft_wrap_breaks_cached(
    text: str,
    width: int,
    prefix0_width: int,
    cont_prefix_width: int,
    vsaw: bool,
) -> tuple[int, ...] | None:
    return _compute_soft_wrap_breaks_uncached(text, width, prefix0_width, cont_prefix_width, vsaw)


def compute_soft_wrap_breaks(
    text: str,
    width: int,
    prefix0_width: int = 0,
    cont_prefix_width: int = 0,
    *,
    vsaw: bool | None = None,
) -> tuple[int, ...] | None:
    """
    Cached word-boundary soft-wrap break offsets for `text` at pane `width`.

    Lines exceeding `_WRAP_CACHE_MAX_LINE` bypass the LRU cache so megabyte
    single-line documents cannot pin memory.
    """
    if width <= 0 or not text:
        return ()
    if vsaw is None:
        vsaw = _vsaw_enabled()
    if prefix0_width < width and text.isascii() and text.isprintable():
        if prefix0_width + len(text) <= width:
            return ()
    if len(text) > _WRAP_CACHE_MAX_LINE:
        return _compute_soft_wrap_breaks_uncached(
            text, width, prefix0_width, cont_prefix_width, vsaw
        )
    return _compute_soft_wrap_breaks_cached(text, width, prefix0_width, cont_prefix_width, vsaw)


compute_soft_wrap_breaks.cache_clear = _compute_soft_wrap_breaks_cached.cache_clear  # type: ignore[attr-defined]
compute_soft_wrap_breaks.cache_info = _compute_soft_wrap_breaks_cached.cache_info  # type: ignore[attr-defined]


def _resolve_prefix_widths(
    lineno: int,
    plain: str,
    width: int,
    get_line_prefix: Callable[[int, int], AnyFormattedText] | None,
    vsaw: bool,
) -> tuple[int, int]:
    """Return `(prefix0_width, cont_prefix_width)` without evaluating wrap prefix if line fits."""
    if get_line_prefix is None:
        return 0, 0
    prefix0_frags = to_formatted_text(get_line_prefix(lineno, 0))
    p0_w = _fragments_display_width(prefix0_frags, vsaw) if prefix0_frags else 0
    # Avoid invoking `get_line_prefix(lineno, 1)` on lines that already fit.
    if p0_w < width:
        if plain.isascii() and plain.isprintable():
            if p0_w + len(plain) <= width:
                return p0_w, 0
        elif p0_w + _span_display_width(plain, 0, len(plain), vsaw) <= width:
            return p0_w, 0
    cont_frags = to_formatted_text(get_line_prefix(lineno, 1))
    cont_w = _fragments_display_width(cont_frags, vsaw) if cont_frags else 0
    return p0_w, cont_w


def get_word_wrap_line_height(
    ui_content: Any,
    lineno: int,
    width: int,
    get_line_prefix: Callable[[int, int], AnyFormattedText] | None,
    slice_stop: int | None = None,
) -> int | None:
    """
    Compute the wrapped visual row count for `ui_content.get_line(lineno)`
    using the exact same word-boundary breaks as `copy_body_word_wrap`.

    When `slice_stop` is given (cursor-row calculation inside
    `Window._scroll_when_linewrapping`), breaks are computed on the **full**
    line first and `bisect_right(breaks, slice_stop) + 1` gives the exact
    1-based visual row containing column `slice_stop`.

    Returns `None` when prefixes leave no room (`>= width`), signalling the
    caller to fall back to `UIContent.get_height_for_line`.
    """
    if width <= 0:
        return None
    vsaw = _vsaw_enabled()
    plain = fragment_list_to_text(ui_content.get_line(lineno))
    p0_w, cont_w = _resolve_prefix_widths(lineno, plain, width, get_line_prefix, vsaw)
    breaks = compute_soft_wrap_breaks(plain, width, p0_w, cont_w, vsaw=vsaw)
    if breaks is None:
        return None
    if slice_stop is None:
        return len(breaks) + 1
    return bisect_right(breaks, max(0, slice_stop)) + 1


def _make_char(char_str: str, style: str) -> Char:
    if _PtkCharCache is not None:
        return _PtkCharCache[char_str, style]
    return Char(char_str, style)


def copy_body_word_wrap(
    window: Any,
    ui_content: Any,
    new_screen: Screen,
    write_position: WritePosition,
    move_x: int,
    width: int,
    vertical_scroll: int = 0,
    highlight_lines: bool = False,
    vertical_scroll_2: int = 0,
    always_hide_cursor: bool = False,
    has_focus: bool = False,
    get_line_prefix: Callable[[int, int], AnyFormattedText] | None = None,
) -> tuple[dict[int, tuple[int, int]], dict[tuple[int, int], tuple[int, int]]]:
    """
    Word-boundary-aware implementation of `Window._copy_body` for wrapped
    editor panes (`wrap_lines=True`, `linebreak=True`, `horizontal_scroll=0`).

    Preserves `prompt_toolkit`'s exact contracts for `visible_line_to_row_col`,
    `rowcol_to_yx`, mouse reverse lookup (`yx_to_rowcol`), `NumberedMargin`,
    `get_line_prefix` (`breakindent` + `...`), right-margin combining marks,
    VS16 emoji widening, `cursorline`/`cursorcolumn`/`colorcolumns`, and
    `menu_position`.
    """
    xpos = write_position.xpos + move_x
    ypos = write_position.ypos
    height = write_position.height
    line_count = ui_content.line_count
    new_buffer = new_screen.data_buffer
    empty_char = _make_char("", "")
    vsaw = _vsaw_enabled()

    visible_line_to_row_col: dict[int, tuple[int, int]] = {}
    rowcol_to_yx: dict[tuple[int, int], tuple[int, int]] = {}

    def copy_prefix(prompt: StyleAndTextTuples, x: int, y: int) -> tuple[int, int]:
        """Paint a non-input line prefix (`...` / `breakindent`) onto row `y`."""
        new_buffer_row = new_buffer[y + ypos] if 0 <= y < height else None
        for style, text, *_ in prompt:
            if _PtkZeroWidthEscape in style:
                if 0 <= y < height and 0 <= x < width:
                    new_screen.zero_width_escapes[y + ypos][x + xpos] += text
                continue
            for c in text:
                char = _make_char(c, style)
                char_width = char.width
                if x + char_width > width and x > 0:
                    y += 1
                    x = 0
                    new_buffer_row = new_buffer[y + ypos] if 0 <= y < height else None
                    if y >= height:
                        return x, y
                if new_buffer_row is not None:
                    if char_width == 0:
                        for pw in (2, 1):
                            if 0 <= x - pw < width and new_buffer_row[x + xpos - pw].width == pw:
                                prev_char = new_buffer_row[x + xpos - pw]
                                char2 = _make_char(prev_char.char + c, prev_char.style)
                                new_buffer_row[x + xpos - pw] = char2
                                delta_w = char2.width - pw
                                if delta_w > 0:
                                    for i in range(pw, char2.width):
                                        if x - pw + i < width:
                                            new_buffer_row[x + xpos - pw + i] = empty_char
                                    x += delta_w
                                break
                    elif 0 <= x < width:
                        new_buffer_row[x + xpos] = char
                        if char_width > 1:
                            for i in range(1, char_width):
                                if x + i < width:
                                    new_buffer_row[x + xpos + i] = empty_char
                x += char_width
        return x, y

    def copy_line(line: StyleAndTextTuples, lineno: int, y: int) -> tuple[int, int]:
        x = 0
        wrap_count = 0
        if 0 <= y < height:
            visible_line_to_row_col[y] = (lineno, 0)

        if get_line_prefix:
            prompt0 = to_formatted_text(get_line_prefix(lineno, 0))
            if prompt0:
                x, y = copy_prefix(prompt0, x, y)
                if y >= height:
                    return x, y

        plain = fragment_list_to_text(line)
        p0_w = x
        row_start_x = x
        cont_w = 0
        if get_line_prefix is not None:
            if not (
                p0_w < width
                and (
                    (plain.isascii() and plain.isprintable() and p0_w + len(plain) <= width)
                    or (p0_w + _span_display_width(plain, 0, len(plain), vsaw) <= width)
                )
            ):
                cont_frags = to_formatted_text(get_line_prefix(lineno, 1))
                cont_w = _fragments_display_width(cont_frags, vsaw) if cont_frags else 0

        breaks = compute_soft_wrap_breaks(plain, width, p0_w, cont_w, vsaw=vsaw)
        use_breaks = breaks is not None
        break_idx = 0
        num_breaks = len(breaks) if breaks is not None else 0
        next_break = breaks[0] if (breaks is not None and num_breaks > 0) else -1

        col = 0
        last_base_col = -1
        last_base_yx: tuple[int, int] | None = None
        new_buffer_row = new_buffer[y + ypos] if 0 <= y < height else None

        def advance_row(at_col: int) -> bool:
            nonlocal x, y, row_start_x, wrap_count, new_buffer_row, last_base_col, last_base_yx
            y += 1
            wrap_count += 1
            x = 0
            row_start_x = 0
            last_base_col = -1
            last_base_yx = None
            if y >= height:
                new_buffer_row = None
                return False
            if y >= 0:
                visible_line_to_row_col[y] = (lineno, at_col)
            if get_line_prefix:
                prompt = to_formatted_text(get_line_prefix(lineno, wrap_count))
                if prompt:
                    x, y = copy_prefix(prompt, x, y)
                    row_start_x = x
                    if y >= height:
                        new_buffer_row = None
                        return False
            new_buffer_row = new_buffer[y + ypos] if y >= 0 else None
            return True

        for style, text, *_ in line:
            if _PtkZeroWidthEscape in style:
                if 0 <= y < height and 0 <= x < width:
                    new_screen.zero_width_escapes[y + ypos][x + xpos] += text
                continue

            for c in text:
                if use_breaks and col == next_break:
                    break_idx += 1
                    next_break = (
                        breaks[break_idx] if (breaks is not None and break_idx < num_breaks) else -1
                    )
                    if not advance_row(col):
                        return x, y

                char = _make_char(c, style)
                char_width = char.width

                # Fallback guard (when `breaks is None`, e.g. `cont_w >= width`,
                # or defensive overflow safety).
                if char_width > 0 and x + char_width > width and x > row_start_x:
                    if not advance_row(col):
                        return x, y

                if char_width == 0:
                    if new_buffer_row is not None:
                        merged = False
                        for pw in (2, 1):
                            if 0 <= x - pw < width and new_buffer_row[x + xpos - pw].width == pw:
                                prev_char = new_buffer_row[x + xpos - pw]
                                char2 = _make_char(prev_char.char + c, prev_char.style)
                                new_buffer_row[x + xpos - pw] = char2
                                if not c.isascii():
                                    note_document_text(c)
                                delta_w = char2.width - pw
                                if delta_w > 0:
                                    for i in range(pw, char2.width):
                                        if x - pw + i < width:
                                            new_buffer_row[x + xpos - pw + i] = empty_char
                                    x += delta_w
                                cell_yx = (y + ypos, x + xpos - char2.width)
                                rowcol_to_yx[lineno, col] = cell_yx
                                # Keep the base char last in insertion order so
                                # mouse reverse-lookup maps `(sy, sx)` to the
                                # base column rather than a combining mark.
                                if last_base_col >= 0 and last_base_yx == cell_yx:
                                    del rowcol_to_yx[lineno, last_base_col]
                                    rowcol_to_yx[lineno, last_base_col] = cell_yx
                                merged = True
                                break
                        if not merged and 0 <= x < width:
                            new_buffer_row[x + xpos] = char
                            rowcol_to_yx[lineno, col] = (y + ypos, x + xpos)
                else:
                    if new_buffer_row is not None and 0 <= x < width:
                        new_buffer_row[x + xpos] = char
                        if char_width > 1:
                            for i in range(1, char_width):
                                if x + i < width:
                                    new_buffer_row[x + xpos + i] = empty_char
                        cell_yx = (y + ypos, x + xpos)
                        rowcol_to_yx[lineno, col] = cell_yx
                        last_base_col = col
                        last_base_yx = cell_yx
                    x += char_width

                col += 1

        return x, y

    y = -vertical_scroll_2
    lineno = vertical_scroll
    while y < height and lineno < line_count:
        line = ui_content.get_line(lineno)
        _x, y = copy_line(line, lineno, y)
        lineno += 1
        y += 1

    def cursor_pos_to_screen_pos(row: int, col: int) -> Point:
        try:
            sy, sx = rowcol_to_yx[row, col]
        except KeyError:
            return Point(x=0, y=0)
        return Point(x=sx, y=sy)

    if ui_content.cursor_position:
        screen_cursor_position = cursor_pos_to_screen_pos(
            ui_content.cursor_position.y, ui_content.cursor_position.x
        )
        if has_focus:
            new_screen.set_cursor_position(window, screen_cursor_position)
            if always_hide_cursor:
                new_screen.show_cursor = False
            else:
                new_screen.show_cursor = ui_content.show_cursor
            window._highlight_digraph(new_screen)

        if highlight_lines:
            window._highlight_cursorlines(
                new_screen,
                screen_cursor_position,
                xpos,
                ypos,
                width,
                height,
            )

    if has_focus and ui_content.cursor_position:
        window._show_key_processor_key_buffer(new_screen)

    if ui_content.menu_position:
        new_screen.set_menu_position(
            window,
            cursor_pos_to_screen_pos(ui_content.menu_position.y, ui_content.menu_position.x),
        )

    new_screen.height = max(new_screen.height, ypos + height)
    return visible_line_to_row_col, rowcol_to_yx


# ---------------------------------------------------------------------------
# 2. Rich `:render` Thai/Lao Word-Boundary Wrap & Table Measurement Patch
# ---------------------------------------------------------------------------

_rich_patch_lock = threading.Lock()
_rich_patch_installed = False


def _rich_words_thai(text: str) -> Iterable[tuple[int, int, str]]:
    """
    Drop-in Thai/Lao-aware generator matching `rich._wrap.words(text)`:
    yields `(start, end, word)` tuples where Thai/Lao runs inside `\\S+` are
    sub-segmented at dictionary/syllable word boundaries and leading/trailing
    whitespace stays attached just like Rich's `re_word`.
    """
    for match in _RICH_WORD_RE.finditer(text):
        m_start, m_end = match.span()
        chunk = match.group(0)
        if chunk.isascii() or _HAS_THAI_RE.search(chunk) is None:
            yield m_start, m_end, chunk
            continue

        core_start = m_start
        while core_start < m_end and text[core_start].isspace():
            core_start += 1
        core_end = m_end
        while core_end > core_start and text[core_end - 1].isspace():
            core_end -= 1

        if core_start >= core_end:
            yield m_start, m_end, chunk
            continue

        spans = _segment_non_ws_chunk(text, core_start, core_end)
        if not spans:
            yield m_start, m_end, chunk
            continue

        last_idx = len(spans) - 1
        for idx, (s, e) in enumerate(spans):
            if idx == 0:
                s = m_start
            if idx == last_idx:
                e = m_end
            yield s, e, text[s:e]


def install_rich_thai_wrap_patch() -> bool:
    """
    Lazily install Thai/Lao word-boundary wrapping and table-column width
    measurement onto `rich._wrap.divide_line`, `rich.text.divide_line`, and
    `rich.text.Text.__rich_measure__`.

    Called on demand from `vith/render.py` so cold `Editor()` startup never
    imports `rich`. Thread-safe and idempotent.
    """
    global _rich_patch_installed
    if _rich_patch_installed:
        return True

    with _rich_patch_lock:
        if _rich_patch_installed:
            return True
        try:
            import rich._wrap as rich_wrap
            import rich.text as rich_text
            from rich._loop import loop_last
            from rich.cells import cell_len, chop_cells
            from rich.measure import Measurement
        except Exception as exc:  # pragma: no cover - optional dependency
            logger.warning("Cannot import rich for Thai wrap patch: %s", exc)
            return False

        orig_divide_line = getattr(rich_wrap, "divide_line", None)
        if orig_divide_line is None or getattr(orig_divide_line, "_vith_thai_patched", False):
            _rich_patch_installed = True
            return True

        if _verify_signature(orig_divide_line, ("text", "width", "fold")) is None:
            logger.warning("Unexpected rich._wrap.divide_line signature; skipping Thai wrap patch.")
            return False

        def _thai_divide_line(text: str, width: int, fold: bool = True) -> list[int]:
            if not text or width <= 0 or text.isascii() or _HAS_THAI_RE.search(text) is None:
                return orig_divide_line(text, width, fold=fold)

            break_positions: list[int] = []
            append = break_positions.append
            cell_offset = 0
            _cell_len = cell_len

            for start, _end, word in _rich_words_thai(text):
                word_length = _cell_len(word.rstrip())
                remaining_space = width - cell_offset
                if remaining_space >= word_length:
                    cell_offset += _cell_len(word)
                else:
                    if word_length > width:
                        if fold:
                            folded_word = chop_cells(word, width=width)
                            for last, folded_line in loop_last(folded_word):
                                if start:
                                    append(start)
                                if last:
                                    cell_offset = _cell_len(folded_line)
                                else:
                                    start += len(folded_line)
                        else:
                            if start:
                                append(start)
                            cell_offset = _cell_len(word)
                    elif cell_offset and start:
                        append(start)
                        cell_offset = _cell_len(word)

            return break_positions

        setattr(_thai_divide_line, "_vith_thai_patched", True)
        setattr(_thai_divide_line, "_vith_original", orig_divide_line)
        rich_wrap.divide_line = _thai_divide_line  # type: ignore[assignment]
        if getattr(rich_text, "divide_line", None) is orig_divide_line:
            rich_text.divide_line = _thai_divide_line  # type: ignore[assignment]

        # Also make `Text.__rich_measure__` Thai-word-aware so Markdown and
        # CSV/TSV tables size columns by Thai word width instead of whole
        # unspaced sentence length.
        orig_measure = getattr(rich_text.Text, "__rich_measure__", None)
        if (
            orig_measure is not None
            and not getattr(orig_measure, "_vith_thai_patched", False)
            and _verify_signature(orig_measure, ("self", "console", "options")) is not None
        ):

            def _thai_rich_measure(self: Any, console: Any, options: Any) -> Any:
                text = self.plain
                if not text or text.isascii() or _HAS_THAI_RE.search(text) is None:
                    return orig_measure(self, console, options)
                lines = text.splitlines()
                max_text_width = max(cell_len(line) for line in lines) if lines else 0
                min_text_width = 0
                for chunk in text.split():
                    if chunk.isascii() or _HAS_THAI_RE.search(chunk) is None:
                        w = cell_len(chunk)
                        if w > min_text_width:
                            min_text_width = w
                    else:
                        for s, e in _segment_non_ws_chunk(chunk, 0, len(chunk)):
                            w = cell_len(chunk[s:e])
                            if w > min_text_width:
                                min_text_width = w
                if min_text_width == 0:
                    min_text_width = max_text_width
                return Measurement(min_text_width, max_text_width)

            setattr(_thai_rich_measure, "_vith_thai_patched", True)
            setattr(_thai_rich_measure, "_vith_original", orig_measure)
            rich_text.Text.__rich_measure__ = _thai_rich_measure  # type: ignore[method-assign]

        _rich_patch_installed = True
        return True
