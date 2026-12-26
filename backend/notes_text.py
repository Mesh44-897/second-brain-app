"""Convert Apple Notes HTML bodies into searchable plain text.

Preserves headings, list/checklist markers, and table cell boundaries while
discarding scripts, styles, inline base64 image data, and formatting noise.
"""

from __future__ import annotations

from html.parser import HTMLParser
import re

SKIP_TAGS = {"script", "style", "head"}
BLOCK_TAGS = {
    "p",
    "div",
    "section",
    "article",
    "header",
    "footer",
    "main",
    "aside",
    "figure",
    "figcaption",
    "blockquote",
    "pre",
    "table",
    "ul",
    "ol",
}
HEADING_TAGS = {f"h{level}": level for level in range(1, 7)}


class _NotesHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0
        self.line_has_text = False
        self.in_row = False
        self.in_li = False

    def _append(self, text: str) -> None:
        if not text:
            return
        self.parts.append(text)
        if text.strip():
            self.line_has_text = True

    def _newline(self) -> None:
        if not self.parts:
            return
        if "".join(self.parts[-3:]).endswith("\n"):
            return
        self.parts.append("\n")
        self.line_has_text = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {name.lower(): (value or "") for name, value in attrs}
        if tag in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in HEADING_TAGS:
            self._newline()
            self._append("#" * HEADING_TAGS[tag] + " ")
        elif tag in ("p", "div"):
            self._newline()
        elif tag == "br":
            self.parts.append("\n")
            self.line_has_text = False
        elif tag in ("ul", "ol", "table", "pre", "blockquote"):
            self._newline()
        elif tag == "li":
            self._newline()
            self.in_li = True
            classes = attr_map.get("class", "").lower()
            if (
                "checked" in classes
                or attr_map.get("data-checked", "").lower() == "true"
                or "done" in classes
            ):
                self._append("[x] ")
            elif (
                "checkbox" in classes
                or "checklist" in classes
                or "todo" in classes
                or attr_map.get("data-checked", "").lower() == "false"
            ):
                self._append("[ ] ")
            else:
                self._append("- ")
        elif tag == "input" and attr_map.get("type", "").lower() == "checkbox":
            marker = "[x] " if "checked" in attr_map else "[ ] "
            joined = "".join(self.parts)
            if joined.endswith("- "):
                # Replace the default list bullet with a checklist marker.
                self.parts = [joined[:-2], marker]
                self.line_has_text = True
            else:
                self._append(marker)
        elif tag == "tr":
            self._newline()
            self.in_row = True
        elif tag in ("td", "th"):
            if self.line_has_text:
                self._append(" | ")
        elif tag == "blockquote":
            self._append("> ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in SKIP_TAGS:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag in HEADING_TAGS or tag in BLOCK_TAGS or tag == "tr":
            if tag == "tr" and self.in_row:
                if self.line_has_text:
                    self._append(" |")
                self.in_row = False
            self._newline()
        elif tag == "li":
            self.in_li = False
            self._newline()
        elif tag in ("td", "th"):
            self.line_has_text = True

    def handle_data(self, data: str) -> None:
        if self.skip_depth or not data:
            return
        self._append(data.replace("\xa0", " "))


def html_to_text(html_body: str) -> str:
    """Extract readable, searchable text from an Apple Notes HTML body."""
    if not html_body or not html_body.strip():
        return ""
    parser = _NotesHTMLParser()
    try:
        parser.feed(html_body)
        parser.close()
    except Exception:
        # Fall back to stripping tags if Notes emits malformed markup.
        fallback = re.sub(r"<[^>]+>", " ", html_body)
        return _normalize_text(fallback)

    text = _normalize_text("".join(parser.parts))
    text = (
        text.replace("\u2611", "[x]")
        .replace("\u2610", "[ ]")
        .replace("\u2705", "[x]")
    )
    return text


def note_body_text(title: str, content: str) -> str:
    """Return the editable body text without a duplicated leading note title."""
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    clean_title = (title or "").strip()
    if lines and clean_title:
        first_line = lines[0].strip()
        if first_line in (f"# {clean_title}", clean_title):
            lines = lines[1:]
            while lines and not lines[0].strip():
                lines.pop(0)
    return "\n".join(lines).strip("\n")


def _normalize_text(raw: str) -> str:
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw_line in text.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw_line).strip()
        # Collapse table rows that only contain separators after trimming.
        line = re.sub(r"\s*\|\s*$", " |", line) if "|" in line else line
        if line:
            lines.append(line)
        elif lines and lines[-1] != "":
            lines.append("")
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def excerpt(text: str, max_chars: int = 220) -> str:
    """Return a compact single-line excerpt for recent lists."""
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)].rstrip() + "..."
