"""Pretty-formatting helpers for the jPOS log detail view.

A jPOS transaction entry is mostly human-indented text, but it dumps large
payloads onto a *single line*: the embedded UPI XML response can be hundreds of
KB on one line, and request/response context often contains JSON objects. The
``format_entry`` function below reflows those dense payloads so they can be read,
while leaving the already-readable structural lines untouched.

This is intentionally tolerant/heuristic — the entry as a whole is NOT
well-formed XML (it mixes HTTP headers, ``key: value`` lines, CDATA and Java
``toString`` output), so we never try to parse the whole thing.
"""

import json
import re

# A line is treated as a dense XML payload if it carries adjacent tags (``><``),
# which never happens in the pretty-printed structural lines.
_DENSE_XML = re.compile(r'>\s*<')
_XML_START = re.compile(r'<\?xml|<[A-Za-z]')
_INDENT_UNIT = "  "

# Reasonable safety cap so a pathological line can't explode memory.
_MAX_XML_BYTES = 4_000_000


def _split_leading_indent(line: str) -> tuple[int, str]:
    stripped = line.lstrip(" ")
    return len(line) - len(stripped), stripped


def pretty_xml(xml: str, base_indent: int = 0) -> list[str]:
    """Reindent a run of XML into one element per line.

    Tolerant of malformed fragments — it only uses the angle brackets to decide
    nesting, so partial/embedded XML still reflows sensibly.
    """
    # Put every tag boundary on its own line, then indent by depth.
    normalized = _DENSE_XML.sub(">\n<", xml)
    lines: list[str] = []
    depth = base_indent
    for piece in normalized.split("\n"):
        piece = piece.strip()
        if not piece:
            continue
        is_close = piece.startswith("</")
        is_decl = piece.startswith("<?") or piece.startswith("<!")
        # Opening tag that also closes on the same line (e.g. <a>text</a>) or a
        # self-closing tag does not change depth.
        opens = (
            piece.startswith("<")
            and not is_close
            and not is_decl
            and not piece.endswith("/>")
            and "</" not in piece
        )
        if is_close:
            depth = max(depth - 1, 0)
        lines.append(_INDENT_UNIT * depth + piece)
        if opens:
            depth += 1
    return lines


def _try_pretty_json(text: str):
    """If ``text`` begins (after optional prefix) with a JSON object/array that
    parses, return (prefix, pretty_lines). Otherwise return None.
    """
    brace = min(
        (i for i in (text.find("{"), text.find("[")) if i != -1),
        default=-1,
    )
    if brace == -1:
        return None
    # Only treat it as JSON if it actually looks like JSON (quoted keys), not a
    # Java map toString such as {x-real-ip=..., host=...}.
    if not re.match(r'[\{\[]\s*["\[{\]]', text[brace:]):
        return None
    decoder = json.JSONDecoder()
    try:
        obj, end = decoder.raw_decode(text[brace:])
    except ValueError:
        return None
    if not isinstance(obj, (dict, list)) or end < 4:
        return None
    prefix = text[:brace].rstrip()
    pretty = json.dumps(obj, indent=2, ensure_ascii=False)
    return prefix, pretty.splitlines()


def format_entry(body: str) -> str:
    """Return a more readable version of a raw jPOS log entry body."""
    out: list[str] = []
    for raw_line in body.splitlines():
        indent, content = _split_leading_indent(raw_line)
        if not content:
            out.append("")
            continue

        pad = " " * indent
        base_depth = indent // 2

        # 1) Embedded JSON object/array.
        if "{" in content or "[" in content:
            res = _try_pretty_json(content)
            if res is not None:
                prefix, json_lines = res
                if prefix:
                    out.append(pad + prefix)
                out.extend(pad + jl for jl in json_lines)
                continue

        # 2) Dense single-line XML payload (optionally with a text prefix such as
        #    "...body=<?xml ...>").
        if _DENSE_XML.search(content) and len(content) <= _MAX_XML_BYTES:
            m = _XML_START.search(content)
            if m:
                prefix = content[: m.start()].rstrip()
                xml_part = content[m.start():]
                # Drop a single trailing '}' left over from wrappers like
                # Response{...body=<?xml...>}.
                trailer = ""
                if xml_part.endswith("}") and xml_part.count("{") < xml_part.count("}"):
                    xml_part, trailer = xml_part[:-1], "}"
                if prefix:
                    out.append(pad + prefix)
                out.extend(pretty_xml(xml_part, base_indent=base_depth + (1 if prefix else 0)))
                if trailer:
                    out.append(pad + trailer)
                continue

        # 3) Leave already-readable structural lines as-is.
        out.append(raw_line)

    return "\n".join(out)
