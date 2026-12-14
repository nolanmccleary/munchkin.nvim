"""Pure-stdlib YAML parser/serializer and atomic file helpers for Munchkin."""

from __future__ import annotations

import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

CANONICAL_KEY_ORDER = [
    "id",
    "title",
    "fixed",
    "assignee",
    "ownership_history",
    "issue_summary",
    "proposed_fix",
    "files_touched",
    "staging",
    "staging_comments",
]
_CANONICAL_KEY_SET = frozenset(CANONICAL_KEY_ORDER)

BLOCK_SCALAR_KEYS = {
    "issue_summary",
    "proposed_fix",
    "staging",
    "staging_comments",
}

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_UNESCAPE_MAP = {"n": "\n", "r": "\r", "t": "\t", "v": "\v", "f": "\f", "\\": "\\", '"': '"', "0": "\0", "/": "/"}
_UNESCAPE_RE = re.compile(r'\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|["\\nrtvf0/])')
_INT_RE = re.compile(r"-?[0-9]+")
_NUM_RE = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_BLOCK_HDR_RE = re.compile(r"\|(?:[1-9][0-9]*)?[-+]?|\|[-+]?(?:[1-9][0-9]*)?")
_INDENT_DIGITS_RE = re.compile(r"([1-9][0-9]*)")
_UNQUOTED_COLON_RE = re.compile(r":(?:\s|$)")
_NEEDS_QUOTE_RE = re.compile(r'[:#{}\[\]\n\r\t\v\f\x00-\x1f\x7f\x85\u2028\u2029"\\]|^[-*&!|>%@`\']')
_BOOL_NULL_WORDS = frozenset({"true", "false", "null", "yes", "no", "~"})
_CTRL_ESC_RE = re.compile(r'[\x00-\x1f\x7f\x85\u2028\u2029\\"]')
_BASE_ESCAPE = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t", "\v": "\\v", "\f": "\\f", "\0": "\\0"}


def _escape_double(text: str) -> str:
    return _CTRL_ESC_RE.sub(lambda m: _BASE_ESCAPE.get(m.group(0)) or f"\\u{ord(m.group(0)):04x}", text)


def _unescape_double(match: re.Match[str]) -> str:
    tok = match.group(1)
    if tok.startswith(("u", "x")):
        return chr(int(tok[1:], 16))
    return _UNESCAPE_MAP[tok]


def _split_lines_strict(text: str) -> list[str]:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")


def atomic_write_text(path: Path | str, content: str) -> None:
    """Write text atomically via sibling temp file, fsync, and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    prev_mode: int | None = None
    with suppress(OSError):
        if target.exists():
            prev_mode = stat.S_IMODE(target.stat().st_mode)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.tmp.", dir=str(target.parent))
    fh = None
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
        fh.close()
        fh = None
        if prev_mode is not None:
            with suppress(OSError):
                os.chmod(tmp_name, prev_mode)
        os.replace(tmp_name, target)
        with suppress(OSError):
            dfd = os.open(str(target.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    except BaseException:
        if fh is not None:
            with suppress(OSError):
                fh.close()
        else:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def slugify(text: str, max_len: int = 48) -> str:
    """Return a clean lowercase hyphenated slug for issue filenames."""
    slug = _SLUG_RE.sub("-", (text or "").lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "issue"


def _iter_unquoted(text: str) -> Iterator[tuple[int, str]]:
    """Yield `(idx, ch)` for characters outside single/double YAML quotes."""
    in_s = in_d = esc = False
    for idx, ch in enumerate(text):
        if esc:
            esc = False
        elif ch == "\\" and in_d:
            esc = True
        elif ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif not in_s and not in_d:
            yield idx, ch


def _strip_inline_comment(line: str) -> str:
    if "#" not in line:
        return line
    for idx, ch in _iter_unquoted(line):
        if ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx].rstrip()
    return line


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    if sep not in text:
        s = text.strip()
        return [s] if s else []
    parts: list[str] = []
    start = depth = 0
    for idx, ch in _iter_unquoted(text):
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            parts.append(text[start:idx].strip())
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _split_kv(text: str) -> tuple[str, str] | None:
    m = _UNQUOTED_COLON_RE.search(text)
    if m and "'" not in text[: m.start()] and '"' not in text[: m.start()]:
        i = m.start()
        return text[:i].strip(), text[i + 1 :].strip()
    n = len(text)
    for idx, ch in _iter_unquoted(text):
        if ch == ":" and (idx + 1 == n or text[idx + 1].isspace()):
            return text[:idx].strip(), text[idx + 1 :].strip()
    return None


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val or val in {"null", "Null", "NULL", "~"}:
        return None
    if val in {"true", "True", "TRUE"}:
        return True
    if val in {"false", "False", "FALSE"}:
        return False
    if len(val) >= 2:
        if val[0] == '"' and val[-1] == '"':
            return _UNESCAPE_RE.sub(_unescape_double, val[1:-1])
        if val[0] == "'" and val[-1] == "'":
            return val[1:-1].replace("''", "'")
        if val[0] == "[" and val[-1] == "]":
            inner = val[1:-1].strip()
            return [_parse_scalar(item) for item in _split_top_level(inner)] if inner else []
        if val[0] == "{" and val[-1] == "}":
            inner = val[1:-1].strip()
            if not inner:
                return {}
            out: dict[str, Any] = {}
            for pair in _split_top_level(inner):
                kv = _split_kv(pair)
                if kv is not None:
                    k, v = kv
                    out[str(_parse_scalar(k) if k[:1] in "'\"" else k)] = _parse_scalar(v)
            return out
    if _INT_RE.fullmatch(val):
        return int(val)
    return val


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _read_block_scalar(lines: list[str], start_idx: int, parent_indent: int, header: str) -> tuple[str, int]:
    keep = "+" in header
    m_ind = _INDENT_DIGITS_RE.search(header)
    block_indent: int | None = (parent_indent + int(m_ind.group(1))) if m_ind else None
    raw_lines: list[str] = []
    idx = start_idx

    while idx < len(lines):
        line = lines[idx]
        if not line.strip():
            raw_lines.append(line[block_indent:] if block_indent is not None and len(line) > block_indent else "")
            idx += 1
            continue
        ind = _indent_of(line)
        if ind <= parent_indent:
            break
        if block_indent is None:
            block_indent = ind
        raw_lines.append(line[block_indent:] if len(line) >= block_indent else "")
        idx += 1

    if not keep:
        while raw_lines and raw_lines[-1] == "":
            raw_lines.pop()

    if not raw_lines:
        return "", idx
    text = "\n".join(raw_lines)
    return (text + "\n" if keep else text), idx


def _parse_nested_block(nested_lines: list[str], key: str) -> Any:
    if not nested_lines:
        return [] if key in {"ownership_history", "files_touched"} else {}
    if _strip_inline_comment(nested_lines[0]).strip().startswith("-"):
        items: list[Any] = []
        cur_map: dict[str, Any] | None = None
        item_indent = _indent_of(nested_lines[0])
        for nline in nested_lines:
            clean = _strip_inline_comment(nline)
            stripped = clean.strip()
            if not stripped:
                continue
            if _indent_of(clean) == item_indent and stripped.startswith("-"):
                if cur_map is not None:
                    items.append(cur_map)
                    cur_map = None
                after = stripped[1:].strip()
                if not after:
                    cur_map = {}
                else:
                    sub_kv = _split_kv(after)
                    if sub_kv is not None:
                        cur_map = {sub_kv[0]: _parse_scalar(sub_kv[1])}
                    else:
                        items.append(_parse_scalar(after))
            elif cur_map is not None:
                sub_kv = _split_kv(stripped)
                if sub_kv is not None:
                    cur_map[sub_kv[0]] = _parse_scalar(sub_kv[1])
        if cur_map is not None:
            items.append(cur_map)
        return items

    sub_map: dict[str, Any] = {}
    for nline in nested_lines:
        clean = _strip_inline_comment(nline).strip()
        if clean:
            sub_kv = _split_kv(clean)
            if sub_kv is not None:
                sub_map[sub_kv[0]] = _parse_scalar(sub_kv[1])
    return sub_map


def loads_issue_yaml(text: str) -> dict[str, Any]:
    """Parse a Munchkin YAML document into a Python dict."""
    lines = _split_lines_strict(text)
    data: dict[str, Any] = {}
    idx = 0
    n = len(lines)

    while idx < n:
        raw_line = lines[idx]
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            idx += 1
            continue
        line = _strip_inline_comment(raw_line)
        stripped = line.strip()
        if not stripped:
            idx += 1
            continue

        indent = _indent_of(line)
        kv = _split_kv(stripped)
        if kv is None:
            idx += 1
            continue

        key, rest = kv
        if key[:1] in "'\"":
            key = str(_parse_scalar(key))

        if _BLOCK_HDR_RE.fullmatch(rest):
            data[key], idx = _read_block_scalar(lines, idx + 1, indent, rest)
            continue

        if rest != "":
            data[key] = _parse_scalar(rest)
            idx += 1
            continue

        idx += 1
        nested_lines: list[str] = []
        while idx < n:
            nxt = lines[idx]
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                idx += 1
                continue
            if _indent_of(nxt) <= indent:
                break
            nested_lines.append(nxt)
            idx += 1
        data[key] = _parse_nested_block(nested_lines, key)

    return data


def _format_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    text = str(val)
    if (
        not text
        or text[0].isspace()
        or text[-1].isspace()
        or text.lower() in _BOOL_NULL_WORDS
        or _NUM_RE.fullmatch(text) is not None
        or _NEEDS_QUOTE_RE.search(text) is not None
    ):
        return f'"{_escape_double(text)}"'
    return text


def dumps_issue_yaml(data: dict[str, Any]) -> str:
    """Serialize a Munchkin issue dict into clean, canonical human-facing YAML."""
    lines: list[str] = []
    keys = [k for k in CANONICAL_KEY_ORDER if k in data] + [k for k in data if k not in _CANONICAL_KEY_SET]
    for key in keys:
        val = data[key]
        if key == "assignee" and val is None:
            continue
        if key in BLOCK_SCALAR_KEYS:
            text = ("" if val is None else str(val)).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
            if not text:
                lines.extend((f"{key}: |", "  "))
            else:
                split_lines = text.split("\n")
                first = next((ln for ln in split_lines if ln != ""), "")
                lines.append(f"{key}: {'|2' if first[:1].isspace() else '|'}")
                lines.extend(f"  {ln}" if ln != "" else "" for ln in split_lines)
        elif isinstance(val, dict):
            if not val:
                lines.append(f"{key}: {{}}")
            else:
                lines.append(f"{key}:")
                lines.extend(f"  {sk}: {_format_scalar(sv)}" for sk, sv in val.items())
        elif isinstance(val, list):
            if not val:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in val:
                    if isinstance(item, dict):
                        kvs = list(item.items())
                        if not kvs:
                            lines.append("  - {}")
                        else:
                            lines.append(f"  - {kvs[0][0]}: {_format_scalar(kvs[0][1])}")
                            lines.extend(f"    {rk}: {_format_scalar(rv)}" for rk, rv in kvs[1:])
                    else:
                        lines.append(f"  - {_format_scalar(item)}")
        else:
            lines.append(f"{key}: {_format_scalar(val)}")
    return "\n".join(lines) + "\n"


def loads_intent_yaml(text: str) -> dict[str, Any]:
    """Parse `.munchkin/intent.yaml` into `{next_intent_id, entries}`."""
    lines = _split_lines_strict(text)
    next_id: int | None = None
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    item_indent: int | None = None
    idx = 0
    n = len(lines)

    while idx < n:
        raw_line = lines[idx]
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            idx += 1
            continue
        line = _strip_inline_comment(raw_line)
        stripped = line.strip()
        if not stripped:
            idx += 1
            continue
        indent = _indent_of(line)

        if indent == 0:
            if cur is not None:
                entries.append(cur)
                cur = None
            kv = _split_kv(stripped)
            if kv is not None:
                k, rest = kv
                if k == "next_intent_id" and rest:
                    parsed = _parse_scalar(rest)
                    if isinstance(parsed, int) and not isinstance(parsed, bool):
                        next_id = parsed
                elif k == "entries":
                    if rest == "[]":
                        entries = []
            idx += 1
            continue

        if stripped.startswith("-") and (item_indent is None or indent <= item_indent):
            if cur is not None:
                entries.append(cur)
            item_indent = indent
            cur = {}
            after = stripped[1:].strip()
            if after:
                sub_kv = _split_kv(after)
                if sub_kv is not None:
                    sk, srest = sub_kv
                    cur[sk] = _parse_scalar(srest) if srest != "" else ""
            idx += 1
            continue

        if cur is not None:
            kv = _split_kv(stripped)
            if kv is not None:
                sk, srest = kv
                if _BLOCK_HDR_RE.fullmatch(srest):
                    cur[sk], idx = _read_block_scalar(lines, idx + 1, indent, srest)
                    continue
                cur[sk] = _parse_scalar(srest) if srest != "" else ""
        idx += 1

    if cur is not None:
        entries.append(cur)

    norm_entries: list[dict[str, Any]] = []
    max_id = 0
    for item in entries:
        raw_eid = item.get("id")
        if not isinstance(raw_eid, int) or isinstance(raw_eid, bool):
            continue
        max_id = max(max_id, raw_eid)
        norm_entries.append({
            "id": raw_eid,
            "topic": str(item.get("topic") or "general"),
            "statement": "" if item.get("statement") is None else str(item.get("statement")),
            "source_convo": str(item.get("source_convo") or ""),
            "updated_at": str(item.get("updated_at") or ""),
        })
    norm_entries.sort(key=lambda e: e["id"])
    resolved_next = max(next_id or 1, max_id + 1)
    return {"next_intent_id": resolved_next, "entries": norm_entries}


def dumps_intent_yaml(data: dict[str, Any]) -> str:
    """Serialize `.munchkin/intent.yaml` deterministically."""
    entries = sorted(
        (dict(e) for e in (data.get("entries") or []) if isinstance(e, dict) and isinstance(e.get("id"), int) and not isinstance(e.get("id"), bool)),
        key=lambda e: int(e["id"]),
    )
    max_id = max((int(e["id"]) for e in entries), default=0)
    next_id = max(int(data.get("next_intent_id") or 1), max_id + 1)

    lines = [f"next_intent_id: {next_id}"]
    if not entries:
        lines.append("entries: []")
        return "\n".join(lines) + "\n"

    lines.append("entries:")
    for e in entries:
        lines.append(f"  - id: {int(e['id'])}")
        lines.append(f"    topic: {_format_scalar(str(e.get('topic') or 'general'))}")
        stmt = ("" if e.get("statement") is None else str(e.get("statement"))).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        if not stmt:
            lines.append("    statement: |")
            lines.append("      ")
        else:
            split_lines = stmt.split("\n")
            first = next((ln for ln in split_lines if ln != ""), "")
            lines.append(f"    statement: {'|2' if first[:1].isspace() else '|'}")
            lines.extend(f"      {ln}" if ln != "" else "" for ln in split_lines)
        lines.append(f"    source_convo: {_format_scalar(str(e.get('source_convo') or ''))}")
        lines.append(f"    updated_at: {_format_scalar(str(e.get('updated_at') or ''))}")
    return "\n".join(lines) + "\n"
