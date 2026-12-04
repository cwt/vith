"""
Performance monkey-patches for `prompt_toolkit` on slow CPUs (riscv64).

Upstream `prompt_toolkit` is pure Python in hot paths (per-cell `Char` /
`get_cwidth` / `wcwidth`, per-frame `get_max_column_index` scans, ~6000 key
bindings at startup). On x86_64 this is negligible (2ms/frame), on Spacemit
X60 riscv64 it is ~40x slower (90ms/frame, 3s startup). Missing `wcwidth` C
extension previously made it worse (fixed separately via
`pip install --no-binary wcwidth wcwidth`).

This module applies minimal, behavior-preserving fast paths from `vith`
without forking `prompt_toolkit`:

1. `_parse_key`: single-char keys skip `Keys()` exception (85% of Vi keys).
2. `_CharSizesCache.__missing__`: printable ASCII -> 1 / len, no `wcwidth()`.
3. `Char.__init__`: single printable ASCII -> width 1, no `get_cwidth()`.
4. `renderer._output_screen_diff.get_max_column_index`: reverse scan.

All patches are validated against the `prompt_toolkit` 3.0 API surface
(signatures, attributes, and the renderer source snippet), idempotent
(`_vith_perf_patched`), and fail-soft (warn + skip) on drift. Install via
`install_prompt_toolkit_perf_patches()`.

The renderer patch also works when the Thai patches were installed first:
the Thai wrapper captures the unoptimized diff in a closure, so this module
rebuilds the wrapped function and reinstalls the Thai wrapper around it.
"""

from __future__ import annotations

import inspect
import logging
import textwrap
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ("install_prompt_toolkit_perf_patches",)


def _mark_patched(wrapper: Any, orig: Any) -> Any:
    setattr(wrapper, "_vith_perf_patched", True)
    setattr(wrapper, "_vith_original", orig)
    return wrapper


def _signature_params(fn: Any) -> tuple[str, ...] | None:
    try:
        return tuple(inspect.signature(fn).parameters.keys())
    except (TypeError, ValueError):
        return None


def _install_parse_key_patch(applied: list[tuple[Any, str, object]] | None = None) -> bool:
    """Single-char fast path for `key_bindings._parse_key` (startup)."""
    try:
        import prompt_toolkit.key_binding.key_bindings as kb_mod
        from prompt_toolkit.keys import KEY_ALIASES, Keys
    except Exception as exc:
        logger.warning("perf patch: cannot import key_bindings: %s", exc)
        return False

    orig = getattr(kb_mod, "_parse_key", None)
    if orig is None:
        return False
    if getattr(orig, "_vith_perf_patched", False):
        return True
    if _signature_params(orig) != ("key",):
        logger.warning("perf patch: unexpected _parse_key signature; skipping.")
        return False

    def _fast_parse_key(key: Any) -> Any:
        if isinstance(key, Keys):
            return key
        # Alias lookup is a cheap dict get; single-char keys never match
        # multi-char KEY_ALIASES nor multi-char Keys values, so return
        # before the expensive Keys(key) try/except ValueError.
        aliased = KEY_ALIASES.get(key, key)
        if aliased == "space":
            aliased = " "
        if isinstance(aliased, str) and len(aliased) == 1:
            return aliased
        try:
            return Keys(aliased)
        except ValueError:
            pass
        # Match upstream's final validation (including the aliased key in the
        # message) for multi-char keys and non-string input.
        if len(aliased) != 1:
            raise ValueError(f"Invalid key: {aliased}")
        return aliased

    _mark_patched(_fast_parse_key, orig)
    if applied is not None:
        applied.append((kb_mod, "_parse_key", orig))
    kb_mod._parse_key = _fast_parse_key  # type: ignore[method-assign]
    return True


def _install_cwidth_patch(applied: list[tuple[Any, str, object]] | None = None) -> bool:
    """ASCII fast paths for `_CharSizesCache.__missing__` (rendering)."""
    try:
        import prompt_toolkit.utils as utils_mod
    except Exception as exc:
        logger.warning("perf patch: cannot import utils: %s", exc)
        return False

    wcwidth_fn: Any = getattr(utils_mod, "wcwidth", None)
    if wcwidth_fn is None:
        try:
            from wcwidth import wcwidth as _wcwidth
        except Exception as exc:
            logger.warning("perf patch: cannot import wcwidth: %s", exc)
            return False
        wcwidth_fn = _wcwidth

    cls = getattr(utils_mod, "_CharSizesCache", None)
    if cls is None:
        return False
    orig = getattr(cls, "__missing__", None)
    if orig is None:
        return False
    if getattr(orig, "_vith_perf_patched", False):
        return True
    if _signature_params(orig) != ("self", "string"):
        logger.warning("perf patch: unexpected _CharSizesCache.__missing__ signature; skipping.")
        return False
    if not hasattr(cls, "LONG_STRING_MIN_LEN") or not hasattr(cls, "MAX_LONG_STRINGS"):
        logger.warning("perf patch: _CharSizesCache constants missing; skipping.")
        return False
    try:
        probe = cls()
    except Exception as exc:
        logger.warning("perf patch: cannot instantiate _CharSizesCache: %s", exc)
        return False
    if not hasattr(probe, "_long_strings"):
        logger.warning("perf patch: _CharSizesCache._long_strings missing; skipping.")
        return False

    def _fast_missing(self: Any, string: str) -> int:
        result: int
        if len(string) == 1:
            o = ord(string)
            if 32 <= o < 127:
                result = 1
            else:
                result = max(0, wcwidth_fn(string))
        else:
            if string.isascii() and string.isprintable():
                result = len(string)
            else:
                getitem = self.__getitem__
                result = sum(getitem(c) for c in string)
        self[string] = result
        if len(string) > self.LONG_STRING_MIN_LEN:
            long_strings = self._long_strings
            long_strings.append(string)
            if len(long_strings) > self.MAX_LONG_STRINGS:
                key_to_remove = long_strings.popleft()
                if key_to_remove in self:
                    del self[key_to_remove]
        return result

    _mark_patched(_fast_missing, orig)
    if applied is not None:
        applied.append((cls, "__missing__", orig))
    cls.__missing__ = _fast_missing  # type: ignore[method-assign]
    return True


def _install_char_patch(applied: list[tuple[Any, str, object]] | None = None) -> bool:
    """ASCII fast path for `Char.__init__` (per-cell)."""
    try:
        import prompt_toolkit.layout.screen as screen_mod
        import prompt_toolkit.utils as utils_mod
    except Exception as exc:
        logger.warning("perf patch: cannot import layout.screen: %s", exc)
        return False

    cls = getattr(screen_mod, "Char", None)
    if cls is None or not hasattr(cls, "display_mappings"):
        return False
    orig = getattr(cls, "__init__", None)
    if orig is None:
        return False
    if getattr(orig, "_vith_perf_patched", False):
        return True
    if _signature_params(orig) != ("self", "char", "style"):
        logger.warning("perf patch: unexpected Char.__init__ signature; skipping.")
        return False
    if not callable(getattr(utils_mod, "get_cwidth", None)):
        logger.warning("perf patch: prompt_toolkit.utils.get_cwidth missing; skipping Char patch.")
        return False

    # Capture module (not function) so later Thai VS16 replacement is
    # picked up via attribute lookup. Single ASCII returns early without it.
    _utils_mod = utils_mod

    def _fast_init(self: Any, char: str = " ", style: str = "") -> None:
        mappings = self.display_mappings
        if char in mappings:
            if char == "\xa0":
                style += " class:nbsp "
            else:
                style += " class:control-character "
            char = mappings[char]
        self.char = char
        self.style = style
        if len(char) == 1:
            o = ord(char)
            if 32 <= o < 127:
                self.width = 1
                return
        self.width = _utils_mod.get_cwidth(char)

    _mark_patched(_fast_init, orig)
    if applied is not None:
        applied.append((cls, "__init__", orig))
    cls.__init__ = _fast_init  # type: ignore[method-assign]
    return True


def _compile_diff_source(orig: Any) -> Any | None:
    """
    Return a copy of `_output_screen_diff` with a reverse-scan
    `get_max_column_index`.

    Implemented via source transform (like Thai VS16 merge fix) so other
    upstream `_output_screen_diff` changes still apply; returns `None` if the
    expected snippet is absent.
    """
    try:
        src = textwrap.dedent(inspect.getsource(orig))
    except (OSError, TypeError) as exc:
        logger.warning("perf patch: cannot get _output_screen_diff source: %s", exc)
        return None

    old_block = (
        "    def get_max_column_index(row: dict[int, Char]) -> int:\n"
        '        """\n'
        "        Return max used column index, ignoring whitespace (without style) at\n"
        "        the end of the line. This is important for people that copy/paste\n"
        "        terminal output.\n"
        "\n"
        "        There are two reasons we are sometimes seeing whitespace at the end:\n"
        "        - `BufferControl` adds a trailing space to each line, because it's a\n"
        "          possible cursor position, so that the line wrapping won't change if\n"
        "          the cursor position moves around.\n"
        "        - The `Window` adds a style class to the current line for highlighting\n"
        "          (cursor-line).\n"
        '        """\n'
        "        numbers = (\n"
        "            index\n"
        "            for index, cell in row.items()\n"
        '            if cell.char != " " or style_string_has_style[cell.style]\n'
        "        )\n"
        "        return max(numbers, default=0)\n"
    )
    new_block = (
        "    def get_max_column_index(row: dict[int, Char]) -> int:\n"
        '        """\n'
        "        Return max used column index, ignoring whitespace (without style) at\n"
        "        the end of the line. This is important for people that copy/paste\n"
        "        terminal output.\n"
        "\n"
        "        There are two reasons we are sometimes seeing whitespace at the end:\n"
        "        - `BufferControl` adds a trailing space to each line, because it's a\n"
        "          possible cursor position, so that the line wrapping won't change if\n"
        "          the cursor position moves around.\n"
        "        - The `Window` adds a style class to the current line for highlighting\n"
        "          (cursor-line).\n"
        '        """\n'
        "        if not row:\n"
        "            return 0\n"
        "        cache = style_string_has_style\n"
        "        get = row.get\n"
        "        # Scan from the right: the first matching cell is the answer, and\n"
        "        # the common case (used trailing columns) exits immediately.\n"
        "        for index in range(max(row.keys()), -1, -1):\n"
        "            cell = get(index)\n"
        "            if cell is None:\n"
        "                continue\n"
        '            if cell.char != " " or cache[cell.style]:\n'
        "                return index\n"
        "        return 0\n"
    )

    if old_block not in src:
        logger.warning("perf patch: _output_screen_diff snippet not found; skipping trim patch.")
        return None

    src = src.replace(old_block, new_block, 1)
    namespace = dict(getattr(orig, "__globals__", {}))
    try:
        exec(compile(src, "<vith-perf-trim>", "exec"), namespace)
    except Exception as exc:
        logger.warning("perf patch: trim exec failed: %s", exc)
        return None

    patched = namespace.get("_output_screen_diff")
    if patched is None:
        logger.warning("perf patch: trim exec produced no function; skipping.")
        return None
    return _mark_patched(patched, orig)


def _install_renderer_trim_patch(
    applied: list[tuple[Any, str, object]] | None = None,
) -> bool:
    """
    Replace nested `get_max_column_index` with a reverse scan.

    If the Thai renderer wrapper is already installed, rebuild the wrapped
    diff and reinstall that wrapper around it: the wrapper captured the
    unoptimized function in its closure, so re-pointing `_vith_original`
    alone would not take effect.
    """
    try:
        import prompt_toolkit.renderer as renderer_mod
    except Exception as exc:
        logger.warning("perf patch: cannot import renderer: %s", exc)
        return False

    orig = getattr(renderer_mod, "_output_screen_diff", None)
    if orig is None:
        return False
    if getattr(orig, "_vith_perf_patched", False):
        return True

    thai_wrapper = None
    inner = orig
    if getattr(orig, "_vith_thai_patched", False):
        inner = getattr(orig, "_vith_original", None)
        if inner is None:
            logger.warning("perf patch: Thai renderer wrapper has no _vith_original; skipping.")
            return False
        if getattr(inner, "_vith_perf_patched", False):
            return True
        thai_wrapper = orig

    patched = _compile_diff_source(inner)
    if patched is None:
        return False

    if thai_wrapper is None:
        if applied is not None:
            applied.append((renderer_mod, "_output_screen_diff", orig))
        renderer_mod._output_screen_diff = patched  # type: ignore[method-assign]
        return True

    # Thai patches were installed first. Swap in the optimized diff, then
    # reinstall only the renderer wrapper (not the whole Thai patch set).
    renderer_mod._output_screen_diff = patched  # type: ignore[method-assign]
    try:
        from .thai.patches import _install_renderer_patch

        rewrapped = _install_renderer_patch()
    except Exception as exc:
        logger.warning("perf patch: cannot reinstall Thai renderer wrapper: %s", exc)
        rewrapped = False
    if not rewrapped or not getattr(renderer_mod._output_screen_diff, "_vith_thai_patched", False):
        renderer_mod._output_screen_diff = thai_wrapper  # type: ignore[method-assign]
        logger.warning("perf patch: Thai renderer wrapper reinstall failed; skipping trim patch.")
        return False
    if applied is not None:
        applied.append((renderer_mod, "_output_screen_diff", thai_wrapper))
    return True


def install_prompt_toolkit_perf_patches() -> bool:
    """
    Install minimal prompt_toolkit performance fast paths.

    Safe to call multiple times. Returns `True` only when every patch is
    applied (or already applied). Skips are fail-soft: patches that did apply
    stay active and the return value is `False`, so callers and tests can
    detect upstream drift. An unexpected exception rolls back the patches
    applied by this call. Installing before the Thai patches is not required;
    an existing Thai renderer wrapper is rebuilt around the optimized diff.
    """
    applied: list[tuple[Any, str, object]] = []
    try:
        results = {
            "parse_key": _install_parse_key_patch(applied),
            "cwidth": _install_cwidth_patch(applied),
            "char": _install_char_patch(applied),
            "trim": _install_renderer_trim_patch(applied),
        }
        if not all(results.values()):
            logger.warning("perf patches partially applied: %s", results)
            return False
        return True
    except Exception as exc:
        for target, attribute, orig_fn in reversed(applied):
            try:
                setattr(target, attribute, orig_fn)
            except Exception:
                pass
        logger.warning("perf patches failed, rolled back: %s", exc)
        return False
