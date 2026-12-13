#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
NVIM_BIN="${NVIM_BIN:-nvim}"

AUDIT=0
for arg in "$@"; do
  if [ "$arg" = "--audit" ]; then
    AUDIT=1
  fi
done

pick_utf8_locale() {
  if command -v locale >/dev/null 2>&1; then
    local avail
    avail="$(locale -a 2>/dev/null || true)"
    if printf '%s\n' "$avail" | grep -qiE '^C\.UTF-?8$'; then
      echo "C.UTF-8"
      return
    fi
    if printf '%s\n' "$avail" | grep -qiE '^en_US\.UTF-?8$'; then
      echo "en_US.UTF-8"
      return
    fi
  fi
  echo "en_US.UTF-8"
}

UTF8_LOC="$(pick_utf8_locale)"
export LC_ALL="$UTF8_LOC"
export LANG="$UTF8_LOC"

TMP_XDG="$(mktemp -d)"
trap 'rm -rf "$TMP_XDG"' EXIT
export XDG_STATE_HOME="$TMP_XDG/state"
export XDG_CACHE_HOME="$TMP_XDG/cache"
export XDG_DATA_HOME="$TMP_XDG/data"

run_nvim_case() {
  local label="$1"
  local script="$2"
  local expected_marker="$3"
  shift 3
  echo "== Headless Neovim ($label) =="
  local out_file="$TMP_XDG/nvim_out.log"
  if ! (cd "$ROOT" && "$NVIM_BIN" --headless -u NONE -i NONE "$@" --cmd "set rtp+=." -l "$script") 2>&1 | tee "$out_file"; then
    return 1
  fi
  if grep -q "is deprecated" "$out_file"; then
    echo "ERROR: deprecation warning detected in $label" >&2
    return 1
  fi
  if ! grep -q "$expected_marker" "$out_file"; then
    echo "ERROR: missing expected marker '$expected_marker' in $label" >&2
    return 1
  fi
}

if [ "$AUDIT" -eq 1 ]; then
  MUNCHKIN_LUA_COV=1 run_nvim_case "Lua domain + contract + coverage" "tests/test_nvim.lua" "ALL_MUNCHKIN_NVIM_HEADLESS_TESTS_OK"
else
  run_nvim_case "Lua domain + contract" "tests/test_nvim.lua" "ALL_MUNCHKIN_NVIM_HEADLESS_TESTS_OK"
fi
run_nvim_case "Lua fuzz suite" "tests/fuzz_lua.lua" "LUA_FUZZ_OK"
