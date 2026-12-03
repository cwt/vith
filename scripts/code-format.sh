#!/bin/bash
set -euo pipefail

poetry run ruff format

# Remove trailing whitespace in all .py files (compatible with GNU/Linux, BusyBox, and BSD/macOS sed)
if sed --version >/dev/null 2>&1; then
  SED_INPLACE=(sed -i)
elif [[ "$(uname -s)" == "Darwin" || "$(uname -s)" == *BSD* ]]; then
  SED_INPLACE=(sed -i '')
else
  SED_INPLACE=(sed -i)
fi

find . \
  \( -path './.git' -o -path './.hg' -o -path './.venv' -o -path './build' -o -path './dist' \) -prune \
  -o -type f -name '*.py' -exec "${SED_INPLACE[@]}" 's/[[:space:]]*$//' {} +

