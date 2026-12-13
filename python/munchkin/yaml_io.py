"""Pure-stdlib YAML parser/serializer and atomic file helpers for Munchkin."""

from __future__ import annotations

import os
import re
import tempfile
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

BLOCK_SCALAR_KEYS = {
    "issue_summary",
    "proposed_fix",
    "staging",
    "staging_comments",
}


def atomic_write_text(path: Path | str, content: str) -> None:
    """Write text atomically via sibling temp file, fsync, and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.tmp.",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def slugify(text: str, max_len: int = 48) -> str:
    """Return a clean lowercase hyphenated slug for issue filenames."""
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "issue"


def _strip_inline_comment(line: str) -> str:
    """Remove trailing `# ...` comments outside single/double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    """Split text on separator ignoring nested brackets and quotes."""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in text:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            cur.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
                cur.append(ch)
            elif ch in "]}":
                depth = max(0, depth - 1)
                cur.append(ch)
            elif ch == sep and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_kv(text: str) -> tuple[str, str] | None:
    """Split `key: value` outside quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(text) or text[idx + 1].isspace():
                return text[:idx].strip(), text[idx + 1 :].strip()
    return None


def _unescape_double_quoted(inner: str) -> str:
    """Decode standard YAML double-quoted escapes without corrupting UTF-8."""
    escapes = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "\\": "\\",
        '"': '"',
        "0": "\0",
        "/": "/",
    }
    return re.sub(r'\\(["\\nrt0/])', lambda m: escapes[m.group(1)], inner)


def _parse_scalar(raw: str) -> Any:
    """Parse a YAML scalar, inline list, or inline map."""
    val = raw.strip()
    if val == "" or val in {"null", "Null", "NULL", "~"}:
        return None
    if val in {"true", "True", "TRUE"}:
        return True
    if val in {"false", "False", "FALSE"}:
        return False
    if val.startswith('"') and val.endswith('"') and len(val) >= 2:
        return _unescape_double_quoted(val[1:-1])
    if val.startswith("'") and val.endswith("'") and len(val) >= 2:
        return val[1:-1].replace("''", "'")
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in _split_top_level(inner)]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for pair in _split_top_level(inner):
            kv = _split_kv(pair)
            if kv is None:
                continue
            k, v = kv
            out[str(_parse_scalar(k) if k[:1] in "'\"" else k)] = _parse_scalar(v)
        return out
    if re.fullmatch(r"-?[0-9]+", val):
        return int(val)
    return val


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _read_block_scalar(lines: list[str], start_idx: int, parent_indent: int, header: str) -> tuple[str, int]:
    """Read a `|`, `|-`, `|+` (with optional indent digit like `|2`) literal block scalar."""
    chomp = "clip"
    if "-" in header:
        chomp = "strip"
    elif "+" in header:
        chomp = "keep"

    m_ind = re.search(r"([1-9][0-9]*)", header)
    block_indent: int | None = (parent_indent + int(m_ind.group(1))) if m_ind else None
    raw_lines: list[str] = []
    idx = start_idx

    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if stripped == "":
            if block_indent is not None and len(line) > block_indent:
                raw_lines.append(line[block_indent:])
            else:
                raw_lines.append("")
            idx += 1
            continue
        ind = _indent_of(line)
        if ind <= parent_indent:
            break
        if block_indent is None:
            block_indent = ind
        raw_lines.append(line[block_indent:] if len(line) >= block_indent else "")
        idx += 1

    # Strip trailing blank lines belonging to inter-key spacing unless keep (`|+`)
    if chomp in {"clip", "strip"}:
        while raw_lines and raw_lines[-1] == "":
            raw_lines.pop()

    if not raw_lines:
        return "", idx

    text = "\n".join(raw_lines)
    if chomp == "keep":
        return text + "\n", idx
    if chomp == "strip":
        return text, idx
    # For clean round-tripping in Munchkin, return the body without forcing extra trailing newline
    return text, idx


def loads_issue_yaml(text: str) -> dict[str, Any]:
    """Parse a Munchkin YAML document into a Python dict."""
    lines = text.splitlines()
    data: dict[str, Any] = {}
    idx = 0

    while idx < len(lines):
        raw_line = lines[idx]
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            idx += 1
            continue

        line = _strip_inline_comment(raw_line)
        if not line.strip():
            idx += 1
            continue

        indent = _indent_of(line)
        kv = _split_kv(line.strip())
        if kv is None:
            idx += 1
            continue

        key, rest = kv
        if key[:1] in "'\"":
            key = str(_parse_scalar(key))

        # Block scalar (`|`, `|-`, `|+`, `|2`, etc.)
        if re.fullmatch(r"\|(?:[1-9][0-9]*)?[-+]?|\|[-+]?(?:[1-9][0-9]*)?", rest):
            val, idx = _read_block_scalar(lines, idx + 1, indent, rest)
            data[key] = val
            continue

        # Inline scalar/list/map value
        if rest != "":
            data[key] = _parse_scalar(rest)
            idx += 1
            continue

        # Nested block (list or dict)
        idx += 1
        nested_lines: list[str] = []
        child_indent: int | None = None
        while idx < len(lines):
            nxt = lines[idx]
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                idx += 1
                continue
            nxt_ind = _indent_of(nxt)
            if nxt_ind <= indent:
                break
            if child_indent is None:
                child_indent = nxt_ind
            nested_lines.append(nxt)
            idx += 1

        if not nested_lines:
            data[key] = [] if key in {"ownership_history", "files_touched"} else {}
            continue

        first_clean = _strip_inline_comment(nested_lines[0]).strip()
        if first_clean.startswith("-"):
            items: list[Any] = []
            cur_map: dict[str, Any] | None = None
            item_indent = _indent_of(nested_lines[0])
            for nline in nested_lines:
                clean = _strip_inline_comment(nline)
                if not clean.strip():
                    continue
                n_ind = _indent_of(clean)
                stripped = clean.strip()
                if n_ind == item_indent and stripped.startswith("-"):
                    if cur_map is not None:
                        items.append(cur_map)
                        cur_map = None
                    after_dash = stripped[1:].strip()
                    if not after_dash:
                        cur_map = {}
                    else:
                        sub_kv = _split_kv(after_dash)
                        if sub_kv is not None:
                            sk, sv = sub_kv
                            cur_map = {sk: _parse_scalar(sv)}
                        else:
                            items.append(_parse_scalar(after_dash))
                elif cur_map is not None:
                    sub_kv = _split_kv(stripped)
                    if sub_kv is not None:
                        sk, sv = sub_kv
                        cur_map[sk] = _parse_scalar(sv)
            if cur_map is not None:
                items.append(cur_map)
            data[key] = items
        else:
            sub_map: dict[str, Any] = {}
            for nline in nested_lines:
                clean = _strip_inline_comment(nline).strip()
                if not clean:
                    continue
                sub_kv = _split_kv(clean)
                if sub_kv is not None:
                    sk, sv = sub_kv
                    sub_map[sk] = _parse_scalar(sv)
            data[key] = sub_map

    return data


def _format_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    text = str(val)
    needs_quotes = (
        text == ""
        or text[0].isspace()
        or text[-1].isspace()
        or text.lower() in {"true", "false", "null", "yes", "no", "~"}
        or re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", text) is not None
        or any(ch in text for ch in (":", "#", "{", "}", "[", "]", "\n", "\r", "\t", '"', "\\"))
        or text.startswith(("-", "*", "&", "!", "|", ">", "%", "@", "`"))
    )
    if not needs_quotes:
        return text
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _format_block(key: str, val: str) -> list[str]:
    text = (val or "").rstrip("\n")
    if not text:
        return [f"{key}: |", "  "]
    split_lines = text.split("\n")
    first_nonempty = next((ln for ln in split_lines if ln != ""), "")
    header = "|2" if first_nonempty[:1].isspace() else "|"
    out = [f"{key}: {header}"]
    for line in split_lines:
        out.append(f"  {line}" if line != "" else "")
    return out


def dumps_issue_yaml(data: dict[str, Any]) -> str:
    """Serialize a Munchkin issue dict into clean, canonical human-facing YAML."""
    lines: list[str] = []
    ordered_keys = [k for k in CANONICAL_KEY_ORDER if k in data]
    extra_keys = [k for k in data.keys() if k not in CANONICAL_KEY_ORDER]

    for key in ordered_keys + extra_keys:
        val = data[key]
        if key == "assignee" and val is None:
            continue
        if key in BLOCK_SCALAR_KEYS:
            lines.extend(_format_block(key, "" if val is None else str(val)))
        elif isinstance(val, dict):
            if not val:
                lines.append(f"{key}: {{}}")
            else:
                lines.append(f"{key}:")
                for sub_k, sub_v in val.items():
                    lines.append(f"  {sub_k}: {_format_scalar(sub_v)}")
        elif isinstance(val, list):
            if not val:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in val:
                    if isinstance(item, dict):
                        items_kv = list(item.items())
                        if not items_kv:
                            lines.append("  - {}")
                        else:
                            first_k, first_v = items_kv[0]
                            lines.append(f"  - {first_k}: {_format_scalar(first_v)}")
                            for rest_k, rest_v in items_kv[1:]:
                                lines.append(f"    {rest_k}: {_format_scalar(rest_v)}")
                    else:
                        lines.append(f"  - {_format_scalar(item)}")
        else:
            lines.append(f"{key}: {_format_scalar(val)}")

    return "\n".join(lines) + "\n"
