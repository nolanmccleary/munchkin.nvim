#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-$(command -v python3 || command -v python)}"
NVIM_BIN="${NVIM_BIN:-nvim}"

# Check older Python syntax if installed locally (e.g., Homebrew python3.10/3.11/3.12)
for py_name in python3.10 python3.11 python3.12; do
  py_bin="$(command -v "$py_name" 2>/dev/null || true)"
  if [ -z "$py_bin" ] && [ -x "/opt/homebrew/bin/$py_name" ]; then
    py_bin="/opt/homebrew/bin/$py_name"
  fi
  if [ -n "$py_bin" ] && [ -x "$py_bin" ]; then
    echo "== Syntax check ($("$py_bin" -V 2>&1) at $py_bin) =="
    "$py_bin" -c '
import glob, py_compile, sys
for p in sorted(glob.glob(sys.argv[1] + "/python/munchkin/*.py") + glob.glob(sys.argv[1] + "/tests/*.py") + glob.glob(sys.argv[1] + "/tests/ci/*.py")):
    py_compile.compile(p, doraise=True)
' "$ROOT"
  fi
done

echo "== Toolchain =="
NVIM_BIN="$NVIM_BIN" "$NVIM_BIN" --version | head -n 2
echo "Python: $("$PY" -V 2>&1) ($PY)"

NVIM_BIN="$NVIM_BIN" "$PY" "$ROOT/tests/ci/check_static.py"
"$PY" -W default "$ROOT/tests/ci/run_py.py" "$@"
NVIM_BIN="$NVIM_BIN" bash "$ROOT/tests/ci/run_nvim.sh" "$@"

echo "LOCAL_CI_PARITY_OK"
