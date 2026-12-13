# Contributor & Agent Testing Guide (`munchkin`)

## Architecture & Compatibility Floors
- **Python**: `>= 3.10`, **stdlib-only** (zero third-party imports in `python/munchkin/`; no PEP 701 backslashes or nested same-quotes inside f-string `{...}`; no 3.11+ stdlib imports).
- **Neovim**: `>= 0.10` (`lua/munchkin/` must avoid 0.10-deprecated APIs like `vim.tbl_flatten`, `vim.tbl_islist`, `vim.loop`, and avoid unguarded 0.11-only APIs).
- Zero third-party test runners: Python uses stdlib `unittest` (`tests/`), Lua uses pure-Lua headless runner (`tests/nvim/run.lua`).

## Test Layout
- `tests/test_yaml_io.py` — Pure-stdlib YAML parser/serializer and atomic file writes
- `tests/test_store_lifecycle.py` — `.munchkin/` state, lifecycle commands, reconciliation, and surgical `:MunchkinClear`
- `tests/test_hooks_and_transport.py` — Terminal detection, 3-branch matrix, and all 5 `agy` lifecycle hooks
- `tests/test_mcp_server.py` — Real subprocess stdio MCP JSON-RPC 2.0 round-trip tests
- `tests/test_fuzz.py` — Seed-reproducible Python fuzzer (`MUNCHKIN_FUZZ_SEED`, `MUNCHKIN_FUZZ_SCALE`)
- `tests/test_contract.py` — Deterministic Python<->Lua CLI, MCP, hook, adapter, doc, and fuzz parity interlocks
- `tests/test_nvim.lua` -> `tests/nvim/run.lua` — Modular headless Lua suites (`tests/nvim/test_*.lua`)
- `tests/fuzz_lua.lua` — Seed-reproducible headless Lua fuzzer

## Deterministic Core-to-Test Interlocks
When adding or changing commands, config options, CLI subcommands, MCP tools, hook events, or Lua public functions:
1. `tests/test_contract.py` fails unless:
   - Every subcommand in `cli.CLI_SUBCOMMANDS` and invoked in `lua/munchkin/*.lua` matches and has an executable probe.
   - Every tool in `mcp_server.TOOLS` has an executable probe, fuzz coverage (`test_fuzz.FUZZED_MCP_TOOLS`), and documentation in `PROTOCOL.md`, `README.md`, and `doc/munchkin.txt`.
   - `hooks.HOOK_EVENTS` matches `plugin_gen.install_agy_plugin`'s `hooks.json` events, has executable probes, and has fuzz coverage (`test_fuzz.FUZZED_HOOK_EVENTS`).
   - Every `:Munchkin*` command and config leaf key appears in `README.md` and `doc/munchkin.txt`.
2. `tests/nvim/test_contract.lua` fails unless:
   - Every live `:Munchkin*` command and config leaf key (`munchkin.defaults()`) is registered and exercised (with zero lowercase user command leaks).
   - Every non-`_`-prefixed export across `lua/munchkin/*.lua` is invoked during headless tests (`tests/nvim/run.lua` call-witnessing; max 5 justified entries in `UNEXECUTABLE_HEADLESS`).
3. Every `tests/nvim/test_*.lua` file on disk must be listed in `DOMAIN_FILES` inside `tests/nvim/run.lua`.

## Single-Source CI & Local Verification
GitHub Actions (`.github/workflows/ci.yml`) and `tests/run_ci_local.sh` both execute the exact same runner scripts in `tests/ci/`:
- `tests/ci/check_static.py` (Python 3.10 AST/PEP-701/stdlib-only/path/API/`:helptags`)
- `tests/ci/run_py.py` (`unittest` + strict warnings + zero skips)
- `tests/ci/run_nvim.sh` (headless Neovim + `tests/fuzz_lua.lua`)

Commands:
```sh
bash tests/run_ci_local.sh          # Full local CI parity gate
bash tests/run_ci_local.sh --audit  # Parity gate + Surface Scorecard + Python trace & Lua line coverage
```

Optional pre-push hook:
```sh
git config core.hooksPath .githooks
```
