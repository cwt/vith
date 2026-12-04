"""
Startup tests for the lazily/background-compiled Ex command grammar.
"""

from __future__ import annotations

import threading

import vith.commands.grammar as grammar


class _FakeCompiledGrammar:
    def __init__(self) -> None:
        self.escaped: list[tuple[str, str]] = []

    def match(self, string):
        return 'full:' + string

    def match_prefix(self, string):
        return 'prefix:' + string

    def escape(self, varname, value):
        return f'{varname}={value}'

    def unescape(self, varname, value):
        return f'{varname}:{value}'


def test_command_grammar_is_lazy_until_first_use(monkeypatch):
    calls = []

    def fake_compile(expression):
        calls.append(expression)
        return _FakeCompiledGrammar()

    monkeypatch.setattr(grammar, 'compile', fake_compile)
    lazy = grammar.LazyCommandGrammar('some-grammar')

    assert calls == []

    assert lazy.match(':q') == 'full::q'
    assert lazy.match_prefix(':e ') == 'prefix::e '
    assert lazy.escape('location', 'a b') == 'location=a b'
    assert lazy.unescape('location', 'a b') == 'location:a b'
    assert calls == ['some-grammar']


def test_command_grammar_background_compile_is_idempotent(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = []

    def fake_compile(expression):
        calls.append(expression)
        started.set()
        # Keep the compile "in progress" until the test observes it.
        release.wait(5)
        return _FakeCompiledGrammar()

    monkeypatch.setattr(grammar, 'compile', fake_compile)
    lazy = grammar.LazyCommandGrammar('some-grammar')

    first_thread = lazy.start_background_compile()
    assert first_thread is not None
    assert started.wait(5)
    assert lazy.start_background_compile() is first_thread

    # A synchronous user blocks until the in-flight background compile finishes.
    release.set()
    assert lazy.match(':q') == 'full::q'
    first_thread.join(5)
    assert not first_thread.is_alive()
    assert calls == ['some-grammar']
