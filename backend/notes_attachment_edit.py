"""Attachment-safe text editing helpers for Apple Notes.

The browser only receives editable plain-text segments and attachment labels.
Inline attachment markup (including base64 image/PDF data) stays server-side
and is preserved byte-for-byte when text segments around it change.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import html
import json
import re
from typing import Any

from backend.notes_text import html_to_text

_ATTACHMENT_RE = re.compile(
    r"<object\b[^>]*>.*?</object\s*>|<img\b[^>]*>|<embed\b[^>]*>",
    re.IGNORECASE | re.DOTALL,
)
_HEADING_RE = re.compile(
    r"<h([1-6])\b[^>]*>.*?</h\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_BLOCK_TAG_RE = re.compile(
    r"<(?:div|p|h[1-6]|li|ul|ol|table|tr|td|th|blockquote|pre|section|article)\b",
    re.IGNORECASE,
)
_ATTR_RE = re.compile(
    r"\b(?:src|data)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
    re.IGNORECASE,
)
_DATA_URL_RE = re.compile(
    r"^data:[^;,\s]+(?:;[^,\s]+)*;base64,[A-Za-z0-9+/=]+$",
    re.IGNORECASE,
)


class AttachmentEditError(ValueError):
    """Raised when a note body cannot be edited without risking attachments."""


@dataclass
class ParsedAttachmentBody:
    pieces: list[dict[str, Any]]
    segments: list[dict[str, Any]]
    attachment_raws: list[str]


def _attachment_kind(raw_tag: str, metadata: dict[str, Any] | None = None) -> str:
    lowered = raw_tag.lower()
    name = str((metadata or {}).get("name") or "").lower()
    if "<img" in lowered:
        return "image"
    if "application/pdf" in lowered or name.endswith(".pdf"):
        return "pdf"
    return "attachment"


def _attachment_label(kind: str, name: str) -> str:
    noun = {"image": "Image", "pdf": "PDF"}.get(kind, "Attachment")
    return f"[{noun}: {name}]" if name else f"[{noun}]"


def _attachment_markup_embeds_payload(raw_tag: str) -> bool:
    """Return True only when attachment markup carries real embedded bytes.

    macOS Notes AppleScript often serializes attachments without their payload
    (for example an omitted ``<img>`` or ``data:image/png;base64,(null)``).
    Replacing a body with such markup can change or destroy the attachment, so
    those notes must stay read-only.
    """
    tag = raw_tag.lstrip().lower()
    if tag.startswith("<object"):
        preferred = re.search(
            r"\bdata\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
            raw_tag,
            re.IGNORECASE,
        )
        attrs = [preferred] if preferred else list(_ATTR_RE.finditer(raw_tag))
    else:
        preferred = re.search(
            r"\bsrc\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
            raw_tag,
            re.IGNORECASE,
        )
        attrs = [preferred] if preferred else list(_ATTR_RE.finditer(raw_tag))
    for match in attrs:
        if match is None:
            continue
        value = next(
            (group for group in match.groups() if group is not None),
            "",
        )
        value = html.unescape(value).strip()
        if not value or "(null)" in value.lower():
            continue
        if value.lower().startswith("cid:"):
            continue
        if _DATA_URL_RE.match(re.sub(r"\s+", "", value)):
            return True
    return False


def _find_title_span(raw_html: str, title: str, first_attachment: int | None) -> tuple[int, int] | None:
    clean_title = (title or "").strip()
    if not clean_title:
        return None
    for match in _HEADING_RE.finditer(raw_html):
        if first_attachment is not None and match.start() >= first_attachment:
            break
        extracted = html_to_text(match.group(0))
        cleaned = re.sub(r"^#+\s*", "", extracted).strip()
        if cleaned != clean_title:
            continue
        start, end = match.start(), match.end()
        prefix = raw_html[:start]
        suffix = raw_html[end:]
        # Lock a simple wrapper around the title heading too, so splitting does
        # not leave unbalanced tags in neighboring editable segments.
        wrapper = re.search(r"<div\b[^>]*>\s*$", prefix, re.IGNORECASE)
        close = re.match(r"\s*</div\s*>", suffix, re.IGNORECASE)
        if wrapper and close and not prefix[: wrapper.start()].strip():
            start = wrapper.start()
            end = end + close.end()
        return start, end
    return None


def parse_attachment_body(
    raw_html: str,
    *,
    title: str,
    attachments: list[dict[str, Any]] | None,
    attachment_count: int | None = None,
) -> ParsedAttachmentBody:
    """Split raw note HTML into editable text segments and locked attachments."""
    raw = raw_html or ""
    metadata = [item for item in (attachments or []) if isinstance(item, dict)]
    expected_count = attachment_count
    if expected_count is None:
        expected_count = len(metadata)
    expected_count = int(expected_count)
    attachment_matches = list(_ATTACHMENT_RE.finditer(raw))
    if expected_count <= 0:
        raise AttachmentEditError("This note has no attachments to preserve.")
    if len(attachment_matches) != expected_count:
        raise AttachmentEditError(
            "Attachment markup could not be matched safely to the note's "
            f"{expected_count} attachment(s). Attachment editing remains blocked."
        )
    if metadata and len(metadata) != len(attachment_matches):
        raise AttachmentEditError(
            "Attachment metadata does not match the note body. Attachment "
            "editing remains blocked."
        )
    if any(not _attachment_markup_embeds_payload(match.group(0)) for match in attachment_matches):
        raise AttachmentEditError(
            "Attachment markup does not include a verifiable embedded payload "
            "(Notes exposed an empty or placeholder attachment). Attachment "
            "editing remains blocked so the original cannot be lost."
        )

    first_attachment_start = attachment_matches[0].start() if attachment_matches else None
    title_span = _find_title_span(raw, title, first_attachment_start)

    events: list[tuple[int, int, str, int]] = []
    for index, match in enumerate(attachment_matches):
        events.append((match.start(), match.end(), "attachment", index))
    if title_span is not None:
        events.append((title_span[0], title_span[1], "title", 0))
    events.sort(key=lambda item: (item[0], item[1]))

    pieces: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []
    attachment_raws: list[str] = []

    def add_segment(raw_fragment: str) -> None:
        seg_id = len(segments)
        piece = {
            "type": "segment",
            "id": seg_id,
            "raw": raw_fragment,
            "text": html_to_text(raw_fragment),
        }
        pieces.append(piece)
        segments.append(piece)

    cursor = 0
    for start, end, kind, index in events:
        if start < cursor:
            raise AttachmentEditError("Overlapping attachment markup; editing remains blocked.")
        region = raw[cursor:start]
        if region or not (kind == "title" and cursor == 0):
            add_segment(region)
        if kind == "attachment":
            raw_tag = raw[start:end]
            meta = metadata[index] if index < len(metadata) else None
            kind_name = _attachment_kind(raw_tag, meta)
            name = str((meta or {}).get("name") or "").strip()
            pieces.append(
                {
                    "type": "attachment",
                    "index": index,
                    "kind": kind_name,
                    "name": name,
                    "label": _attachment_label(kind_name, name),
                    "raw": raw_tag,
                }
            )
            attachment_raws.append(raw_tag)
        else:
            pieces.append({"type": "fixed", "raw": raw[start:end]})
        cursor = end
    add_segment(raw[cursor:])

    if len(attachment_raws) != expected_count:
        raise AttachmentEditError("Attachment preservation check failed.")
    return ParsedAttachmentBody(
        pieces=pieces,
        segments=segments,
        attachment_raws=attachment_raws,
    )


def normalize_segment_text(text: str | None) -> str:
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return normalized.strip("\n")


def segment_texts(parsed: ParsedAttachmentBody) -> list[str]:
    return [str(segment["text"]) for segment in parsed.segments]


def _text_to_notes_html(text: str, original_raw: str) -> str:
    normalized = normalize_segment_text(text)
    if normalized == "":
        return ""
    lines = normalized.split("\n")
    if _BLOCK_TAG_RE.search(original_raw or ""):
        rendered: list[str] = []
        for line in lines:
            if line.strip():
                rendered.append(f"<div>{html.escape(line, quote=False)}</div>")
            else:
                rendered.append("<div><br></div>")
        return "".join(rendered)
    escaped = [html.escape(line, quote=False) for line in lines]
    return "<br>".join(escaped)


def render_attachment_body(
    parsed: ParsedAttachmentBody,
    new_segment_texts: list[str],
) -> str:
    """Render edited text into the original HTML while keeping attachments intact."""
    if len(new_segment_texts) != len(parsed.segments):
        raise AttachmentEditError(
            "The number of editable text segments does not match the note."
        )
    normalized_new = [normalize_segment_text(text) for text in new_segment_texts]
    by_id = {index: value for index, value in enumerate(normalized_new)}
    output: list[str] = []
    for piece in parsed.pieces:
        if piece["type"] == "segment":
            seg_id = int(piece["id"])
            if by_id[seg_id] == piece["text"]:
                output.append(str(piece["raw"]))
            else:
                output.append(_text_to_notes_html(by_id[seg_id], str(piece["raw"])))
        else:
            output.append(str(piece["raw"]))
    return "".join(output)


def attachment_view(parsed: ParsedAttachmentBody) -> dict[str, Any]:
    """Return safe browser-facing segments and attachment labels only."""
    attachments = [
        {
            "index": int(piece["index"]),
            "kind": piece["kind"],
            "name": piece["name"],
            "label": piece["label"],
        }
        for piece in parsed.pieces
        if piece["type"] == "attachment"
    ]
    return {
        "segments": [
            {"id": int(segment["id"]), "text": segment["text"]}
            for segment in parsed.segments
        ],
        "attachments": attachments,
    }


def attachment_raw_digest(parsed: ParsedAttachmentBody) -> str:
    digest = hashlib.sha256()
    for raw_tag in parsed.attachment_raws:
        digest.update(raw_tag.encode("utf-8"))
        digest.update(b"\x1e")
    return digest.hexdigest()


def attachment_metadata_digest(attachments: list[dict[str, Any]] | None) -> str:
    canonical = [
        {
            "name": str(item.get("name") or ""),
            "id": str(item.get("id") or ""),
            "content_identifier": str(item.get("content_identifier") or ""),
            "url": str(item.get("url") or ""),
        }
        for item in (attachments or [])
        if isinstance(item, dict)
    ]
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def preview_with_placeholders(
    segments: list[str],
    attachments: list[dict[str, Any]],
) -> str:
    """Interleave segment text with safe attachment placeholders for previews."""
    labels = [str(item.get("label") or "[Attachment]") for item in attachments]
    parts: list[str] = []
    for index, segment in enumerate(segments):
        if segment:
            parts.append(segment)
        if index < len(labels):
            parts.append(labels[index])
    return "\n".join(parts)
