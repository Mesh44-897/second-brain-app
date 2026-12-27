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
        self.in_cell = False
        self.cell_parts: list[str] = []
        self.row_cells: list[str] = []
        self.table_depth = 0

    def _append(self, text: str) -> None:
        if not text:
            return
        self.parts.append(text)
        if text.strip():
            self.line_has_text = True

    def _cell_space(self) -> None:
        if not self.in_cell:
            return
        joined = "".join(self.cell_parts)
        if joined and not joined.endswith((" ", "\n", "\t")):
            self.cell_parts.append(" ")

    def _finish_cell(self) -> None:
        if not self.in_cell:
            return
        cell_text = re.sub(r"\s+", " ", "".join(self.cell_parts)).strip()
        self.row_cells.append(cell_text)
        self.cell_parts = []
        self.in_cell = False

    def _finish_row(self) -> None:
        if not self.in_row:
            return
        if self.in_cell:
            self._finish_cell()
        if self.row_cells and any(cell for cell in self.row_cells):
            self._append(" | ".join(self.row_cells) + " |")
        self.in_row = False
        self.row_cells = []
        self._newline()

    def _newline(self) -> None:
        if not self.parts:
            return
        if "".join(self.parts[-3:]).endswith("\n"):
            return
        self.parts.append("\n")
        self.line_has_text = False

    def _checklist_marker(self, attr_map: dict[str, str]) -> str | None:
        classes = attr_map.get("class", "").lower()
        if (
            "checked" in classes
            or attr_map.get("data-checked", "").lower() == "true"
            or "done" in classes
        ):
            return "[x] "
        if (
            "checkbox" in classes
            or "checklist" in classes
            or "todo" in classes
            or attr_map.get("data-checked", "").lower() == "false"
        ):
            return "[ ] "
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {name.lower(): (value or "") for name, value in attrs}
        if tag in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return

        if self.in_cell:
            if tag in ("td", "th"):
                self._finish_cell()
                self.in_cell = True
                self.cell_parts = []
            elif tag == "br":
                self._cell_space()
            elif tag == "li":
                self._cell_space()
                self.cell_parts.append(self._checklist_marker(attr_map) or "- ")
            elif tag == "input" and attr_map.get("type", "").lower() == "checkbox":
                marker = "[x] " if "checked" in attr_map else "[ ] "
                self.cell_parts.append(marker)
            elif tag in BLOCK_TAGS or tag in HEADING_TAGS or tag in ("tr", "table"):
                self._cell_space()
            return

        if tag == "table":
            self._newline()
            self.table_depth += 1
        elif tag == "tr" and self.table_depth:
            self._newline()
            self.in_row = True
            self.row_cells = []
        elif tag in ("td", "th") and self.in_row:
            self.in_cell = True
            self.cell_parts = []
        elif tag in HEADING_TAGS:
            self._newline()
            self._append("#" * HEADING_TAGS[tag] + " ")
        elif tag in ("p", "div"):
            self._newline()
        elif tag == "br":
            self.parts.append("\n")
            self.line_has_text = False
        elif tag in ("ul", "ol", "pre", "blockquote"):
            self._newline()
        elif tag == "li":
            self._newline()
            marker = self._checklist_marker(attr_map)
            self._append(marker or "- ")
        elif tag == "input" and attr_map.get("type", "").lower() == "checkbox":
            marker = "[x] " if "checked" in attr_map else "[ ] "
            joined = "".join(self.parts)
            if joined.endswith("- "):
                self.parts = [joined[:-2], marker]
                self.line_has_text = True
            else:
                self._append(marker)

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

        if self.in_cell:
            if tag in ("td", "th"):
                self._finish_cell()
            elif tag in BLOCK_TAGS or tag in HEADING_TAGS or tag in ("li", "tr", "table"):
                self._cell_space()
            return

        if tag == "tr" and self.in_row:
            self._finish_row()
        elif tag == "table" and self.table_depth:
            if self.in_row:
                self._finish_row()
            self.table_depth -= 1
            self._newline()
        elif tag in HEADING_TAGS or tag in BLOCK_TAGS:
            self._newline()
        elif tag == "li":
            self._newline()

    def handle_data(self, data: str) -> None:
        if self.skip_depth or not data:
            return
        cleaned = data.replace("\xa0", " ")
        if self.in_cell:
            self.cell_parts.append(cleaned)
        else:
            self._append(cleaned)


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
