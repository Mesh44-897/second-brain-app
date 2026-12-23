import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backend.projects import (
    DEFAULT_PROJECTS_ROOT,
    atomic_write_text,
    resolve_safe_path,
    slugify,
)

BRAIN_DUMP_DIR = "brain-dumps"
MAX_TITLE_LENGTH = 120
EXCERPT_LENGTH = 220


def _clean_title(title: str | None) -> str | None:
    """Normalize an optional title and reject excessively long values."""
    if title is None:
        return None
    cleaned = " ".join(title.split())
    if not cleaned:
        return None
    if len(cleaned) > MAX_TITLE_LENGTH:
        raise ValueError(f"Title must be {MAX_TITLE_LENGTH} characters or fewer.")
    return cleaned


def _filename_slug(title: str | None) -> str:
    if not title:
        return "brain-dump"
    try:
        slug = slugify(title)[:48].strip("-")
    except ValueError:
        slug = ""
    return slug or "brain-dump"


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse the simple key/value front matter written by this module."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text

    header = text[4:end]
    body = text[end + 5 :]
    meta: dict[str, str] = {}
    for line in header.splitlines():
        if ":" not in line:
            continue
        key, raw_value = line.split(":", 1)
        value = raw_value.strip()
        if value.startswith('"') and value.endswith('"'):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = value.strip('"')
        meta[key.strip()] = value
    return meta, body


def _excerpt(body: str) -> str:
    lines = body.strip().splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    compact = " ".join(line.strip() for line in lines if line.strip())
    if len(compact) <= EXCERPT_LENGTH:
        return compact
    return compact[: EXCERPT_LENGTH - 1].rstrip() + "…"


def _render_dump(title: str, body: str, created_at: str) -> str:
    return (
        "---\n"
        "type: brain_dump\n"
        f"title: {json.dumps(title, ensure_ascii=False)}\n"
        f"created_at: {created_at}\n"
        "---\n\n"
        f"# {title}\n\n"
        f"{body}\n"
    )


def _resolve_project_dir(project_rel_path: str, projects_root: Path) -> Path:
    project_dir = resolve_safe_path(project_rel_path, root=projects_root)
    if not project_dir.is_dir():
        raise FileNotFoundError(f"Project folder not found: {project_rel_path}")
    return project_dir


def _unique_filename(dump_dir: Path, base_name: str) -> str:
    candidate = f"{base_name}.md"
    if not (dump_dir / candidate).exists():
        return candidate
    return f"{base_name}-{uuid.uuid4().hex[:8]}.md"


def create_brain_dump(
    project_rel_path: str,
    content: str,
    title: str | None = None,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> dict:
    """Save a long unstructured note as a timestamped Markdown file."""
    clean_title = _clean_title(title)
    clean_body = (content or "").strip()
    if not clean_body:
        raise ValueError("Brain dump cannot be empty.")

    _resolve_project_dir(project_rel_path, projects_root)
    dump_dir = resolve_safe_path(
        f"{project_rel_path}/{BRAIN_DUMP_DIR}",
        root=projects_root,
    )

    local_now = datetime.now()
    now_iso = datetime.now(timezone.utc).isoformat()
    display_title = clean_title or f"Brain Dump — {local_now.strftime('%Y-%m-%d %H:%M')}"
    timestamp = local_now.strftime("%Y-%m-%d-%H%M%S")
    base_name = f"{timestamp}-{_filename_slug(clean_title)}"
    filename = _unique_filename(dump_dir, base_name)

    rendered = _render_dump(display_title, clean_body, now_iso)
    file_rel_path = f"{BRAIN_DUMP_DIR}/{filename}"
    target = resolve_safe_path(
        f"{project_rel_path}/{file_rel_path}",
        root=projects_root,
    )
    atomic_write_text(target, rendered)

    return {
        "project_rel_path": project_rel_path,
        "file_rel_path": file_rel_path,
        "relative_path": file_rel_path,
        "title": display_title,
        "created_at": now_iso,
        "size_bytes": len(rendered.encode("utf-8")),
        "sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
        "excerpt": _excerpt(clean_body),
    }


def list_brain_dumps(
    project_rel_path: str,
    projects_root: Path = DEFAULT_PROJECTS_ROOT,
) -> list[dict]:
    """Return brain dumps for a project, newest first, read from disk."""
    _resolve_project_dir(project_rel_path, projects_root)
    dump_dir = resolve_safe_path(
        f"{project_rel_path}/{BRAIN_DUMP_DIR}",
        root=projects_root,
    )
    if not dump_dir.is_dir():
        return []

    items: list[dict] = []
    for entry in dump_dir.iterdir():
        if (
            entry.is_symlink()
            or not entry.is_file()
            or entry.name.startswith(".")
            or entry.suffix.lower() != ".md"
        ):
            continue

        text = entry.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(text)
        created_at = meta.get("created_at") or datetime.fromtimestamp(
            entry.stat().st_mtime,
            tz=timezone.utc,
        ).isoformat()
        title = meta.get("title") or entry.stem.replace("-", " ").title()
        file_rel_path = f"{BRAIN_DUMP_DIR}/{entry.name}"
        items.append(
            {
                "project_rel_path": project_rel_path,
                "file_rel_path": file_rel_path,
                "relative_path": file_rel_path,
                "filename": entry.name,
                "title": title,
                "created_at": created_at,
                "size_bytes": entry.stat().st_size,
                "excerpt": _excerpt(body),
            }
        )

    items.sort(key=lambda item: (item["created_at"], item["filename"]), reverse=True)
    return items
