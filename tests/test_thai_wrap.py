"""
Tests for Thai/Lao + English word-boundary line wrapping across both
editor soft-wraps (`:set wrap` + `:set linebreak`, including splits) and
Rich `:render` preview panes (`Markdown`, `RST`, tables, `Syntax`).
"""

from __future__ import annotations

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.layout import Layout
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.screen import Screen, WritePosition

from vith.commands.handler import handle_command
from vith.commands.preview import CommandPreviewer
from vith.layout import _FocusSyncingBufferControl, _WordWrapWindow
from vith.rc_file import apply_toml_config
from vith.render import render_document
from vith.thai import words as thai_words
from vith.thai import wrap as thai_wrap
from vith.thai.wrap import (
    compute_soft_wrap_breaks,
    install_rich_thai_wrap_patch,
    segment_wrap_tokens,
)

_THAI_SAMPLE = "สวัสดีครับผมชื่อวิทเป็นโปรแกรมแก้ไขข้อความภาษาไทยที่รองรับการตัดคำอย่างถูกต้องสวยงามมากครับ"


def _render_editor_screen(editor, width: int, height: int) -> Screen:
    """Render `editor`'s full layout into a `Screen` synchronously without an event loop."""
    editor.sync_with_prompt_toolkit()
    for eb in editor.window_arrangement.editor_buffers:
        eb.buffer._load_history_task = True  # type: ignore[assignment]
    editor.command_buffer._load_history_task = True  # type: ignore[assignment]
    editor.search_buffer._load_history_task = True  # type: ignore[assignment]

    screen = Screen()
    with set_app(editor.application):
        editor.editor_layout.layout.container.write_to_screen(
            screen, MouseHandlers(), WritePosition(0, 0, width, height), "", True, None
        )
    return screen


def _screen_row_text(screen: Screen, row: int, width: int) -> str:
    return "".join(screen.data_buffer[row][x].char for x in range(width))


def _slice_by_breaks(text: str, breaks: tuple[int, ...]) -> list[str]:
    pts = (0, *breaks, len(text))
    return [text[a:b] for a, b in zip(pts, pts[1:])]


# ---------------------------------------------------------------------------
# 1. Word-wrap tokenizer & punctuation / cluster invariants
# ---------------------------------------------------------------------------


def test_segment_wrap_tokens_thai_english_mixed_and_punctuation() -> None:
    """Tokenizer splits Thai runs by word boundary, keeps English intact, and glues punctuation."""
    text = "การพัฒนาซอฟต์แวร์ (software) ที่มีคุณภาพสูง!"
    tokens = [text[s:e] for s, e, is_ws in segment_wrap_tokens(text) if not is_ws]
    assert "(software)" in tokens
    # Exclamation mark stays attached to the preceding Thai word rather than stranding alone.
    assert tokens[-1].endswith("!") and len(tokens[-1]) > 1
    assert "".join(text[s:e] for s, e, _ in segment_wrap_tokens(text)) == text

    # Opening/closing brackets, quotes, Markdown emphasis, and Thai symbols stay glued.
    for sample, expected_first_prefix, expected_last_suffix in (
        ("(ภาษาไทย)", "(", ")"),
        ('"สวัสดีครับ"', '"', '"'),
        ("**ภาษาไทย**", "**", "**"),
        ("พ.ศ.", "พ.", "."),
        ("ฯลฯ", "ฯ", "ฯ"),
        ("ดีๆมาก", "ดีๆ", "มาก"),
    ):
        non_ws = [sample[s:e] for s, e, is_ws in segment_wrap_tokens(sample) if not is_ws]
        assert non_ws[0].startswith(expected_first_prefix)
        assert non_ws[-1].endswith(expected_last_suffix)
        assert "".join(non_ws) == sample

    # Mixed Thai + Lao + English without spaces never drops or duplicates characters.
    mixed = "ทดสอบภาษาไทยกับEnglishและທີ່ດິນ123"
    toks = [mixed[s:e] for s, e, _ in segment_wrap_tokens(mixed)]
    assert "".join(toks) == mixed
    assert "English" in toks

    # Mixed-script combining mark stays attached to its Latin base (no orphaned Mn).
    weird = "a\u0e48b"
    weird_toks = [weird[s:e] for s, e, _ in segment_wrap_tokens(weird)]
    assert weird_toks[0] == "a\u0e48"
    assert "".join(weird_toks) == weird


def test_segment_wrap_tokens_tier2_fallback_without_libthai(monkeypatch) -> None:
    """When libthai is unavailable, Tier 2 orthographic syllable rules still segment cleanly."""
    monkeypatch.setattr(thai_words, "_get_libthai", lambda: None)
    thai_wrap._compute_soft_wrap_breaks_cached.cache_clear()

    text = "เกาะน้ำดีๆที่ดิน"
    toks = [text[s:e] for s, e, _ in segment_wrap_tokens(text)]
    assert toks == ["เกาะ", "น้ำ", "ดีๆ", "ที่", "ดิ", "น"]
    assert "".join(toks) == text


# ---------------------------------------------------------------------------
# 2. Soft-wrap break calculation
# ---------------------------------------------------------------------------


def test_compute_soft_wrap_breaks_thai_english_and_mixed() -> None:
    """Breaks occur cleanly at Thai and English word boundaries and respect continuation prefix."""
    thai_wrap._compute_soft_wrap_breaks_cached.cache_clear()

    # Short lines hit fast path (no wrap).
    assert compute_soft_wrap_breaks("short line", 20) == ()
    assert compute_soft_wrap_breaks("สวัสดี", 20) == ()
    assert compute_soft_wrap_breaks("", 10) == ()
    assert compute_soft_wrap_breaks("abc", 0) == ()

    # Pure English wraps between words, never mid-word (row 0 cap 16, cont cap 13).
    eng = "The quick brown fox jumps over the lazy dog."
    eng_breaks = compute_soft_wrap_breaks(eng, 16, prefix0_width=0, cont_prefix_width=3)
    assert eng_breaks is not None
    eng_rows = _slice_by_breaks(eng, eng_breaks)
    assert eng_rows == ["The quick brown ", "fox jumps ", "over the lazy", " dog."]

    # Pure Thai wraps cleanly at word boundaries (no broken syllables/words).
    thai_breaks = compute_soft_wrap_breaks(_THAI_SAMPLE, 30, prefix0_width=0, cont_prefix_width=3)
    assert thai_breaks is not None and len(thai_breaks) >= 2
    thai_rows = _slice_by_breaks(_THAI_SAMPLE, thai_breaks)
    assert "".join(thai_rows) == _THAI_SAMPLE
    # Every break must lie on a Thai word boundary from `find_thai_word_breaks`.
    valid_word_breaks = set(thai_words.find_thai_word_breaks(_THAI_SAMPLE))
    assert set(thai_breaks).issubset(valid_word_breaks)

    # Exact-width line + BufferControl's synthetic trailing space does NOT pull the last word.
    exact = "hello test "
    exact_breaks = compute_soft_wrap_breaks(exact, 10, prefix0_width=0, cont_prefix_width=3)
    assert exact_breaks == (10,)
    assert _slice_by_breaks(exact, exact_breaks) == ["hello test", " "]


def test_compute_soft_wrap_breaks_edge_cases_folding_cjk_control_and_prefixes() -> None:
    """Overlong words fold by cell cluster, prefixes >= width return None, and huge lines skip cache."""
    thai_wrap._compute_soft_wrap_breaks_cached.cache_clear()

    # Prefix wider than or equal to width signals caller to fall back cleanly.
    assert compute_soft_wrap_breaks("hello world", 5, prefix0_width=0, cont_prefix_width=5) is None
    assert compute_soft_wrap_breaks("hello world", 5, prefix0_width=5, cont_prefix_width=0) is None

    # Overlong Thai word folds on cell clusters, never separating combining marks.
    long_thai = "ที่ดินที่ดินที่ดิน"
    breaks = compute_soft_wrap_breaks(long_thai, 4, prefix0_width=0, cont_prefix_width=0)
    assert breaks is not None
    for chunk in _slice_by_breaks(long_thai, breaks):
        assert chunk and not thai_wrap.is_combining_char(chunk[0])

    # Leading indentation + overlong identifier folds in place instead of emitting a blank row.
    indented_url = "    superlongidentifierwithoutspaces"
    url_breaks = compute_soft_wrap_breaks(indented_url, 12, prefix0_width=0, cont_prefix_width=3)
    assert url_breaks is not None
    rows = _slice_by_breaks(indented_url, url_breaks)
    assert rows[0].startswith("    super")

    # Wide CJK on extreme width=1 never loops infinitely and makes strict progress.
    cjk = "日本語"
    cjk_breaks = compute_soft_wrap_breaks(cjk, 1, prefix0_width=0, cont_prefix_width=0)
    assert cjk_breaks == (1, 2)

    # Control char `\x01` renders as `^A` (2 cells), matching `Char.display_mappings`.
    ctrl_line = "abcd\x01ef"
    ctrl_breaks = compute_soft_wrap_breaks(ctrl_line, 6, prefix0_width=0, cont_prefix_width=0)
    assert ctrl_breaks == (5,)

    # Megabyte / >64 KiB line bypasses LRU cache without polluting cache size.
    thai_wrap._compute_soft_wrap_breaks_cached.cache_clear()
    huge = "word " * 14000
    huge_breaks = compute_soft_wrap_breaks(huge, 40)
    assert huge_breaks is not None and len(huge_breaks) > 100
    assert thai_wrap._compute_soft_wrap_breaks_cached.cache_info().currsize == 0


# ---------------------------------------------------------------------------
# 3. Editor window splits, `:set linebreak`, scrolling, mouse, combining marks
# ---------------------------------------------------------------------------


def test_editor_linebreak_option_defaults_commands_preview_and_toml(editor) -> None:
    """`:set linebreak` (`lbr`) defaults to True and wires into commands, preview, and TOML."""
    editor.load_initial_files([None])
    assert editor.linebreak is True

    # Query, disable, toggle, and invert aliases.
    handle_command(editor, ":set lbr?")
    assert editor.message == "linebreak"

    handle_command(editor, ":set nolbr")
    assert editor.linebreak is False

    handle_command(editor, ":set lbr!")
    assert editor.linebreak is True

    handle_command(editor, ":set invlinebreak")
    assert editor.linebreak is False

    handle_command(editor, ":set linebreak")
    assert editor.linebreak is True

    # CommandPreviewer live-previews `:set nolbr` and restores on abort.
    previewer = CommandPreviewer(editor)
    previewer.preview(":set nolbr")
    assert editor.linebreak is False
    previewer.restore()
    assert editor.linebreak is True

    # TOML configuration accepts both canonical and short alias.
    errors: list[str] = []
    assert apply_toml_config(editor, {"editor": {"linebreak": False}}, error_handler=errors.append)
    assert errors == []
    assert editor.linebreak is False

    assert apply_toml_config(editor, {"editor": {"lbr": True}}, error_handler=errors.append)
    assert errors == []
    assert editor.linebreak is True


def test_vsplit_wraps_thai_and_english_nicely_and_toggles_with_nolbr(editor) -> None:
    """Vertical splits wrap Thai and English at word boundaries by default and respect `:set nolbr`."""
    editor.load_initial_files([None])
    eb = editor.window_arrangement.active_editor_buffer
    eb.buffer.text = (
        f"{_THAI_SAMPLE}\n"
        "เปิดไฟล์ config.toml ด้วย vith เพื่อตั้งค่า linebreak!\n"
        "The quick brown fox jumps over the lazy dog.\n"
    )
    handle_command(editor, ":vsp")

    # Render 64x15 with linebreak=True (default): each pane is ~31 cols wide (28-29 body cols).
    screen_lbr = _render_editor_screen(editor, width=64, height=15)
    left_rows = [_screen_row_text(screen_lbr, y, 31) for y in range(8)]
    # Line 1 Thai wraps cleanly before "ข้อความ" (no broken "ข้อค" / "วาม").
    assert "แก้ไข" in left_rows[0]
    assert "ข้อค" not in left_rows[0]
    assert "...ข้อความ" in left_rows[1]
    # Line 2 mixed Thai+English keeps both "config.toml" and "linebreak!" intact.
    assert "config.toml" in left_rows[3]
    assert "...เพื่อตั้งค่า linebreak!" in left_rows[4]
    # Line 3 English wraps cleanly between words.
    assert "jumps" in left_rows[5]
    assert "...over the lazy dog." in left_rows[6]

    # Switching to `:set nolbr` reverts to character-by-character wrapping.
    handle_command(editor, ":set nolbr")
    screen_nolbr = _render_editor_screen(editor, width=64, height=15)
    nolbr_row0 = _screen_row_text(screen_nolbr, 0, 31)
    assert "แก้ไขข้" in nolbr_row0  # character wrap slices mid-word into "ข้อความ"
    assert "ข้อความ" not in nolbr_row0


def test_word_wrap_window_right_margin_combining_marks_and_mouse_lookup() -> None:
    """Right-margin Thai combining marks merge cleanly and keep mouse reverse-lookup on base char."""
    # Width=10: "123456789" (9 cells) + "ที่" (1 cell, 3 codepoints) = 10 cells, followed by space + "ดิน".
    text = "123456789ที่ ดิน"
    buf = Buffer(document=Document(text, cursor_position=9))
    buf._load_history_task = True  # type: ignore[assignment]
    ctrl = _FocusSyncingBufferControl(on_focus=lambda: None, linebreak=True, buffer=buf)
    win = _WordWrapWindow(
        content=ctrl,
        wrap_lines=True,
        linebreak=True,
        cursorline=True,
        cursorcolumn=True,
        get_line_prefix=lambda lineno, wrap_count: (
            [("class:soft-wrap", "...")] if wrap_count > 0 else []
        ),
    )
    app: Application[object] = Application(layout=Layout(win))
    screen = Screen()
    with set_app(app):
        win._write_to_screen_at_index(screen, MouseHandlers(), WritePosition(0, 0, 10, 5), "", True)

    assert [screen.data_buffer[0][x].char for x in range(10)] == [
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
        "7",
        "8",
        "9",
        "ที่",
    ]
    assert "class:cursor-line" in screen.data_buffer[0][9].style
    assert "class:cursor-column" in screen.data_buffer[0][9].style

    assert win.render_info is not None
    rowcol_to_yx = win.render_info._rowcol_to_yx
    yx_to_rowcol = {v: k for k, v in rowcol_to_yx.items()}
    assert yx_to_rowcol[0, 9] == (0, 9)
    assert rowcol_to_yx[0, 9] == (0, 9)
    assert rowcol_to_yx[0, 10] == (0, 9)
    assert rowcol_to_yx[0, 11] == (0, 9)


def test_word_wrap_height_syncs_with_tall_wrapped_line_scroll() -> None:
    """`UIContent.get_height_for_line` agrees with `_WordWrapWindow` so `vertical_scroll_2` keeps cursor visible."""
    # Single tall Thai line wrapping onto > 4 rows in a 20x4 viewport, with cursor near the end.
    text = _THAI_SAMPLE
    cursor_col = len(text) - 4  # inside the final word "ครับ"
    buf = Buffer(document=Document(text, cursor_position=cursor_col))
    buf._load_history_task = True  # type: ignore[assignment]
    ctrl = _FocusSyncingBufferControl(on_focus=lambda: None, linebreak=True, buffer=buf)
    win = _WordWrapWindow(
        content=ctrl,
        wrap_lines=True,
        linebreak=True,
        get_line_prefix=lambda lineno, wrap_count: (
            [("class:soft-wrap", "...")] if wrap_count > 0 else []
        ),
    )
    app: Application[object] = Application(layout=Layout(win))
    screen = Screen()
    with set_app(app):
        win._write_to_screen_at_index(screen, MouseHandlers(), WritePosition(0, 0, 20, 4), "", True)

    assert win.render_info is not None
    # Height exceeds viewport height (4), so `vertical_scroll_2` scrolled down to reveal cursor.
    assert win.render_info.get_height_for_line(0) > 4
    assert win.vertical_scroll_2 > 0
    # Cursor is mapped to a visible screen row inside [0, 3].
    cpos = screen.cursor_positions.get(win)
    assert cpos is not None
    assert 0 <= cpos.y < 4
    assert 0 <= cpos.x < 20


# ---------------------------------------------------------------------------
# 4. Rich `:render` Thai word-boundary wrapping & table measurement
# ---------------------------------------------------------------------------


def test_render_markdown_wraps_thai_at_word_boundaries() -> None:
    """`:render` Markdown wraps Thai prose at word boundaries and preserves inline styling."""
    res = render_document(_THAI_SAMPLE, location="notes.md", width=30)
    lines = [ln.rstrip() for ln in res.plain_text.split("\n") if ln.strip()]
    assert len(lines) == 3
    # No broken words like "ข้อค"/"วาม" or "ถูกต้"/"อง".
    assert lines[0] == "สวัสดีครับผมชื่อวิทเป็นโปรแกรมแก้ไข"
    assert lines[1] == "ข้อความภาษาไทยที่รองรับการตัดคำอย่าง"
    assert lines[2] == "ถูกต้องสวยงามมากครับ"
    assert "".join(lines) == _THAI_SAMPLE

    # Inline bold/italic across wrapped Thai+English lines preserves styles 1-to-1.
    styled_md = (
        "เปิดไฟล์ **config.toml** เพื่อตั้งค่า *การตัดคำภาษาไทย* "
        "ในโปรแกรมแก้ไขข้อความภาษาไทยที่รองรับการตัดคำอย่างถูกต้อง!"
    )
    styled_res = render_document(styled_md, location="styled.md", width=32)
    plain_lines = styled_res.plain_text.split("\n")
    assert len(plain_lines) == len(styled_res.styled_lines)
    for plain, frags in zip(plain_lines, styled_res.styled_lines):
        assert "".join(frag[1] for frag in frags) == plain
    all_styles = " ".join(frag[0] for line in styled_res.styled_lines for frag in line)
    assert "bold" in all_styles
    assert "italic" in all_styles
    # Trailing `!` stays attached to the final word rather than stranding on its own line.
    assert not any(ln.strip() == "!" for ln in plain_lines)


def test_render_table_and_rst_and_syntax_wrap_thai_nicely() -> None:
    """Markdown/CSV tables, RST, and Syntax all wrap Thai text at word boundaries."""
    # 1. Markdown table with long unspaced Thai cell.
    md_table = (
        "| คำ | คำอธิบาย |\n| --- | --- |\n| วิท | โปรแกรมแก้ไขข้อความภาษาไทยที่รองรับการตัดคำอย่างถูกต้อง |\n"
    )
    tbl_res = render_document(md_table, location="table.md", width=42)
    assert "วิท" in tbl_res.plain_text
    assert "โปรแกรมแก้ไขข้อความภาษาไทย" in tbl_res.plain_text
    # Ensure `Text.__rich_measure__` gives realistic word-based min width (not whole sentence).
    from rich.console import Console
    from rich.text import Text

    install_rich_thai_wrap_patch()
    con = Console(width=40)
    measurement = Text("โปรแกรมแก้ไขข้อความภาษาไทย").__rich_measure__(con, con.options)
    assert measurement.minimum < measurement.maximum
    assert measurement.minimum <= 10

    # 2. CSV table with Thai description.
    csv_text = "Name,Desc\nvith,โปรแกรมแก้ไขข้อความภาษาไทยที่รองรับการตัดคำอย่างถูกต้อง\n"
    csv_res = render_document(csv_text, location="data.csv", width=36)
    assert "vith" in csv_res.plain_text
    assert "ข้อค\n" not in csv_res.plain_text

    # 3. reStructuredText.
    rst_text = f"หัวข้อ\n======\n\n{_THAI_SAMPLE}\n"
    rst_res = render_document(rst_text, location="doc.rst", width=30)
    rst_lines = [ln.strip() for ln in rst_res.plain_text.split("\n") if ln.strip()]
    assert any(ln == "ข้อความภาษาไทยที่รองรับการตัดคำอย่าง" for ln in rst_lines)

    # 4. Syntax (code with long Thai comment).
    py_text = f"# {_THAI_SAMPLE}\nx = 1\n"
    py_res = render_document(py_text, location="script.py", filetype="python", width=34)
    assert "x = 1" in py_res.plain_text
    assert "แก้ไข" in py_res.plain_text


def test_render_split_v_wraps_both_source_and_preview_panes_nicely(editor) -> None:
    """:render-split-v wraps Thai+English nicely in BOTH left editor pane and right preview pane."""
    editor.load_initial_files([None])
    eb = editor.window_arrangement.active_editor_buffer
    eb.location = "notes.md"
    eb.buffer.text = f"# หัวข้อ\n\n{_THAI_SAMPLE}\n"

    handle_command(editor, ":render-split-v")
    # Preview pane keeps soft-wrap / linebreak disabled because Rich pre-wraps it.
    preview_win = next(
        w
        for w in editor.window_arrangement.active_tab.windows()
        if w.editor_buffer.is_render_preview
    )
    assert preview_win.pt_window is not None
    assert preview_win.pt_window.wrap_lines() is False
    assert preview_win.pt_window.linebreak() is False

    # First render pass populates render_info window widths; refresh preview at split width.
    _render_editor_screen(editor, width=68, height=14)
    for ctrl in list(editor._live_render_controllers):
        ctrl.on_after_render()
        ctrl.render_sync()
    screen = _render_editor_screen(editor, width=68, height=14)

    # Split each screen row on the vertical border `│` (screen columns, not codepoints).
    rows = [_screen_row_text(screen, y, 68) for y in range(10)]
    left_pane = [r.split("│", 1)[0].rstrip() for r in rows if "│" in r]
    right_pane = [r.split("│", 1)[1].rstrip() for r in rows if "│" in r]
    # Left pane (source editor) wraps cleanly before "ข้อความ" (never mid-word).
    assert any(ln.endswith("แก้ไข") for ln in left_pane)
    assert any("...ข้อความภาษาไทย" in ln for ln in left_pane)
    # Right pane (Rich preview) fits the whole word "ข้อความ" on one line and
    # starts the next line cleanly on "ภาษาไทย" (never slicing mid-word).
    assert any(ln.endswith("แก้ไขข้อความ") for ln in right_pane)
    assert any(ln.startswith("ภาษาไทย") for ln in right_pane)


def test_render_thai_wrap_tier2_fallback_without_libthai(monkeypatch) -> None:
    """Rich `:render` still avoids splitting Thai syllables/marks when libthai is absent."""
    monkeypatch.setattr(thai_words, "_get_libthai", lambda: None)
    res = render_document("เกาะน้ำดีๆที่ดินผู้ใหญ่หาผ้าใหม่ให้สะใภ้ใช้คล้องคอ", location="t.md", width=18)
    lines = [ln.strip() for ln in res.plain_text.split("\n") if ln.strip()]
    assert len(lines) >= 2
    for ln in lines:
        assert not thai_wrap.is_combining_char(ln[0])
    assert "".join(lines) == "เกาะน้ำดีๆที่ดินผู้ใหญ่หาผ้าใหม่ให้สะใภ้ใช้คล้องคอ"


def test_install_rich_thai_wrap_patch_skips_on_signature_drift(monkeypatch) -> None:
    """Signature drift in rich._wrap.divide_line fails soft without raising."""
    import rich._wrap as rich_wrap

    def drifted(text):
        return []

    monkeypatch.setattr(thai_wrap, "_rich_patch_installed", False)
    monkeypatch.setattr(rich_wrap, "divide_line", drifted)
    assert install_rich_thai_wrap_patch() is False
    assert rich_wrap.divide_line is drifted


def test_word_wrap_breakindent_prefix_overflow_cjk_vs16_and_rich_fold(editor) -> None:
    """Cover breakindent, prefix>=width fallback, CJK/VS16, ZeroWidthEscape, and Rich fold=False."""
    from prompt_toolkit.layout.controls import UIContent
    from prompt_toolkit.token import ZeroWidthEscape

    # 1. `:set breakindent` + word-wrap indents continuation rows cleanly.
    editor.load_initial_files([None])
    eb = editor.window_arrangement.active_editor_buffer
    eb.buffer.text = "    เปิดไฟล์ config.toml ด้วย vith เพื่อตั้งค่า linebreak!\n"
    handle_command(editor, ":set breakindent")
    screen = _render_editor_screen(editor, width=32, height=8)
    row0 = _screen_row_text(screen, 0, 32)
    row1 = _screen_row_text(screen, 1, 32)
    assert "    เปิดไฟล์" in row0
    assert "    ..." in row1

    # 2. Prefix >= width falls back safely without looping (both height & copy_body).
    eb.buffer.text = " " * 30 + "สวัสดีครับ\n"
    screen_narrow = _render_editor_screen(editor, width=20, height=6)
    assert screen_narrow.height >= 6

    # 3. Direct copy_body_word_wrap with CJK wide chars, VS16 widening,
    #    ZeroWidthEscape, and menu_position.
    prev_vsaw = thai_wrap._vsaw_enabled()
    import vith.thai.clusters as thai_clusters

    thai_clusters.variation_selector_always_wide = True
    try:
        content = UIContent(
            get_line=lambda i: [
                (ZeroWidthEscape, "\x1b]0;t\x07"),
                ("", "日本語 \u2764\ufe0f ที่ดิน "),
            ],
            line_count=1,
            cursor_position=thai_wrap.Point(x=0, y=0),
            menu_position=thai_wrap.Point(x=4, y=0),
        )
        win = _WordWrapWindow(wrap_lines=True, linebreak=True)
        sc = Screen()
        vis, rc = thai_wrap.copy_body_word_wrap(
            win,
            content,
            sc,
            WritePosition(0, 0, 8, 4),
            move_x=0,
            width=8,
            has_focus=True,
            always_hide_cursor=True,
            get_line_prefix=lambda ln, wc: [("", "...")] if wc > 0 else [],
        )
        assert len(vis) >= 2
        assert (0, 0) in rc
        assert win in sc.menu_positions
        assert sc.show_cursor is False
    finally:
        thai_clusters.variation_selector_always_wide = prev_vsaw

    # 4. Rich divide_line with fold=False (crop) and overlong Thai word > width.
    import rich._wrap as rich_wrap

    install_rich_thai_wrap_patch()
    offsets_fold = rich_wrap.divide_line("โปรแกรมแก้ไขข้อความ", 4, fold=True)
    assert offsets_fold and all(0 < o < len("โปรแกรมแก้ไขข้อความ") for o in offsets_fold)
    offsets_crop = rich_wrap.divide_line("สวัสดี โปรแกรมแก้ไข", 4, fold=False)
    assert offsets_crop
