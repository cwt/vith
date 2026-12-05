import bisect
import re
from functools import lru_cache

from prompt_toolkit.completion import Completer, Completion, PathCompleter, WordCompleter
from prompt_toolkit.contrib.regular_languages.completion import GrammarCompleter
from prompt_toolkit.document import Document

from vith.io.backends import expand_env_vars

from ..filetypes import RENDER_ONLY_FILETYPES
from .grammar import COMMAND_GRAMMAR
from .options import SET_EXTRA_TOGGLE_ON_NAMES, SET_TOGGLE_GROUPS
from .registry import SET_COMMANDS, get_commands

__all__ = ('create_command_completer', 'FiletypeCompleter')

#: Matches the value part of `:set ... filetype=<prefix>` (and the `ft` alias),
#: with optional leading colon/whitespace (command-line buffer omits the
#: `:` prompt, `handle_command` strings include it).
_FILETYPE_VALUE_RE = re.compile(
    r'^\s*:?\s*(?:set|setlocal|setl)\s+(?:.*\s)?(?:filetype|ft)=([^\s]*)$'
)
#: Matches the trailing option token of `:set` / `:setlocal` / `:setl` (single
#: or multi-argument).
_SET_TOKEN_RE = re.compile(r'^\s*:?\s*(?:set|setlocal|setl)\s+(?:.*\s)?([^\s]*)$')


def _set_option_candidates(prefix: str) -> list[str]:
    """Return sorted `:set` option completion candidates for `prefix`."""
    candidates: set[str] = set(SET_COMMANDS.keys())
    candidates.add('all')
    if prefix.startswith('inv'):
        for _display, _attr, on_names, _off in SET_TOGGLE_GROUPS:
            for name in on_names:
                candidates.add('inv' + name)
        for name in SET_EXTRA_TOGGLE_ON_NAMES:
            candidates.add('inv' + name)
    return sorted(name for name in candidates if name.startswith(prefix))


@lru_cache(maxsize=1)
def _filetype_catalog() -> tuple[tuple[str, ...], dict[str, str]]:
    """
    Single-pass cached filetype catalog `(sorted_aliases, display_names)`
    (Pygments aliases plus render-only Mermaid aliases), avoiding duplicate
    `get_all_lexers()` scans (docs/bugs/166.md).
    """
    from pygments.lexers import get_all_lexers

    mapping: dict[str, str] = {}
    for name, alias_list, _, _ in get_all_lexers():
        for alias in alias_list:
            mapping.setdefault(alias, name)
    for alias in RENDER_ONLY_FILETYPES:
        mapping.setdefault(alias, 'Mermaid')
    return tuple(sorted(mapping)), mapping


class FiletypeCompleter(Completer):
    """
    Complete filetype aliases (Pygments plus render-only Mermaid) for
    `:set filetype=`.

    Empty prefix yields all aliases; otherwise only `startswith` matches
    via O(log A + K) binary search (mirroring `ColorSchemeCompleter`).
    """

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        start_pos = -len(text)
        aliases, display_names = _filetype_catalog()
        if not text:
            for alias in aliases:
                yield Completion(
                    alias,
                    start_position=start_pos,
                    display=alias,
                    display_meta=display_names.get(alias, ''),
                )
            return

        idx = bisect.bisect_left(aliases, text)
        n = len(aliases)
        while idx < n:
            alias = aliases[idx]
            if not alias.startswith(text):
                break
            yield Completion(
                alias,
                start_position=start_pos,
                display=alias,
                display_meta=display_names.get(alias, ''),
            )
            idx += 1


class BufferNameCompleter(Completer):
    """
    Complete on buffer names.
    Prefix matches are yielded first, followed by substring matches when a
    non-empty query is typed.
    """

    def __init__(self, editor):
        self.editor = editor

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        start_pos = -len(text)
        substring_matches = []

        for eb in self.editor.window_arrangement.editor_buffers:
            location = eb.location
            if location is None:
                continue
            if location.startswith(text):
                yield Completion(location, start_position=start_pos, display=location)
            elif text and text in location:
                substring_matches.append(location)

        for location in substring_matches:
            yield Completion(location, start_position=start_pos, display=location)


class ColorSchemeCompleter(Completer):
    """
    Complete on the names of the color schemes that are currently known to the
    Editor instance.
    """

    def __init__(self, editor):
        self.editor = editor

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        start_pos = -len(text)

        for style_name in self.editor.styles:
            if style_name.startswith(text):
                yield Completion(style_name, start_position=start_pos, display=style_name)


class CommandCompleter(Completer):
    """
    Dispatch `:set filetype=<tab>` to `FiletypeCompleter` and multi-argument
    `:set` option tokens (including `all` and `inv*`) before delegating
    everything else to the grammar completer.
    """

    def __init__(self, inner):
        self.inner = inner
        self.filetype_completer = FiletypeCompleter()

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        m = _FILETYPE_VALUE_RE.match(text)
        if m is not None:
            prefix = m.group(1)
            sub_document = Document(prefix, len(prefix))
            yield from self.filetype_completer.get_completions(sub_document, complete_event)
            return

        set_match = _SET_TOKEN_RE.match(text)
        if set_match is not None:
            token = set_match.group(1)
            if '=' in token:
                return
            start_pos = -len(token)
            for candidate in _set_option_candidates(token):
                yield Completion(candidate, start_position=start_pos, display=candidate)
            return

        yield from self.inner.get_completions(document, complete_event)


class _LazySystemCompleter(Completer):
    """
    Instantiate prompt_toolkit's `SystemCompleter` on first shell completion.

    `SystemCompleter.__init__` compiles another regular-language grammar, and
    the editor used to create four of them at startup for `:!cmd`, `:r !cmd`,
    `:[range]!cmd` and `:w !cmd`. Shell completion is rare, so use one shared
    lazy instance instead (riscv64 startup: ~60 ms).
    """

    def __init__(self) -> None:
        self._completer: Completer | None = None

    def get_completions(self, document, complete_event):
        if self._completer is None:
            from prompt_toolkit.contrib.completers.system import SystemCompleter

            self._completer = SystemCompleter()
        return self._completer.get_completions(document, complete_event)


class _EnvPathCompleter(PathCompleter):
    """`PathCompleter` that also expands environment variables (`$VAR`, `%VAR%`)."""

    def get_completions(self, document, complete_event):
        raw = document.text_before_cursor
        expanded = expand_env_vars(raw)
        if expanded != raw:
            document = Document(expanded, len(expanded))
        yield from super().get_completions(document, complete_event)


def create_command_completer(editor):
    commands = [c + ' ' for c in get_commands()]
    # `s`/`substitute` are dispatched by a special branch in handle_command
    # rather than through the registry, so add them explicitly (docs/bugs/224.md).
    commands.extend(('s ', 'substitute '))

    shell_completer = _LazySystemCompleter()
    inner = GrammarCompleter(
        COMMAND_GRAMMAR,
        {
            'command': WordCompleter(commands),
            'location': _EnvPathCompleter(expanduser=True),
            'write_append': _EnvPathCompleter(expanduser=True),
            'buffer_name': BufferNameCompleter(editor),
            'colorscheme': ColorSchemeCompleter(editor),
            'shell_command': shell_completer,
            'read_shell': shell_completer,
            'filter_shell': shell_completer,
            'write_shell': shell_completer,
        },
    )
    return CommandCompleter(inner)
