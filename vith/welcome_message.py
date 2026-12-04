"""
The welcome message. This is displayed when the editor opens without any files.
"""

from __future__ import annotations

import platform
import sys
from functools import lru_cache

__all__ = (
    'WELCOME_MESSAGE_TOKENS',
    'WELCOME_MESSAGE_WIDTH',
    'WELCOME_MESSAGE_HEIGHT',
    'get_welcome_message_tokens',
)

WELCOME_MESSAGE_WIDTH = 36
WELCOME_MESSAGE_HEIGHT = 11

WELCOME_MESSAGE_TOKENS: list[tuple[str, str]]


@lru_cache(maxsize=1)
def _build_welcome_message_tokens() -> list[tuple[str, str]]:
    # Deferred: accessing `prompt_toolkit.__version__` (3.0.53+) or
    # `vith.__version__` (installed wheels) triggers `importlib.metadata`,
    # which is unnecessary when opening files directly.
    import prompt_toolkit

    import vith

    version = sys.version_info
    return [
        ('class:title', 'Vith - Thai-enabled Python Vi clone\n'),
        ('', "Fork of Jonathan Slenders's PyVim\n"),
        ('', 'By Chaiwat Suttipongsakul\n\n'),
        ('', 'version '),
        ('class:version', vith.__version__),
        ('', ', prompt_toolkit '),
        ('class:version', prompt_toolkit.__version__),
        ('', '\n'),
        ('', 'type :q'),
        ('class:key', '<Enter>'),
        ('', '            to exit\n'),
        ('', 'type :help'),
        ('class:key', '<Enter>'),
        ('', ' or '),
        ('class:key', '<F1>'),
        ('', ' for help\n\n'),
        ('', 'All feedback is appreciated.\n\n'),
        (
            'class:pythonversion',
            ' %s %i.%i.%i '
            % (platform.python_implementation(), version[0], version[1], version[2]),
        ),
    ]


def get_welcome_message_tokens() -> list[tuple[str, str]]:
    """Return formatted text tokens for the startup welcome popup."""
    return _build_welcome_message_tokens()


def __getattr__(name: str) -> object:
    if name == 'WELCOME_MESSAGE_TOKENS':
        tokens = _build_welcome_message_tokens()
        globals()['WELCOME_MESSAGE_TOKENS'] = tokens
        return tokens
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
