"""
Cold-text compression for vith's undo/redo history.

The active `prompt_toolkit` buffer stays an ordinary string. Only undo/redo
snapshots — text that is cold and not on the screen — are stored compressed
through `quez.CompressedDeque`.

This is intentionally the simple, single-level design: every snapshot is
compressed. If compression latency becomes a problem on large files, a future
version can keep a small hot window of recent snapshots uncompressed.

Default: Zstandard level 1. Configure in ``.vithrc``::

    editor.cold_text_compression = 'zstd'
    editor.cold_text_compression_level = 1

Supported algorithms: ``zstd``, ``zlib``, ``zlib-fast``, ``zlib-best``,
``lzo``, and ``none``.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from collections import deque
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document

from vith.thai.clusters import _cell_ordinal, _start_of_cell_ordinal

if TYPE_CHECKING:
    from quez.compressors import Compressor

__all__ = (
    'ColdTextBuffer',
    'ColdTextStack',
    'format_cold_text_stats',
    'make_cold_text_compressor',
)

logger = logging.getLogger(__name__)

DEFAULT_COLD_TEXT_COMPRESSION = 'zstd'
DEFAULT_COLD_TEXT_COMPRESSION_LEVEL = 1


def _module_available(name: str) -> bool:
    """Cheap availability probe that does not import the module."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _zstd_available() -> bool:
    # CPython 3.14+ ships `compression.zstd` backed by the `_zstd` C
    # extension (which may be absent in `--without-zstd` builds); older
    # versions use the `zstandard` dependency declared by pyproject.toml.
    return (sys.version_info >= (3, 14) and _module_available('_zstd')) or _module_available(
        'zstandard'
    )


class _LazyCompressor:
    """
    Compressor proxy that imports `quez` on first actual use.

    `quez` imports `importlib.metadata`, `pickle`, `compression.zstd`, ... at
    import time, which costs ~350 ms on riscv64. Building a compressor is the
    only startup use, so defer the whole import until an undo snapshot is
    actually compressed.
    """

    def __init__(self, name: str, level: int) -> None:
        self.name = name
        self.level = level
        self._compressor: Compressor | None = None

    def _get(self) -> Compressor:
        if self._compressor is None:
            self._compressor = _build_compressor(self.name, self.level)
        return self._compressor

    def compress(self, data: bytes) -> bytes:
        return self._get().compress(data)

    def decompress(self, data: bytes) -> bytes:
        return self._get().decompress(data)


def _build_compressor(name: str, level: int) -> Compressor:
    """Import and instantiate the quez compressor for a resolved name."""
    from quez.compressors import NullCompressor, ZlibCompressor

    match name:
        case 'zstd':
            try:
                from quez.compressors import ZstdCompressor
            except ImportError:
                logger.warning('zstd compression failed to load; falling back to zlib-fast')
                return ZlibCompressor(level=1)
            return ZstdCompressor(level=level)
        case 'zlib':
            return ZlibCompressor(level=level)
        case 'zlib-fast':
            return ZlibCompressor(level=1)
        case 'zlib-best':
            return ZlibCompressor(level=9)
        case 'lzo':
            try:
                from quez.compressors import LzoCompressor
            except ImportError:
                logger.warning('python-lzo failed to load; falling back to zlib-fast')
                return ZlibCompressor(level=1)
            return LzoCompressor(level=level)
        case _:
            return NullCompressor()


def make_cold_text_compressor(
    name: str | None,
    level: int | None = None,
) -> tuple[Compressor, str, int]:
    """
    Resolve a configured compression algorithm.

    Returns ``(compressor, resolved_name, resolved_level)``. Unknown or
    unavailable algorithms fall back to zstd, then zlib-fast, so a bad
    configuration can never prevent the editor from starting. The compressor
    itself is a lazy proxy; `quez` is imported on first use.
    """
    normalized = (name or DEFAULT_COLD_TEXT_COMPRESSION).strip().lower()
    requested_level = DEFAULT_COLD_TEXT_COMPRESSION_LEVEL if level is None else level

    match normalized:
        case 'zstd' | 'zstandard':
            if _zstd_available():
                zstd_level = max(1, min(22, requested_level))
                return _LazyCompressor('zstd', zstd_level), 'zstd', zstd_level
            logger.warning(
                'zstd compression is unavailable; falling back to zlib-fast '
                '(install zstandard on Python < 3.14)'
            )
            return _LazyCompressor('zlib-fast', 1), 'zlib-fast', 1

        case 'zlib':
            zlib_level = max(0, min(9, requested_level))
            return _LazyCompressor('zlib', zlib_level), 'zlib', zlib_level

        case 'zlib-fast' | 'zlib-1':
            return _LazyCompressor('zlib-fast', 1), 'zlib-fast', 1

        case 'zlib-best' | 'zlib-9':
            return _LazyCompressor('zlib-best', 9), 'zlib-best', 9

        case 'lzo':
            if _module_available('lzo'):
                lzo_level = max(1, min(9, requested_level))
                return _LazyCompressor('lzo', lzo_level), 'lzo', lzo_level
            logger.warning('python-lzo is unavailable; falling back to zlib-fast')
            return _LazyCompressor('zlib-fast', 1), 'zlib-fast', 1

        case 'none' | 'null' | 'off':
            return _LazyCompressor('none', 0), 'none', 0

        case _:
            logger.warning('Unknown cold-text compressor %r; using zstd', name)
            if _zstd_available():
                zstd_level = max(1, min(22, requested_level))
                return _LazyCompressor('zstd', zstd_level), 'zstd', zstd_level
            return _LazyCompressor('zlib-fast', 1), 'zlib-fast', 1


class ColdTextStack:
    """
    Compressed LIFO stack of ``(text, cursor_position, text_version)`` items.

    The compressed data lives in ``quez.CompressedDeque``. A tiny parallel
    deque keeps only the cursor/version metadata, so the common
    "cursor moved but text did not change" path needs no decompression.
    """

    def __init__(self, compressor: Compressor) -> None:
        self._compressor = compressor
        self._items: Any = None
        self._meta: deque[tuple[int, int]] = deque()

    def _ensure_items(self) -> Any:
        if self._items is None:
            from quez import CompressedDeque

            self._items = CompressedDeque(maxsize=None, compressor=self._compressor)
        return self._items

    def __len__(self) -> int:
        return len(self._meta)

    def __bool__(self) -> bool:
        return bool(self._meta)

    @property
    def top_version(self) -> int | None:
        """Text version of the top snapshot, or ``None`` when empty."""
        if not self._meta:
            return None
        return self._meta[-1][0]

    def push(self, text: str, cursor_position: int, text_version: int) -> None:
        """Compress and push a snapshot."""
        self._ensure_items().append((text, cursor_position, text_version))
        self._meta.append((text_version, cursor_position))

    def pop(self) -> tuple[str, int, int]:
        """Pop and decompress the newest snapshot.

        The cursor comes from the *metadata* side (which
        `update_top_cursor` keeps in sync for cursor-only saves), so a
        cursor-only undo restores the recorded cursor (docs/bugs/071.md).
        """
        if not self._meta or self._items is None:
            raise IndexError('pop from an empty ColdTextStack')
        item = cast(tuple[str, int, int], self._items.pop())
        _, cursor_position = self._meta.pop()
        return (item[0], cursor_position, item[2])

    def update_top_cursor(self, cursor_position: int) -> None:
        """Update the cursor of the top snapshot without recompressing it."""
        if not self._meta:
            return
        text_version, _old_cursor = self._meta[-1]
        self._meta[-1] = (text_version, cursor_position)

    def clear(self) -> None:
        """Drop all snapshots."""
        self._items = None
        self._meta.clear()

    @property
    def stats(self) -> dict[str, Any]:
        """Quez compression statistics for this stack."""
        if self._items is None:
            return {
                'count': 0,
                'raw_size_bytes': 0,
                'compressed_size_bytes': 0,
                'compression_ratio_pct': None,
            }
        return self._items.stats


class ColdTextBuffer(Buffer):
    """
    `prompt_toolkit` buffer whose undo/redo stacks store compressed snapshots.

    The buffer text itself remains an ordinary string. Only the cold
    undo/redo history is compressed (single-level design).
    """

    def __init__(
        self,
        *args: Any,
        cold_compressor: Compressor,
        cold_compression_name: str,
        cold_compression_level: int,
        **kwargs: Any,
    ) -> None:
        self._cold_compressor = cold_compressor
        self.cold_compression_name = cold_compression_name
        self.cold_compression_level = cold_compression_level
        self._text_version = 0
        self._non_cursor_version = 0
        self._single_line_edit_start: int | None = None
        self._vith_cell_column: tuple[int, int, int, int] | None = None
        self._suppress_undo_saves = 0
        self._track_edit_bounds = False
        self._edit_min_pos = 0
        self._edit_newline_delta: int | None = 0
        self._in_known_edit = False
        self._known_edit_mutations = 0
        super().__init__(*args, **kwargs)

    def _invalidate_edit_tracking(self) -> None:
        """Bump cache versions and clear edit bounds after a full text change."""
        self._non_cursor_version += 1
        self._single_line_edit_start = None
        if self._track_edit_bounds:
            self._edit_min_pos = 0
            self._edit_newline_delta = None

    @contextmanager
    def _known_edit_scope(self):
        """Temporarily mark nested Buffer mutations as one logical edit."""
        prev_known = self._in_known_edit
        prev_mutations = self._known_edit_mutations
        self._in_known_edit = True
        self._known_edit_mutations = 0
        try:
            yield
        finally:
            self._in_known_edit = prev_known
            self._known_edit_mutations = prev_mutations

    def _set_text(self, value: str) -> bool:
        changed = super()._set_text(value)
        if changed:
            if self._in_known_edit:
                self._known_edit_mutations += 1
                if self._known_edit_mutations > 1:
                    self._invalidate_edit_tracking()
            else:
                self._invalidate_edit_tracking()
        return changed

    def insert_text(
        self,
        data: str,
        overwrite: bool = False,
        move_cursor: bool = True,
        fire_event: bool = True,
    ) -> None:
        otext = self.text
        ocpos = self.cursor_position
        line_start = otext.rfind('\n', 0, ocpos) + 1 if data else -1
        with self._known_edit_scope():
            super().insert_text(
                data,
                overwrite=overwrite,
                move_cursor=move_cursor,
                fire_event=fire_event,
            )
        if data:
            has_nl = '\n' in data
            if has_nl or line_start != self._single_line_edit_start:
                self._non_cursor_version += 1
                self._single_line_edit_start = None if has_nl else line_start
            if self._track_edit_bounds:
                if ocpos < self._edit_min_pos:
                    self._edit_min_pos = ocpos
                if self._edit_newline_delta is not None and has_nl:
                    self._edit_newline_delta += data.count('\n')

    def delete(self, count: int = 1) -> str:
        otext = self.text
        ocpos = self.cursor_position
        line_start = otext.rfind('\n', 0, ocpos) + 1
        with self._known_edit_scope():
            deleted = super().delete(count=count)
        if deleted:
            has_nl = '\n' in deleted
            if has_nl or line_start != self._single_line_edit_start:
                self._non_cursor_version += 1
                self._single_line_edit_start = None if has_nl else line_start
            if self._track_edit_bounds:
                if ocpos < self._edit_min_pos:
                    self._edit_min_pos = ocpos
                if self._edit_newline_delta is not None and has_nl:
                    self._edit_newline_delta -= deleted.count('\n')
        return deleted

    def delete_before_cursor(self, count: int = 1) -> str:
        otext = self.text
        ocpos = self.cursor_position
        start_guess = 0 if count > ocpos else ocpos - count
        line_start = otext.rfind('\n', 0, start_guess) + 1
        with self._known_edit_scope():
            deleted = super().delete_before_cursor(count=count)
        if deleted:
            has_nl = '\n' in deleted
            if has_nl or line_start != self._single_line_edit_start:
                self._non_cursor_version += 1
                self._single_line_edit_start = None if has_nl else line_start
            if self._track_edit_bounds:
                start = 0 if count > ocpos else ocpos - len(deleted)
                if start < self._edit_min_pos:
                    self._edit_min_pos = start
                if self._edit_newline_delta is not None and has_nl:
                    self._edit_newline_delta -= deleted.count('\n')
        return deleted

    def reset(
        self,
        document: Document | None = None,
        append_to_history: bool = False,
    ) -> None:
        super().reset(document=document, append_to_history=append_to_history)
        self._text_version = 0
        self._non_cursor_version = 0
        self._single_line_edit_start = None
        self._vith_cell_column = None
        self._undo_stack = ColdTextStack(self._cold_compressor)  # type: ignore[assignment]
        self._redo_stack = ColdTextStack(self._cold_compressor)  # type: ignore[assignment]

    # -- Cluster-aware vertical cursor movement (docs/bugs/078.md) ------------

    def _effective_tabstop(self) -> int:
        eb_ref = getattr(self, '_vith_editor_buffer_ref', None)
        if eb_ref is not None:
            eb = eb_ref()
            if eb is not None:
                return max(1, int(eb.tabstop))
        return 8

    def cursor_up(self, count: int = 1) -> None:
        self._cursor_vertical(count, up=True)

    def cursor_down(self, count: int = 1) -> None:
        self._cursor_vertical(count, up=False)

    def _cursor_vertical(self, count: int, up: bool) -> None:
        """
        Cluster- and tab-aware replacement for `Buffer.cursor_up/cursor_down`.

        prompt_toolkit records `preferred_column` as a codepoint column of the
        row it was recorded on, so `j`/`k` drift visually across Thai/Lao, CJK,
        and tab-indented rows. We interpret the original column as a terminal
        display column (honoring `get_cwidth` and the buffer's effective
        `tabstop`) and remember it alongside `(src_col, src_row, tabstop)`, so
        every landing row maps back to the same visual column (Vim parity).
        """
        count = max(1, int(count))

        doc = self.document
        lines = doc.lines
        tabstop = self._effective_tabstop()
        remembered = getattr(self, "_vith_cell_column", None)
        sticky = self.preferred_column
        if sticky is None or remembered is None or remembered[0] != sticky:
            # Fresh recording (first vertical move or prompt_toolkit reset
            # the sticky): recorded on the *current* row.
            src_col = sticky if sticky is not None else doc.cursor_position_col
            src_row = min(doc.cursor_position_row, len(lines) - 1)
            src_line = lines[src_row]
            ordinal = _cell_ordinal(src_line, min(src_col, len(src_line)), tabstop=tabstop)
        elif remembered[3] != tabstop:
            # Tabstop changed mid-run (e.g. `:setlocal tabstop=N`): re-anchor
            # at the cursor's current position under the new tabstop rather
            # than mixing a codepoint column from an earlier row with the
            # current row.
            src_col = doc.cursor_position_col
            src_row = min(doc.cursor_position_row, len(lines) - 1)
            src_line = lines[src_row]
            ordinal = _cell_ordinal(src_line, min(src_col, len(src_line)), tabstop=tabstop)
        else:
            # Unchanged sticky & tabstop: reuse cached visual display column
            # without rescanning `src_line` on every repeated `j`/`k` motion.
            src_col, src_row, ordinal, _cached_ts = remembered
            src_row = min(src_row, len(lines) - 1)

        if up:
            target_row = max(0, doc.cursor_position_row - count)
        else:
            target_row = min(len(lines) - 1, doc.cursor_position_row + count)

        target_col = _start_of_cell_ordinal(lines[target_row], ordinal, tabstop=tabstop)

        self.cursor_position = doc.translate_row_col_to_index(target_row, target_col)

        # Keep prompt_toolkit's sticky compatible for other readers, and
        # remember it (with the resolved visual column and tabstop) for the
        # next vertical move.
        self.preferred_column = src_col
        self._vith_cell_column = (src_col, src_row, ordinal, tabstop)

    def _text_changed(self) -> None:
        # Covers text assignment, Document replacement and history-index
        # changes, so the undo stack can detect "cursor moved only" in O(1).
        self._text_version += 1
        self._vith_cell_column = None
        super()._text_changed()

    def save_to_undo_stack(self, clear_redo_stack: bool = True) -> None:
        if getattr(self, '_suppress_undo_saves', 0) > 0:
            return
        undo_stack = cast(ColdTextStack, self._undo_stack)
        if undo_stack and undo_stack.top_version == self._text_version:
            undo_stack.update_top_cursor(self.cursor_position)
        else:
            undo_stack.push(self.text, self.cursor_position, self._text_version)

        if clear_redo_stack:
            cast(ColdTextStack, self._redo_stack).clear()

    def undo(self) -> None:
        undo_stack = cast(ColdTextStack, self._undo_stack)
        redo_stack = cast(ColdTextStack, self._redo_stack)

        while undo_stack:
            text, cursor_position, text_version = undo_stack.pop()
            if text == self.text:
                # Preserve skipped (no-text-delta) snapshots in redo instead
                # of discarding them, so intermediate history is not lost.
                redo_stack.push(text, cursor_position, text_version)
                continue
            redo_stack.push(self.text, self.cursor_position, self._text_version)
            self.document = Document(text, cursor_position=cursor_position)
            self._text_version = text_version
            break

    def redo(self) -> None:
        redo_stack = cast(ColdTextStack, self._redo_stack)
        if redo_stack:
            self.save_to_undo_stack(clear_redo_stack=False)
            text, cursor_position, text_version = redo_stack.pop()
            self.document = Document(text, cursor_position=cursor_position)
            self._text_version = text_version

    def apply_search(
        self,
        search_state: Any,
        include_current_position: bool = True,
        count: int = 1,
    ) -> None:
        eb_ref = getattr(self, '_vith_editor_buffer_ref', None)
        if eb_ref is not None:
            eb = eb_ref()
            if eb is not None and eb.editor is not None:
                eb.editor.clear_hlsearch_suppression()
        super().apply_search(
            search_state,
            include_current_position=include_current_position,
            count=count,
        )

    def cold_text_stats(self) -> dict[str, Any]:
        """Return undo, redo and total compressed-history statistics."""
        undo = cast(ColdTextStack, self._undo_stack).stats
        redo = cast(ColdTextStack, self._redo_stack).stats
        return {
            'compressor': self.cold_compression_name,
            'level': self.cold_compression_level,
            'undo': undo,
            'redo': redo,
            'total': _combine_stats(undo, redo),
        }


def _combine_stats(*stats: dict[str, Any]) -> dict[str, Any]:
    count = sum(int(item['count']) for item in stats)
    raw_size = sum(int(item['raw_size_bytes']) for item in stats)
    compressed_size = sum(int(item['compressed_size_bytes']) for item in stats)
    ratio = (1 - compressed_size / raw_size) * 100 if raw_size else None
    return {
        'count': count,
        'raw_size_bytes': raw_size,
        'compressed_size_bytes': compressed_size,
        'compression_ratio_pct': ratio,
    }


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return '%.2f MB' % (num_bytes / (1024 * 1024))
    if num_bytes >= 1024:
        return '%.1f KB' % (num_bytes / 1024)
    return '%i B' % num_bytes


def _format_stack(label: str, stats: dict[str, Any]) -> str:
    ratio = stats.get('compression_ratio_pct')
    ratio_text = 'n/a' if ratio is None else 'size %.1f%% of raw' % (100.0 - float(ratio))
    return '  %-6s %4i snapshots  raw %8s  compressed %8s  %s' % (
        label + ':',
        int(stats['count']),
        _format_size(int(stats['raw_size_bytes'])),
        _format_size(int(stats['compressed_size_bytes'])),
        ratio_text,
    )


def format_cold_text_stats(stats: dict[str, Any]) -> list[str]:
    """Format stats returned by `ColdTextBuffer.cold_text_stats()`."""
    compressor = stats['compressor']
    level = int(stats['level'])
    level_text = '' if level <= 0 else ' level %i' % level
    return [
        'Cold-text compression: %s%s' % (compressor, level_text),
        _format_stack('undo', stats['undo']),
        _format_stack('redo', stats['redo']),
        _format_stack('total', stats['total']),
        '  (raw sizes are pickled bytes; active buffer text is not included)',
    ]
