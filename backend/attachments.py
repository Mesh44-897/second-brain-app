"""Local project image attachments and safe public-URL image import."""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import mimetypes
import os
import re
import socket
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx2
from PIL import Image, UnidentifiedImageError

from backend.projects import (
    DEFAULT_PROJECTS_ROOT,
    SecurityPathError,
    atomic_write_text,
    resolve_safe_path,
)

ATTACHMENTS_DIR = "attachments"
METADATA_FILENAME = ".metadata.json"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_REDIRECTS = 4
MAX_URL_LENGTH = 2048

ALLOWED_IMAGE_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
    "GIF": ("gif", "image/gif"),
}


class AttachmentError(ValueError):
    """Raised for invalid attachment operations or unsafe inputs."""


class AttachmentFetchError(AttachmentError):
    """Raised when an image URL cannot be safely fetched or decoded."""


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def validate_image_bytes(data: bytes) -> dict:
    """Validate image bytes with Pillow and return detected format metadata."""
    if not data:
        raise AttachmentError("Image file is empty.")
    if len(data) > MAX_IMAGE_BYTES:
        raise AttachmentError("Image is larger than the 10 MB size limit.")

    try:
        with Image.open(io.BytesIO(data)) as image:
            fmt = (image.format or "").upper()
            if fmt not in ALLOWED_IMAGE_FORMATS:
                raise AttachmentError(
                    "Unsupported image format. Use PNG, JPEG, WebP, or GIF."
                )
            width, height = image.size
            if width <= 0 or height <= 0:
                raise AttachmentError("Image has invalid dimensions.")
            if width * height > MAX_IMAGE_PIXELS:
                raise AttachmentError("Image dimensions are too large.")
            image.verify()

        # Re-open and load pixels to catch truncated/corrupt files that verify()
        # alone can miss for some encoders.
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    except AttachmentError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise AttachmentError("Unsupported or invalid image file.") from exc

    extension, media_type = ALLOWED_IMAGE_FORMATS[fmt]
    return {
        "format": fmt,
        "extension": extension,
        "media_type": media_type,
        "width": width,
        "height": height,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _project_dir(project_rel_path: str, projects_root: Path) -> Path:
    project_dir = resolve_safe_path(project_rel_path, root=projects_root)
    if not project_dir.is_dir():
        raise FileNotFoundError(f"Project folder not found: {project_rel_path}")
    return project_dir


def _attachments_dir(
    project_rel_path: str,
    projects_root: Path,
    *,
    create: bool = False,
) -> Path:
    _project_dir(project_rel_path, projects_root)
    att_dir = resolve_safe_path(
        f"{project_rel_path}/{ATTACHMENTS_DIR}",
        root=projects_root,
    )
    if create:
        att_dir.mkdir(parents=True, exist_ok=True)
        att_dir = resolve_safe_path(
            f"{project_rel_path}/{ATTACHMENTS_DIR}",
            root=projects_root,
        )
    return att_dir


def _metadata_path(att_dir: Path) -> Path:
    return att_dir / METADATA_FILENAME


def _load_metadata(att_dir: Path) -> dict:
    path = _metadata_path(att_dir)
    if not path.is_file():
        return {"version": 1, "items": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "items": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), dict):
        return {"version": 1, "items": {}}
    payload.setdefault("version", 1)
    return payload


def _save_metadata(att_dir: Path, payload: dict) -> None:
    atomic_write_text(
        _metadata_path(att_dir),
        json.dumps(payload, indent=2, sort_keys=True),
    )


def _slug_stem(name: str | None) -> str:
    raw = Path(name or "image").stem.strip().lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    return cleaned[:48] or "image"


def _caption_for(caption: str | None, original_filename: str | None) -> str:
    cleaned = re.sub(r"\s+", " ", (caption or "").strip())
    if cleaned:
        return cleaned[:200]
    stem = Path(original_filename or "Image").stem
    cleaned_stem = re.sub(r"[_-]+", " ", stem).strip()
    return re.sub(r"\s+", " ", cleaned_stem)[:80] or "Image"


def _markdown_alt(caption: str) -> str:
    return caption.replace("[", "\\[").replace("]", "\\]")


def _public_item(
    item: dict,
    *,
    project_rel_path: str,
) -> dict:
    filename = item["filename"]
    relative_path = f"{ATTACHMENTS_DIR}/{filename}"
    caption = item.get("caption") or _caption_for(None, item.get("original_filename"))
    return {
        "filename": filename,
        "relative_path": relative_path,
        "project_rel_path": project_rel_path,
        "original_filename": item.get("original_filename") or filename,
        "caption": caption,
        "markdown": f"![{_markdown_alt(caption)}]({relative_path})",
        "source_url": item.get("source_url"),
        "added_at": item.get("added_at"),
        "sha256": item.get("sha256"),
        "size_bytes": int(item.get("size_bytes") or 0),
        "width": int(item.get("width") or 0),
        "height": int(item.get("height") or 0),
        "media_type": item.get("media_type") or "application/octet-stream",
        "format": item.get("format"),
    }


def _build_item_from_file(
    entry: Path,
    project_rel_path: str,
    original_filename: str | None = None,
) -> dict:
    data = entry.read_bytes()
    info = validate_image_bytes(data)
    stat = entry.stat()
    added_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
    item = {
        "filename": entry.name,
        "original_filename": original_filename or entry.name,
        "caption": _caption_for(None, original_filename or entry.name),
        "source_url": None,
        "added_at": added_at,
        "sha256": info["sha256"],
        "size_bytes": len(data),
        "width": info["width"],
        "height": info["height"],
        "media_type": info["media_type"],
        "format": info["format"],
    }
    return _public_item(item, project_rel_path=project_rel_path)


def save_image_bytes(
    project_rel_path: str,
    data: bytes,
    *,
    original_filename: str | None = None,
    source_url: str | None = None,
    caption: str | None = None,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> dict:
    """Validate and atomically save an image into the project attachments folder."""
    info = validate_image_bytes(data)
    att_dir = _attachments_dir(project_rel_path, projects_root, create=True)
    stem = _slug_stem(original_filename)
    short_hash = info["sha256"][:12]
    target_name = f"{stem}-{short_hash}.{info['extension']}"
    target = resolve_safe_path(
        f"{project_rel_path}/{ATTACHMENTS_DIR}/{target_name}",
        root=projects_root,
    )

    metadata = _load_metadata(att_dir)
    existing = metadata["items"].get(target_name)
    if target.exists():
        if not target.is_file() or target.is_symlink():
            raise SecurityPathError(f"Unsafe attachment path: {target_name}")
        if target.read_bytes() != data:
            # Cryptographic collision fallback: extend the hash prefix.
            target_name = f"{stem}-{info['sha256'][:24]}.{info['extension']}"
            target = resolve_safe_path(
                f"{project_rel_path}/{ATTACHMENTS_DIR}/{target_name}",
                root=projects_root,
            )
            existing = metadata["items"].get(target_name)
    if not target.exists():
        _atomic_write_bytes(target, data)

    if target.is_file() and not target.is_symlink() and target.read_bytes() == data:
        if existing is None:
            existing = {
                "filename": target_name,
                "original_filename": original_filename or target_name,
                "caption": _caption_for(caption, original_filename),
                "source_url": source_url,
                "added_at": datetime.now(timezone.utc).isoformat(),
                "sha256": info["sha256"],
                "size_bytes": len(data),
                "width": info["width"],
                "height": info["height"],
                "media_type": info["media_type"],
                "format": info["format"],
            }
            metadata["items"][target_name] = existing
            _save_metadata(att_dir, metadata)
        else:
            # Keep existing item stable, but refresh optional metadata if supplied.
            changed = False
            if caption and existing.get("caption") != _caption_for(caption, None):
                existing["caption"] = _caption_for(caption, None)
                changed = True
            if source_url and existing.get("source_url") != source_url:
                existing["source_url"] = source_url
                changed = True
            if changed:
                _save_metadata(att_dir, metadata)
        return _public_item(existing, project_rel_path=project_rel_path)

    # Defensive: target could not be verified.
    raise AttachmentError("Could not save image attachment.")


def list_attachments(
    project_rel_path: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> list[dict]:
    """List image attachments for a project, refreshing metadata from disk."""
    _project_dir(project_rel_path, projects_root)
    att_dir = _attachments_dir(project_rel_path, projects_root)
    if not att_dir.is_dir():
        return []

    metadata = _load_metadata(att_dir)
    existing_files: dict[str, Path] = {}
    for entry in sorted(att_dir.iterdir()):
        if entry.name.startswith(".") or entry.name == METADATA_FILENAME:
            continue
        if entry.is_symlink():
            raise SecurityPathError(f"Symlink detected in attachments: {entry.name}")
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in {f".{ext}" for ext, _ in ALLOWED_IMAGE_FORMATS.values()}:
            continue
        existing_files[entry.name] = entry

    items: list[dict] = []
    manifest_changed = False
    seen_names: set[str] = set()
    for filename in sorted(existing_files):
        entry = existing_files[filename]
        seen_names.add(filename)
        item = metadata["items"].get(filename)
        if item is None or item.get("sha256") is None:
            try:
                built = _build_item_from_file(entry, project_rel_path)
            except AttachmentError:
                continue
            items.append(built)
            manifest_changed = True
            continue
        public = _public_item(item, project_rel_path=project_rel_path)
        public["size_bytes"] = entry.stat().st_size
        items.append(public)

    # Drop metadata entries whose files disappeared (e.g. trashed externally).
    for missing in set(metadata["items"]) - seen_names:
        metadata["items"].pop(missing, None)
        manifest_changed = True
    if manifest_changed:
        _save_metadata(att_dir, metadata)

    items.sort(key=lambda item: (item.get("added_at") or "", item["filename"]), reverse=True)
    return items


def read_attachment(
    project_rel_path: str,
    filename: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> dict:
    """Read a single attachment's bytes and metadata."""
    if not filename or "/" in filename or "\\" in filename or filename.startswith("."):
        raise AttachmentError("Invalid attachment filename.")
    target = resolve_safe_path(
        f"{project_rel_path}/{ATTACHMENTS_DIR}/{filename}",
        root=projects_root,
    )
    if not target.is_file():
        raise FileNotFoundError(f"Attachment not found: {filename}")
    if target.suffix.lower() not in {
        f".{ext}" for ext, _ in ALLOWED_IMAGE_FORMATS.values()
    }:
        raise AttachmentError(f"Unsupported attachment type: {target.suffix}")

    att_dir = _attachments_dir(project_rel_path, projects_root)
    metadata = _load_metadata(att_dir)
    item = metadata["items"].get(filename)
    if item is None:
        public = _build_item_from_file(target, project_rel_path)
        data = target.read_bytes()
    else:
        data = target.read_bytes()
        public = _public_item(item, project_rel_path=project_rel_path)
    media_type = public.get("media_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return {"bytes": data, "media_type": media_type, "attachment": public}


def trash_attachment(
    project_rel_path: str,
    filename: str,
    confirm_filename: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
    trash_root: Path | None = None,
) -> dict:
    """Move a single attachment to the existing recoverable file trash."""
    from backend.files import DEFAULT_TRASH_ROOT, trash_project_file

    if not filename or "/" in filename or "\\" in filename or filename.startswith("."):
        raise AttachmentError("Invalid attachment filename.")
    if (confirm_filename or "").strip() != filename:
        raise AttachmentError(
            f"Confirmation mismatch: type the exact filename '{filename}'."
        )
    att_dir = _attachments_dir(project_rel_path, projects_root)
    target = resolve_safe_path(
        f"{project_rel_path}/{ATTACHMENTS_DIR}/{filename}",
        root=projects_root,
    )
    if not target.is_file():
        raise FileNotFoundError(f"Attachment not found: {filename}")
    manifest = _load_metadata(att_dir)
    item = manifest["items"].get(filename)
    metadata = trash_project_file(
        project_rel_path=project_rel_path,
        file_rel_path=f"{ATTACHMENTS_DIR}/{filename}",
        confirm_filename=filename,
        projects_root=projects_root,
        trash_root=trash_root if trash_root is not None else DEFAULT_TRASH_ROOT,
        extra_metadata={"attachment_metadata": item} if item else None,
    )
    if filename in manifest["items"]:
        manifest["items"].pop(filename, None)
        _save_metadata(att_dir, manifest)
    return metadata


def restore_attachment_metadata(metadata: dict) -> None:
    """Reinsert attachment sidecar metadata after a trashed file is restored."""
    item = metadata.get("attachment_metadata")
    file_rel_path = metadata.get("file_rel_path") or ""
    project_rel_path = metadata.get("project_rel_path") or ""
    if not isinstance(item, dict):
        return
    parts = file_rel_path.split("/")
    if (
        len(parts) != 2
        or parts[0] != ATTACHMENTS_DIR
        or not parts[1]
        or parts[1].startswith(".")
        or item.get("filename") != parts[1]
    ):
        return
    projects_root = metadata.get("_projects_root")
    att_dir = _attachments_dir(project_rel_path, projects_root or DEFAULT_PROJECTS_ROOT)
    manifest = _load_metadata(att_dir)
    manifest["items"][parts[1]] = item
    _save_metadata(att_dir, manifest)


def _validate_public_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise AttachmentFetchError("Enter an image URL.")
    if len(cleaned) > MAX_URL_LENGTH:
        raise AttachmentFetchError("Image URL is too long.")
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise AttachmentFetchError("Image URL is malformed.") from exc
    if parsed.scheme.lower() not in ("http", "https"):
        raise AttachmentFetchError("Only public http/https image URLs are allowed.")
    if parsed.username or parsed.password:
        raise AttachmentFetchError("URLs containing credentials are not allowed.")
    host = parsed.hostname
    if not host:
        raise AttachmentFetchError("Image URL has no hostname.")
    lowered = host.rstrip(".").lower()
    try:
        literal_ip = ipaddress.ip_address(lowered.strip("[]"))
    except ValueError:
        literal_ip = None
    if literal_ip is not None and (
        not literal_ip.is_global
        or literal_ip.is_private
        or literal_ip.is_loopback
        or literal_ip.is_link_local
        or literal_ip.is_reserved
        or literal_ip.is_multicast
        or literal_ip.is_unspecified
    ):
        raise AttachmentFetchError(
            "Image URL resolves to a local/private address, which is blocked."
        )
    if (
        lowered == "localhost"
        or lowered.endswith(".localhost")
        or lowered == "localhost.localdomain"
        or lowered.endswith(".local")
        or lowered.endswith(".internal")
        or lowered == "home.arpa"
        or lowered.endswith(".home.arpa")
    ):
        raise AttachmentFetchError("Local/private image URLs are not allowed.")
    port = port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise AttachmentFetchError("Could not resolve image URL hostname.") from exc
    if not infos:
        raise AttachmentFetchError("Could not resolve image URL hostname.")
    for info in infos:
        raw_ip = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise AttachmentFetchError("Invalid resolved address for image URL.") from exc
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise AttachmentFetchError(
                "Image URL resolves to a local/private address, which is blocked."
            )
    return cleaned


def read_attachment_by_path(
    attachment_path: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> dict:
    """Resolve a full project-relative attachment path and return bytes + metadata."""
    cleaned = (attachment_path or "").strip()
    if not cleaned or "\\" in cleaned or cleaned.startswith("/"):
        raise AttachmentError("Invalid attachment path.")
    parts = cleaned.split("/")
    if (
        len(parts) < 3
        or parts[-2] != ATTACHMENTS_DIR
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise AttachmentError(
            "Attachment path must look like <year>/<project>/attachments/<filename>."
        )
    project_rel_path = "/".join(parts[:-2])
    filename = parts[-1]
    data = read_attachment(project_rel_path, filename, projects_root=projects_root)
    return {
        **data["attachment"],
        "bytes": data["bytes"],
    }


def _fetch_public_image_bytes(url: str) -> tuple[bytes, str, str]:
    """Fetch a public image URL with redirect/private-network/size protections."""
    current = _validate_public_url(url)
    headers = {"User-Agent": "SecondBrainLocal/1.0", "Accept": "image/*"}
    with httpx2.Client(
        timeout=20.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            current = _validate_public_url(current)
            with client.stream("GET", current, headers=headers) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise AttachmentFetchError(
                            "Image URL redirected without a destination."
                        )
                    current = urljoin(current, location)
                    continue
                if response.status_code >= 400:
                    raise AttachmentFetchError(
                        f"Image URL returned HTTP {response.status_code}."
                    )
                content_type = (
                    response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                )
                if not content_type.startswith("image/") or "svg" in content_type:
                    raise AttachmentFetchError(
                        "URL did not return a supported raster image."
                    )
                length_header = response.headers.get("content-length")
                if length_header and length_header.isdigit():
                    if int(length_header) > MAX_IMAGE_BYTES:
                        raise AttachmentFetchError(
                            "Image is larger than the 10 MB size limit."
                        )
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > MAX_IMAGE_BYTES:
                        raise AttachmentFetchError(
                            "Image is larger than the 10 MB size limit."
                        )
                    chunks.append(chunk)
                return b"".join(chunks), content_type, current
    raise AttachmentFetchError("Too many redirects while fetching image URL.")


def import_image_from_url(
    project_rel_path: str,
    url: str,
    *,
    caption: str | None = None,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> dict:
    """Explicitly download a public image URL and save it to project attachments."""
    try:
        data, content_type, final_url = _fetch_public_image_bytes(url)
    except httpx2.HTTPError as exc:
        raise AttachmentFetchError(f"Could not fetch image URL: {exc}") from exc
    path_name = Path(urlparse(final_url).path).name or "image"
    if "." not in path_name:
        extension = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }.get(content_type)
        if extension:
            path_name += extension
    return save_image_bytes(
        project_rel_path,
        data,
        original_filename=path_name,
        source_url=url.strip(),
        caption=caption,
        projects_root=projects_root,
    )
