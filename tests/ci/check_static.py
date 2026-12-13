#!/usr/bin/env python3
"""Static parity checks shared by local CI and GitHub Actions (Python 3.10+ stdlib only)."""

from __future__ import annotations

import argparse
import ast
import glob
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FORBIDDEN_IMPORTS = frozenset({"tomllib"})
FORBIDDEN_ATTRS = frozenset({
    ("typing", "Self"),
    ("enum", "StrEnum"),
    ("asyncio", "TaskGroup"),
    ("itertools", "batched"),
    ("datetime", "UTC"),
})
FROZEN_310_STDLIB = frozenset({
    "__future__", "abc", "aifc", "antigravity", "argparse", "array", "ast", "asynchat",
    "asyncio", "asyncore", "atexit", "audioop", "base64", "bdb", "binascii", "bisect",
    "builtins", "bz2", "cProfile", "calendar", "cgi", "cgitb", "chunk", "cmath", "cmd",
    "code", "codecs", "codeop", "collections", "colorsys", "compileall", "concurrent",
    "configparser", "contextlib", "contextvars", "copy", "copyreg", "crypt", "csv",
    "ctypes", "curses", "dataclasses", "datetime", "dbm", "decimal", "difflib", "dis",
    "distutils", "doctest", "email", "encodings", "ensurepip", "enum", "errno",
    "faulthandler", "fcntl", "filecmp", "fileinput", "fnmatch", "fractions", "ftplib",
    "functools", "gc", "genericpath", "getopt", "getpass", "gettext", "glob",
    "graphlib", "grp", "gzip", "hashlib", "heapq", "hmac", "html", "http", "idlelib",
    "imaplib", "imghdr", "imp", "importlib", "inspect", "io", "ipaddress", "itertools",
    "json", "keyword", "lib2to3", "linecache", "locale", "logging", "lzma", "mailbox",
    "mailcap", "marshal", "math", "mimetypes", "mmap", "modulefinder", "msilib",
    "msvcrt", "multiprocessing", "netrc", "nis", "nntplib", "nt", "ntpath", "nturl2path",
    "numbers", "opcode", "operator", "optparse", "os", "ossaudiodev", "pathlib", "pdb",
    "pickle", "pickletools", "pipes", "pkgutil", "platform", "plistlib", "poplib",
    "posix", "posixpath", "pprint", "profile", "pstats", "pty", "pwd", "py_compile",
    "pyclbr", "pydoc", "pydoc_data", "pyexpat", "queue", "quopri", "random", "re",
    "readline", "reprlib", "resource", "rlcompleter", "runpy", "sched", "secrets",
    "select", "selectors", "shelve", "shlex", "shutil", "signal", "site", "smtpd",
    "smtplib", "sndhdr", "socket", "socketserver", "spwd", "sqlite3", "sre_compile",
    "sre_constants", "sre_parse", "ssl", "stat", "statistics", "string", "stringprep",
    "struct", "subprocess", "sunau", "symtable", "sys", "sysconfig", "syslog",
    "tabnanny", "tarfile", "telnetlib", "tempfile", "termios", "textwrap", "this",
    "threading", "time", "timeit", "tkinter", "token", "tokenize", "trace", "traceback",
    "tracemalloc", "tty", "turtle", "turtledemo", "types", "typing", "unicodedata",
    "unittest", "urllib", "uu", "uuid", "venv", "warnings", "wave", "weakref",
    "webbrowser", "winreg", "winsound", "wsgiref", "xdrlib", "xml", "xmlrpc", "zipapp",
    "zipfile", "zipimport", "zlib", "zoneinfo",
})


def _collect_py_files() -> tuple[list[str], list[str]]:
    py_prod = sorted(glob.glob(os.path.join(REPO_ROOT, "python", "munchkin", "*.py")))
    py_tests = sorted(glob.glob(os.path.join(REPO_ROOT, "tests", "*.py")))
    py_ci = sorted(glob.glob(os.path.join(REPO_ROOT, "tests", "ci", "*.py")))
    return py_prod, py_prod + py_tests + py_ci


def check_python_syntax_and_stdlib(errors: list[str]) -> None:
    py_prod, all_py = _collect_py_files()
    prod_set = set(py_prod)
    local_mods = {"munchkin", "test_fuzz"}
    stdlib = getattr(sys, "stdlib_module_names", FROZEN_310_STDLIB)

    for path in all_py:
        rel = os.path.relpath(path, REPO_ROOT)
        try:
            py_compile.compile(path, doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"{rel}: py_compile failed: {exc}")
            continue

        with open(path, "r", encoding="utf-8") as fh:
            src = fh.read()
        try:
            tree = ast.parse(src, filename=rel, feature_version=(3, 10))
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno}: Python 3.10 SyntaxError: {exc.msg}")
            continue

        imported_names: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                jseg = ast.get_source_segment(src, node) or ""
                m_q = re.match(r'^[fFrRuUbB]*("""|\'\'\'|"|\')', jseg)
                fquote = m_q.group(1) if m_q else ""
                for val in node.values:
                    if isinstance(val, ast.FormattedValue):
                        for sub in (val.value, val.format_spec):
                            if sub is not None:
                                seg = ast.get_source_segment(src, sub) or ""
                                if "\\" in seg:
                                    errors.append(
                                        f"{rel}:{node.lineno}: PEP 701 backslash in f-string expr (breaks Python 3.10/3.11): {seg!r}"
                                    )
                                if fquote and fquote in seg:
                                    errors.append(
                                        f"{rel}:{node.lineno}: PEP 701 quote reuse inside f-string expr (breaks Python 3.10/3.11): {seg!r}"
                                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top in FORBIDDEN_IMPORTS or (top in stdlib and top not in FROZEN_310_STDLIB):
                        errors.append(f"{rel}:{node.lineno}: Python 3.11+ stdlib import: {top}")
                    imported_names[alias.asname or top] = top
                    if path in prod_set and top not in stdlib and top not in local_mods:
                        errors.append(f"{rel}:{node.lineno}: non-stdlib third-party import in production code: {top!r}")
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".", 1)[0]
                if mod in FORBIDDEN_IMPORTS or (mod in stdlib and mod not in FROZEN_310_STDLIB) or any((mod, a.name) in FORBIDDEN_ATTRS for a in node.names):
                    errors.append(f"{rel}:{node.lineno}: Python 3.11+/3.12+ stdlib import from {mod}")
                if path in prod_set and node.level == 0 and mod and mod not in stdlib and mod not in local_mods:
                    errors.append(f"{rel}:{node.lineno}: non-stdlib third-party import in production code: {mod!r}")
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                base = imported_names.get(node.value.id, node.value.id)
                if (base, node.attr) in FORBIDDEN_ATTRS:
                    errors.append(f"{rel}:{node.lineno}: Python 3.11+/3.12+ attribute: {base}.{node.attr}")


def check_portability_and_lua_apis(errors: list[str]) -> None:
    path_re = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")
    scan_globs = (
        "lua/munchkin/*.lua",
        "plugin/*.lua",
        "python/munchkin/*.py",
        "tests/*.py",
        "tests/*.lua",
        "tests/nvim/*.lua",
        "tests/ci/*.py",
        "tests/ci/*.sh",
        ".githooks/*",
    )
    for pat in scan_globs:
        for path in sorted(glob.glob(os.path.join(REPO_ROOT, pat))):
            if not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, REPO_ROOT)
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for lno, ln in enumerate(fh, 1):
                    if path_re.search(ln):
                        errors.append(f"{rel}:{lno}: hardcoded home directory path: {ln.strip()}")

    nvim_api_re = re.compile(r"\bvim\.(?:lsp\.(?:config|enable|stop_client)|tbl_flatten|tbl_islist|loop)\b")
    for pat in ("lua/munchkin/*.lua", "plugin/*.lua", "tests/*.lua", "tests/nvim/*.lua"):
        for path in sorted(glob.glob(os.path.join(REPO_ROOT, pat))):
            rel = os.path.relpath(path, REPO_ROOT)
            is_prod = pat in ("lua/munchkin/*.lua", "plugin/*.lua")
            with open(path, "r", encoding="utf-8") as fh:
                for lno, ln in enumerate(fh, 1):
                    if is_prod and nvim_api_re.search(ln):
                        errors.append(f"{rel}:{lno}: deprecated/0.11-only Neovim API: {ln.strip()}")
                    if not is_prod and re.search(r"\bvim\.(?:tbl_flatten|tbl_islist|loop|lsp\.stop_client)\b", ln):
                        errors.append(f"{rel}:{lno}: deprecated Neovim API in test: {ln.strip()}")


def check_helptags(nvim_bin: str, errors: list[str]) -> None:
    exe = shutil.which(nvim_bin) or nvim_bin
    if not exe or not os.path.exists(exe):
        errors.append(f"Neovim executable not found for :helptags check: {nvim_bin}")
        return
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ)
        env["XDG_STATE_HOME"] = os.path.join(td, "state")
        env["XDG_DATA_HOME"] = os.path.join(td, "data")
        env["XDG_CACHE_HOME"] = os.path.join(td, "cache")
        proc = subprocess.run(
            [exe, "--headless", "-u", "NONE", "-i", "NONE", "-c", "try | helptags doc | catch | cquit 1 | endtry", "-c", "qa!"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            errors.append(f":helptags doc failed (rc={proc.returncode}): {proc.stderr.strip()} {proc.stdout.strip()}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Static parity checks for munchkin")
    parser.add_argument("--skip-helptags", action="store_true", help="Skip headless nvim :helptags validation")
    parser.add_argument("--nvim", default=os.environ.get("NVIM_BIN", "nvim"), help="Neovim executable path")
    args = parser.parse_args()

    errors: list[str] = []
    check_python_syntax_and_stdlib(errors)
    check_portability_and_lua_apis(errors)
    if not args.skip_helptags:
        check_helptags(args.nvim, errors)

    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    _, all_py = _collect_py_files()
    print(f"STATIC_PARITY_OK python_files={len(all_py)} stdlib_only=true")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
