"""Tests for the prompt_toolkit performance fast paths (vith/perf_patches.py)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import types
from pathlib import Path
from typing import Any

import prompt_toolkit.key_binding.key_bindings as kb
import prompt_toolkit.renderer as ptk_renderer
import prompt_toolkit.utils as ptk_utils
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.keys import KEY_ALIASES, Keys
from prompt_toolkit.layout.screen import Char, Screen
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.styles import Style
from prompt_toolkit.styles.style_transformation import (
    DummyStyleTransformation,
    SetDefaultColorStyleTransformation,
)

from vith.perf_patches import install_prompt_toolkit_perf_patches

REPO_ROOT = Path(__file__).resolve().parents[1]

_APP = types.SimpleNamespace(layout=types.SimpleNamespace(current_window=None))


class _RecordingOutput(DummyOutput):
    def __init__(self) -> None:
        super().__init__()
        self.written: list[str] = []

    def write(self, data: str) -> None:
        self.written.append(data)


def _make_screen(rows: list[dict[int, tuple[str, str]]]) -> Screen:
    screen = Screen()
    screen.height = len(rows)
    screen.show_cursor = False
    for y, row in enumerate(rows):
        for x, (char, style) in row.items():
            screen.data_buffer[y][x] = Char(char, style)
    return screen


def _render(
    diff_fn: Any,
    rows: list[dict[int, tuple[str, str]]],
    previous_rows: list[dict[int, tuple[str, str]]] | None = None,
    transformation: Any = None,
) -> str:
    style = Style.from_dict({})
    attrs = ptk_renderer._StyleStringToAttrsCache(
        style.get_attrs_for_style_str,
        transformation or DummyStyleTransformation(),
    )
    has_style = ptk_renderer._StyleStringHasStyleCache(attrs)
    output = _RecordingOutput()
    previous = _make_screen(previous_rows) if previous_rows is not None else None
    diff_fn(
        _APP,
        output,
        _make_screen(rows),
        Point(0, 0),
        None,
        previous,
        None,
        False,
        False,
        attrs,
        has_style,
        Size(rows=6, columns=20),
        20,
    )
    return "".join(output.written)


def _perf_renderer_fn() -> Any:
    module_fn = ptk_renderer._output_screen_diff
    if getattr(module_fn, "_vith_thai_patched", False):
        return getattr(module_fn, "_vith_original")
    return module_fn


def _parse_result(parse_fn: Any, key: Any) -> tuple[Any, ...]:
    try:
        return ("ok", parse_fn(key))
    except Exception as exc:
        return ("err", type(exc).__name__, str(exc))


def test_install_succeeds_and_is_idempotent() -> None:
    assert install_prompt_toolkit_perf_patches() is True
    assert getattr(kb._parse_key, "_vith_perf_patched", False)
    assert getattr(ptk_utils._CharSizesCache.__missing__, "_vith_perf_patched", False)
    assert getattr(Char.__init__, "_vith_perf_patched", False)
    assert getattr(_perf_renderer_fn(), "_vith_perf_patched", False)
    assert install_prompt_toolkit_perf_patches() is True


def test_install_rewraps_existing_thai_renderer() -> None:
    assert install_prompt_toolkit_perf_patches() is True
    module_fn = ptk_renderer._output_screen_diff
    if getattr(module_fn, "_vith_thai_patched", False):
        # The Thai wrapper must sit on top of the optimized diff, not on the
        # pristine one it captured in its closure.
        thai_inner = getattr(module_fn, "_vith_original")
        assert getattr(thai_inner, "_vith_perf_patched", False)
        pristine_inner = getattr(thai_inner, "_vith_original")
        assert getattr(pristine_inner, "_vith_perf_patched", False) is False
    else:
        assert getattr(module_fn, "_vith_perf_patched", False)


def test_parse_key_parity() -> None:
    assert install_prompt_toolkit_perf_patches() is True
    patched = kb._parse_key
    original = getattr(patched, "_vith_original")
    cases: list[Any] = [
        Keys.ControlC,
        "a",
        "space",
        "escape",
        "c-a",
        "c-space",
        "f1",
        "",
        "ab",
        "control-c",
        "backspace",
        "enter",
    ]
    cases.extend(KEY_ALIASES)
    for key in cases:
        assert _parse_result(original, key) == _parse_result(patched, key), key


def test_cwidth_parity() -> None:
    assert install_prompt_toolkit_perf_patches() is True
    patched_missing = ptk_utils._CharSizesCache.__missing__
    original_missing = getattr(patched_missing, "_vith_original")
    samples = [
        "a",
        "ab",
        "hello world",
        " ",
        "  ",
        "\t",
        "\n",
        "\x01",
        "\xa0",
        "ก",
        "กำ",
        "😀",
        "❤️",
        "e\u0301",
        "é",
        "abc" * 40,
        "x" * 80,
    ]
    for sample in samples:
        original_cache = ptk_utils._CharSizesCache()
        patched_cache = ptk_utils._CharSizesCache()
        assert original_missing(original_cache, sample) == patched_cache[sample]

    # Long-string rotation still matches upstream.
    original_cache = ptk_utils._CharSizesCache()
    patched_cache = ptk_utils._CharSizesCache()
    min_len = ptk_utils._CharSizesCache.LONG_STRING_MIN_LEN
    for index in range(ptk_utils._CharSizesCache.MAX_LONG_STRINGS + 4):
        long_string = f"{index}:" + "x" * (min_len + 1)
        assert original_missing(original_cache, long_string) == patched_cache[long_string]


def test_char_width_parity() -> None:
    assert install_prompt_toolkit_perf_patches() is True
    patched_init = Char.__init__
    original_init = getattr(patched_init, "_vith_original")
    samples = ["a", " ", "ab", "\x01", "\xa0", "\x7f", "\t", "\n", "ก", "😀", "e\u0301", "❤️"]
    for sample in samples:
        for style in ("", "bold"):
            expected = Char.__new__(Char)
            actual = Char.__new__(Char)
            original_init(expected, sample, style)
            patched_init(actual, sample, style)
            assert (expected.char, expected.style, expected.width) == (
                actual.char,
                actual.style,
                actual.width,
            ), (sample, style)


def test_renderer_output_parity() -> None:
    assert install_prompt_toolkit_perf_patches() is True
    perf_fn = _perf_renderer_fn()
    original_fn = getattr(perf_fn, "_vith_original")
    assert getattr(original_fn, "_vith_perf_patched", False) is False

    cases = [
        ([{0: ("h", ""), 1: ("i", ""), 5: (" ", "")}], None, None),
        ([{0: ("a", ""), 19: (" ", "bg:red")}], None, None),
        ([{0: (" ", ""), 1: (" ", "")}], None, None),
        ([{0: ("ก", ""), 1: ("ำ", ""), 2: ("a", "")}], None, None),
        ([{0: ("a", "")}, {0: ("b", "")}], [{0: ("a", "")}, {0: ("b", "")}], None),
        (
            [{0: ("a", ""), 10: (" ", "")}],
            None,
            SetDefaultColorStyleTransformation(fg="#00ff00", bg="#0000ff"),
        ),
    ]
    for rows, previous_rows, transformation in cases:
        expected = _render(original_fn, rows, previous_rows, transformation)
        actual = _render(perf_fn, rows, previous_rows, transformation)
        assert actual == expected, (rows, previous_rows)


def test_fresh_process_installs_before_thai() -> None:
    code = textwrap.dedent(
        """
        from prompt_toolkit.layout.screen import Char
        import prompt_toolkit.renderer as renderer
        from vith.perf_patches import install_prompt_toolkit_perf_patches

        assert install_prompt_toolkit_perf_patches() is True
        assert getattr(renderer._output_screen_diff, '_vith_perf_patched', False)
        assert getattr(Char.__init__, '_vith_perf_patched', False)
        assert install_prompt_toolkit_perf_patches() is True
        print('OK')
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout


def test_fresh_process_installs_after_thai() -> None:
    code = textwrap.dedent(
        """
        import prompt_toolkit.renderer as renderer
        from vith.perf_patches import install_prompt_toolkit_perf_patches
        from vith.thai import install_prompt_toolkit_thai_patches

        assert install_prompt_toolkit_thai_patches() is True
        assert install_prompt_toolkit_perf_patches() is True
        module_fn = renderer._output_screen_diff
        assert getattr(module_fn, '_vith_thai_patched', False)
        assert getattr(module_fn._vith_original, '_vith_perf_patched', False)
        print('OK')
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout
