from __future__ import annotations

import threading
from typing import Any

from prompt_toolkit.contrib.regular_languages.compiler import compile

from .ranges import ADDR_GRAMMAR, RANGE_GRAMMAR
from .registry import get_commands_taking_locations


def _longest_first(name: str) -> tuple[int, str]:
    # Sort key: longest alternatives first, so `wq`/`write` win over `w`
    # without relying on parser backtracking (docs/bugs/073.md). The
    # secondary alphabetical term keeps ordering deterministic
    # (docs/bugs/009.md).
    return (-len(name), name)


class LazyCommandGrammar:
    """
    Thread-safe proxy that compiles the Ex grammar on first use.

    `prompt_toolkit`'s regular-language compiler generates ~160 prefix and
    trailing-input regexes in addition to the full grammar. On slower CPUs
    (notably riscv64) that costs ~0.8 s, which used to block the first paint.
    The full editor can start (and paint) without this grammar: the command
    line is only needed after the user presses `:`. `Editor.run()` therefore
    calls `start_background_compile()` once the first frame is on screen.

    Any synchronous use (`match`, `match_prefix`, completion, highlighting)
    still works: it waits for / performs the compile on demand.
    """

    def __init__(self, expression: str) -> None:
        self._expression = expression
        self._compiled: Any = None
        self._compile_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._background_thread: threading.Thread | None = None
        self._background_started = False

    def _get_compiled(self) -> Any:
        compiled = self._compiled
        if compiled is not None:
            return compiled
        with self._compile_lock:
            if self._compiled is None:
                self._compiled = compile(self._expression)
            return self._compiled

    def start_background_compile(self) -> threading.Thread | None:
        """
        Start compiling on a daemon thread. Idempotent; returns the thread.
        """
        if self._compiled is not None:
            return self._background_thread
        with self._start_lock:
            if self._compiled is not None or self._background_started:
                return self._background_thread
            self._background_started = True
            thread = threading.Thread(
                target=self._compile_in_background,
                name='vith-ex-grammar',
                daemon=True,
            )
            self._background_thread = thread
        thread.start()
        return thread

    def _compile_in_background(self) -> None:
        try:
            self._get_compiled()
        except Exception:
            # Leave `_compiled` unset; the next synchronous use retries and
            # raises in the caller (where the error can be reported normally).
            pass

    def match(self, string: str) -> Any:
        return self._get_compiled().match(string)

    def match_prefix(self, string: str) -> Any:
        return self._get_compiled().match_prefix(string)

    def escape(self, varname: str, value: str) -> str:
        return self._get_compiled().escape(varname, value)

    def unescape(self, varname: str, value: str) -> str:
        return self._get_compiled().unescape(varname, value)


#: The compiled grammar for the Vim command line.
# Substitute ranges support %, numeric, ., $, '<, '>, and optional +/- offsets;
# any non-alphanumeric delimiter other than backslash or double quote is allowed.
COMMAND_GRAMMAR: Any = LazyCommandGrammar(
    r"""
    # Allow leading colons and whitespace. (They are ignored.)
    :*
    \s*
    (
        # Substitute command
        (?P<sub_range>%(range)s?) \s* (?P<command>s|substitute) (?P<sub_args>\s*[^a-zA-Z0-9_\\\s"].*)?   |

        # Read command (file or shell output insertion with optional line address).
        (?P<read_addr>%(addr)s)? \s* (?P<command>read|r) (\s* ! (?P<read_shell>.*) | \s+ (?P<location>\S.*))?   |

        # Range line-editing commands (:d, :y, :pu, :j with optional count).
        (?P<cmd_range>%(range)s)? \s* (?P<command>delete|yank|join|put|pu|d|y|j)(?P<force>!?) (\s+ (?P<cmd_arg>\S.*))?   |

        # Range move/copy commands (:m, :t, :co with destination address).
        (?P<cmd_range>%(range)s)? \s* (?P<command>move|copy|co|m|t) (\s* (?P<dest_addr>%(addr)s) | \s+ (?P<dest_addr>[^\s]+))?   |

        # Range sort and retab commands.
        (?P<cmd_range>%(range)s)? \s* (?P<command>sort|retab)(?P<force>!?) (\s+ (?P<cmd_arg>[^\s]+))?   |

        # Range normal command (:[range]norm[!] {keys} / :normal[!] {keys}).
        (?P<cmd_range>%(range)s)? \s* (?P<command>normal|norm)(?P<force>!?) \s+ (?P<norm_keys>.+)   |

        # Global / vglobal commands (:[range]g[!]/pat/[cmd], :[range]v/pat/[cmd]).
        (?P<cmd_range>%(range)s)? \s* (?P<command>vglobal|global|g|v)(?P<force>!?) (?P<global_args>\s*[^a-zA-Z0-9_\\\s"!].*)   |

        # Range shell filter (requires explicit range; bare :!cmd stays interactive).
        (?P<filter_range>%(range)s) \s* ! (?P<filter_shell>.*)   |

        # Range/append/pipe write command (:[range]w[!] [file | >> file | !cmd]).
        (?P<cmd_range>%(range)s)? \s* (?P<command>write|w)(?P<force>!?) (\s* >> \s* (?P<write_append>\S.*) | \s+ ! (?P<write_shell>.*) | \s+ (?P<location>\S.*))?   |

        # Commands accepting a location.
        (?P<command>%(commands_taking_locations)s)(?P<force>!?)  \s+   (?P<location>\S.*)   |

        # Commands accepting a buffer.
        (?P<command>bwipeout|bdelete|sbuffer|buffer|bd|bw|sb|b)(?P<force>!?)  \s+   (?P<buffer_name>\S.*)    |

        # Tab move command with position argument.
        (?P<command>tabmove|tabm) \s+ (?P<tab_arg>[^\s]+)    |

        # Bare line-address jump (:<N>, :$, :., :+N, :-N, :'<, :'>).
        (?P<go_to_line>%(addr)s)                                |

        # Set operation (bare `:set`, `:set all`, single or multiple options,
        # queries `opt?`, and toggles `opt!` / `invopt`).
        (?P<command>set|setlocal|setl) (\s+ (?P<set_option>[^\s=]+)(=(?P<set_value>[^\s]*))? (\s+ (?P<set_rest>\S.*))?)?   |

        # Colorscheme command
        (?P<command>colorscheme|colo) \s+ (?P<colorscheme>[^\s]+)    |

        # Shell command
        !(?P<shell_command>.*)                                  |

        # Any other normal command.
        (?P<command>[^\s!]+)(?P<force>!?)                         |

        # Accept the empty input as well. (Ignores everything.)
    )

    # Allow trailing space.
    \s*
"""
    % {
        'addr': ADDR_GRAMMAR,
        'range': RANGE_GRAMMAR,
        # Longest-first alternation for commands taking locations: the
        # longest command name is matched directly instead of relying on
        # generic-branch backtracking (deterministic ordering is retained;
        # docs/bugs/009.md and docs/bugs/073.md).
        'commands_taking_locations': '|'.join(
            sorted(get_commands_taking_locations(), key=_longest_first)
        ),
    }
)
