"""Shared Pygments filetype-name canonicalization and fast filename lookup (docs/bugs/228.md)."""

from __future__ import annotations

import fnmatch
import importlib
import os
from functools import lru_cache
from typing import Any

_LexerEntry = tuple[str, str, tuple[str, ...], str]


@lru_cache(maxsize=1)
def _pygments_alias_map() -> dict[str, str]:
    """Map lexer aliases to canonical aliases without importing lexer modules."""
    mapping: dict[str, str] = {}
    try:
        from pygments.lexers._mapping import LEXERS

        for _cls, (_mod, _name, aliases, _fnames, _mimes) in LEXERS.items():
            if aliases:
                canonical = aliases[0].lower()
                for alias in aliases:
                    mapping.setdefault(alias.lower(), canonical)
    except Exception:
        pass
    return mapping


@lru_cache(maxsize=1)
def _builtin_filename_index() -> tuple[
    dict[str, list[_LexerEntry]],
    dict[str, list[_LexerEntry]],
    tuple[_LexerEntry, ...],
]:
    """
    Index built-in Pygments `LEXERS` filename patterns without importing lexer
    modules or scanning `importlib.metadata.entry_points()`.
    """
    by_literal: dict[str, list[_LexerEntry]] = {}
    by_ext: dict[str, list[_LexerEntry]] = {}
    complex_globs: list[_LexerEntry] = []
    try:
        from pygments.lexers._mapping import LEXERS

        for cls_name, (modname, _name, aliases, filenames, _mimes) in LEXERS.items():
            for pattern in filenames:
                entry: _LexerEntry = (modname, cls_name, aliases, pattern)
                if any(ch in pattern for ch in '?['):
                    complex_globs.append(entry)
                elif pattern.startswith('*.') and '*' not in pattern[2:] and '.' not in pattern[2:]:
                    by_ext.setdefault(pattern[1:], []).append(entry)
                elif '*' not in pattern:
                    by_literal.setdefault(pattern, []).append(entry)
                else:
                    complex_globs.append(entry)
    except Exception:
        pass
    return by_literal, by_ext, tuple(complex_globs)


def _match_builtin_lexers(location: str) -> list[_LexerEntry]:
    """Return built-in `LEXERS` entries whose filename pattern matches `location`."""
    filename = os.path.basename(location)
    if not filename:
        return []
    by_literal, by_ext, complex_globs = _builtin_filename_index()
    matches: list[_LexerEntry] = []
    literal_hits = by_literal.get(filename)
    if literal_hits:
        matches.extend(literal_hits)
    dot = filename.rfind('.')
    if dot >= 0:
        ext_hits = by_ext.get(filename[dot:])
        if ext_hits:
            matches.extend(ext_hits)
    for entry in complex_globs:
        if fnmatch.fnmatchcase(filename, entry[3]):
            matches.append(entry)
    return matches


def _load_lexer_class(modname: str, cls_name: str) -> Any:
    module = importlib.import_module(modname)
    return getattr(module, cls_name)


def _lexer_match_rating(item: tuple[Any, str]) -> tuple[float, str]:
    """Mirror Pygments' `find_lexer_class_for_filename` priority tie-breaker."""
    cls, pattern = item
    bonus = 0.5 if '*' not in pattern else 0.0
    return (cls.priority + bonus, cls.__name__)


def _best_builtin_lexer_class(matches: list[_LexerEntry]) -> Any:
    if len(matches) == 1:
        modname, cls_name, _aliases, _pattern = matches[0]
        return _load_lexer_class(modname, cls_name)
    loaded = [
        (_load_lexer_class(modname, cls_name), pattern)
        for modname, cls_name, _aliases, pattern in matches
    ]
    loaded.sort(key=_lexer_match_rating)
    return loaded[-1][0]


def filetype_for_filename(location: str) -> str:
    """
    Resolve a canonical filetype alias from `location`, preferring built-in
    Pygments `LEXERS` so standard files never trigger `importlib.metadata`
    plugin entry-point scans on startup.
    """
    matches = _match_builtin_lexers(location)
    if len(matches) == 1:
        entry_aliases = matches[0][2]
        return entry_aliases[0].lower() if entry_aliases else ''
    if matches:
        try:
            cls = _best_builtin_lexer_class(matches)
            cls_aliases = getattr(cls, 'aliases', None)
            if cls_aliases:
                return str(cls_aliases[0]).lower()
        except Exception:
            pass
        return ''

    try:
        from pygments.lexers import find_lexer_class_for_filename

        cls = find_lexer_class_for_filename(location)
        plugin_aliases = getattr(cls, 'aliases', None) if cls is not None else None
        if plugin_aliases:
            return str(plugin_aliases[0]).lower()
    except Exception:
        pass
    return ''


def get_lexer_for_filename(location: str, **options: Any) -> Any:
    """
    Instantiate a Pygments lexer for `location`, checking built-in `LEXERS`
    first to avoid `importlib.metadata.entry_points()` scans on startup.

    Falls back to `pygments.lexers.get_lexer_for_filename` when no built-in
    lexer matches so third-party plugin lexers continue to work.
    """
    matches = _match_builtin_lexers(location)
    if matches:
        cls = _best_builtin_lexer_class(matches)
        return cls(**options)

    from pygments.lexers import get_lexer_for_filename as pygments_get_lexer

    return pygments_get_lexer(location, **options)


#: Filetypes handled by optional render backends but absent from Pygments
#: (so they must still be accepted by `:set filetype=...`).
RENDER_ONLY_FILETYPES: frozenset[str] = frozenset({'mermaid', 'mmd'})


@lru_cache(maxsize=512)
def canonical_filetype(name: str) -> str:
    """Resolve a filetype name or alias to its primary canonical alias."""
    lowered = name.strip().lower()
    if not lowered:
        return lowered
    canonical = _pygments_alias_map().get(lowered)
    if canonical is not None:
        return canonical
    return lowered


def is_known_filetype(name: str) -> bool:
    """Whether `name` is a known Pygments lexer alias or render-only filetype."""
    lowered = name.strip().lower()
    return lowered in _pygments_alias_map() or lowered in RENDER_ONLY_FILETYPES


__all__ = (
    'RENDER_ONLY_FILETYPES',
    'canonical_filetype',
    'filetype_for_filename',
    'get_lexer_for_filename',
    'is_known_filetype',
)
