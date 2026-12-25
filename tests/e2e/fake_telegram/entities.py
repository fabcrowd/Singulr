"""Parse message formatting the way the Bot API would, or refuse it.

Returns the plain text plus MessageEntity dicts (offsets in UTF-16 code units).
"""

from __future__ import annotations

import html
import re

from fake_telegram.rules import Refusal

Parsed = tuple[str, list[dict]]

_HTML_TAGS = {
    "b": "bold", "strong": "bold", "i": "italic", "em": "italic", "u": "underline",
    "ins": "underline", "s": "strikethrough", "strike": "strikethrough",
    "del": "strikethrough", "span": "spoiler", "tg-spoiler": "spoiler", "a": "text_link",
    "code": "code", "pre": "pre", "blockquote": "blockquote", "tg-emoji": "custom_emoji",
    "tg-time": "date_time",
}
_V2_RESERVED = set("_*[]()~`>#+-=|{}.!")


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _entity(kind: str, before: str, inner: str, **extra) -> dict:
    return {"type": kind, "offset": utf16_len(before), "length": utf16_len(inner), **extra}


def _legacy_markdown(text: str) -> Parsed:
    out = ""
    entities: list[dict] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and i + 1 < len(text) and text[i + 1] in "_*`[":
            out += text[i + 1]
            i += 2
            continue
        if char not in "_*`[":
            out += char
            i += 1
            continue
        marker = "```" if text.startswith("```", i) else char
        closer = "]" if char == "[" else marker
        end = text.find(closer, i + len(marker))
        if end < 0:
            offset = len(text[:i].encode("utf-8"))
            raise Refusal(
                "parse.markdown",
                f"Can't find end of the entity starting at byte offset {offset}",
            )
        inner = text[i + len(marker) : end]
        i = end + len(closer)
        extra = {}
        kind = {"_": "italic", "*": "bold", "`": "code", "```": "pre", "[": "text_link"}[marker]
        if marker == "[":
            url_end = text.find(")", i + 1) if text.startswith("(", i) else -1
            if url_end < 0:
                out += f"[{inner}]"
                continue
            extra = {"url": text[i + 1 : url_end]}
            i = url_end + 1
        if inner:
            entities.append(_entity(kind, out, inner, **extra))
        out += inner
    return out, entities


def _markdown_v2(text: str) -> Parsed:
    """Refuses unbalanced or unescaped reserved characters; does not build entities."""
    open_markers: list[str] = []
    out = ""
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and i + 1 < len(text):
            out += text[i + 1]
            i += 2
            continue
        if char in "_*~|`":
            marker = next(m for m in ("```", "__", "||", char) if text.startswith(m, i))
            if marker in open_markers:
                open_markers.remove(marker)
            else:
                open_markers.append(marker)
            i += len(marker)
            continue
        if char == "[":
            match = re.match(r"\[((?:\\.|[^\]\\])*)\]\(((?:\\.|[^)\\])*)\)", text[i:])
            if not match:
                raise Refusal("parse.markdown_v2", "'[' does not start a link")
            out += match.group(1)
            i += match.end()
            continue
        if char in _V2_RESERVED and not (char == ">" and (i == 0 or text[i - 1] == "\n")):
            raise Refusal("parse.markdown_v2", f"Character '{char}' is reserved")
        out += char
        i += 1
    if open_markers:
        raise Refusal("parse.markdown_v2", f"Can't find end of '{open_markers[-1]}'")
    return out, []


def _html(text: str) -> Parsed:
    out = ""
    entities: list[dict] = []
    stack: list[tuple[str, int, dict]] = []
    for token in re.split(r"(<[^<>]*>|<)", text):
        if not token.startswith("<"):
            out += html.unescape(token)
            continue
        match = re.fullmatch(r"<(/?)([a-z-]+)([^<>]*)>", token)
        if not match or match.group(2) not in _HTML_TAGS:
            raise Refusal("parse.html", f"Unsupported start tag {token!r}")
        closing, tag, attributes = match.groups()
        if not closing:
            href = re.search(r'href="([^"]*)"', attributes)
            stack.append((tag, len(out), {"url": html.unescape(href.group(1))} if href else {}))
            continue
        if not stack or stack[-1][0] != tag:
            raise Refusal("parse.html", f"Unmatched end tag </{tag}>")
        _, start, extra = stack.pop()
        if out[start:]:
            entities.append(_entity(_HTML_TAGS[tag], out[:start], out[start:], **extra))
    if stack:
        raise Refusal("parse.html", f"Can't find end tag for <{stack[-1][0]}>")
    return out, entities


def parse(text: str, parse_mode: str | None) -> Parsed:
    if not parse_mode:
        return text, []
    parsers = {"markdown": _legacy_markdown, "markdownv2": _markdown_v2, "html": _html}
    parser = parsers.get(parse_mode.lower())
    if parser is None:
        raise Refusal("parse.unknown_mode", parse_mode)
    return parser(text)
