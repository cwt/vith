"""
vith: A pure-Python Vi clone with Thai & Lao script support.
"""

from __future__ import annotations

import os
import re

# In a development checkout (e.g. repo root), read directly from pyproject.toml
# so editing the version requires touching only pyproject.toml. The fallback
# is a single constant (docs/bugs/075.md); pyproject.toml remains primary.
_FALLBACK_VERSION = "0.16.6"
__version__: str


def _resolve_version() -> str:
    pyproject = os.path.join(
        os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "pyproject.toml"
    )
    if os.path.isfile(pyproject):
        with open(pyproject, encoding="utf-8") as pyproject_file:
            match = re.search(
                r'(?m)^version\s*=\s*["\']([^"\']+)["\']',
                pyproject_file.read(),
            )
        return match.group(1) if match else _FALLBACK_VERSION

    # Import `importlib.metadata` only for installed wheels. It pulls in
    # `email`, `zipfile`, etc., which is noticeable on slower CPUs (riscv64).
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("vith")
    except PackageNotFoundError:
        return _FALLBACK_VERSION


__all__ = ("__version__",)


# Backward-compat shims for pre-reorg flat imports (`vith.thai_words`,
# `vith.thai_classify`, ... moved to the `vith.thai` package in rev 278 with a
# 100% compat promise). Kept intentionally per docs/bugs/112.md item 4:
# no in-repo consumers, but external configs may still use them. Lazy via
# `__getattr__` so there is no import cost unless accessed.
def __getattr__(name: str) -> object:
    if name == "__version__":
        resolved = _resolve_version()
        globals()["__version__"] = resolved
        return resolved
    if name == "thai_words":
        from vith.thai import words

        return words
    if name == "thai_classify":
        from vith.thai import classify

        return classify
    if name == "thai_clusters":
        from vith.thai import clusters

        return clusters
    if name == "thai_patches":
        from vith.thai import patches

        return patches
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
