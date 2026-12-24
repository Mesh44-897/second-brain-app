import io
import json
from pathlib import Path

import httpx2
import pytest
from PIL import Image

from backend import attachments
from backend.attachments import (
    AttachmentError,
    AttachmentFetchError,
    import_image_from_url,
    list_attachments,
    read_attachment,
    read_attachment_by_path,
    save_image_bytes,
    trash_attachment,
    validate_image_bytes,
)
from backend.backups import create_backup
from backend.files import restore_trashed_file
from backend.projects import SecurityPathError, create_project, delete_project


def make_image_bytes(fmt: str = "PNG", size: tuple[int, int] = (12, 8)) -> bytes:
    color = (32, 96, 160) if fmt != "GIF" else (32, 96, 160)
    mode = "P" if fmt == "GIF" else "RGB"
    image = Image.new(mode, size, color)
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def create_gate_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    projects_root = tmp_path / "projects"
    db_path = tmp_path / "app.db"
    create_project(
        display_name="Garden Gate",
        start_year=2026,
        starter_files=["README.md"],
        projects_root=projects_root,
        db_path=db_path,
    )
    return projects_root, db_path, projects_root / "2026" / "garden-gate"


def _public_dns(monkeypatch) -> list[str]:
    lookups: list[str] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        lookups.append(str(host))
        return [(2, 1, 6, "", ("93.184.216.34", int(port or 443)))]

    monkeypatch.setattr(attachments.socket, "getaddrinfo", fake_getaddrinfo)
    return lookups


_REAL_HTTPX_CLIENT = httpx2.Client


def _mock_httpx_client(monkeypatch, handler) -> None:
    def factory(*args, **kwargs):
        return _REAL_HTTPX_CLIENT(
            transport=httpx2.MockTransport(handler),
            timeout=kwargs.get("timeout", 20.0),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=kwargs.get("trust_env", False),
        )

    monkeypatch.setattr(httpx2, "Client", factory)


def test_save_validate_list_and_duplicate_images(tmp_path: Path) -> None:
    projects_root, _db_path, project_dir = create_gate_project(tmp_path)
    expected = {
        "PNG": ("png", "image/png"),
        "JPEG": ("jpg", "image/jpeg"),
        "WEBP": ("webp", "image/webp"),
        "GIF": ("gif", "image/gif"),
    }

    saved = {}
    for fmt, (extension, media_type) in expected.items():
        data = make_image_bytes(fmt)
        info = validate_image_bytes(data)
        assert info["format"] == fmt
        assert info["extension"] == extension
        assert info["media_type"] == media_type

        item = save_image_bytes(
            "2026/garden-gate",
            data,
            original_filename=f"Gate Design.{fmt.lower()}",
            caption="  Oak gate [front]\nview  ",
            projects_root=projects_root,
        )
        saved[fmt] = item
        assert item["filename"].startswith("gate-design-")
        assert item["filename"].endswith(f".{extension}")
        assert item["caption"] == "Oak gate [front] view"
        assert item["markdown"].startswith("![Oak gate \\[front\\] view](attachments/")
        assert item["width"] == 12
        assert item["height"] == 8
        assert item["size_bytes"] == len(data)
        assert item["media_type"] == media_type
        assert item["format"] == fmt
        assert item["sha256"] == info["sha256"]

        image_path = project_dir / "attachments" / item["filename"]
        assert image_path.read_bytes() == data
        metadata = json.loads(
            (project_dir / "attachments" / ".metadata.json").read_text(encoding="utf-8")
        )
        assert item["filename"] in metadata["items"]

        duplicate = save_image_bytes(
            "2026/garden-gate",
            data,
            original_filename=f"Gate Design.{fmt.lower()}",
            projects_root=projects_root,
        )
        assert duplicate["filename"] == item["filename"]

    listed = list_attachments("2026/garden-gate", projects_root=projects_root)
    assert {item["filename"] for item in listed} == {
        item["filename"] for item in saved.values()
    }
    assert len(listed) == 4

    read = read_attachment(
        "2026/garden-gate",
        saved["PNG"]["filename"],
        projects_root=projects_root,
    )
    assert read["bytes"] == make_image_bytes("PNG")
    assert read["media_type"] == "image/png"

    by_path = read_attachment_by_path(
        f"2026/garden-gate/attachments/{saved['PNG']['filename']}",
        projects_root=projects_root,
    )
    assert by_path["bytes"] == make_image_bytes("PNG")
    assert by_path["project_rel_path"] == "2026/garden-gate"


def test_reject_invalid_images_and_limits(tmp_path: Path, monkeypatch) -> None:
    projects_root, _db_path, project_dir = create_gate_project(tmp_path)

    with pytest.raises(AttachmentError, match="empty"):
        validate_image_bytes(b"")
    with pytest.raises(AttachmentError, match="Unsupported or invalid"):
        validate_image_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
    with pytest.raises(AttachmentError, match="Unsupported or invalid"):
        validate_image_bytes(b"\x89PNG\r\n\x1a\n" + b"not-a-real-png")

    bmp_buffer = io.BytesIO()
    Image.new("RGB", (4, 4), (1, 2, 3)).save(bmp_buffer, format="BMP")
    with pytest.raises(AttachmentError, match="Unsupported image format"):
        validate_image_bytes(bmp_buffer.getvalue())

    png = make_image_bytes("PNG")
    with pytest.raises(AttachmentError, match="10 MB"):
        save_image_bytes(
            "2026/garden-gate",
            png + b"\x00" * (attachments.MAX_IMAGE_BYTES + 1),
            original_filename="huge.png",
            projects_root=projects_root,
        )

    monkeypatch.setattr(attachments, "MAX_IMAGE_PIXELS", 10)
    with pytest.raises(AttachmentError, match="dimensions are too large"):
        save_image_bytes(
            "2026/garden-gate",
            png,
            original_filename="too-many-pixels.png",
            projects_root=projects_root,
        )

    assert not (project_dir / "attachments").exists()


def test_attachment_read_traversal_trash_and_restore(tmp_path: Path) -> None:
    projects_root, _db_path, project_dir = create_gate_project(tmp_path)
    item = save_image_bytes(
        "2026/garden-gate",
        make_image_bytes("PNG"),
        original_filename="gate.png",
        caption="Gate sketch",
        projects_root=projects_root,
    )

    assert read_attachment_by_path(
        f"2026/garden-gate/attachments/{item['filename']}",
        projects_root=projects_root,
    )["caption"] == "Gate sketch"

    for bad_path in (
        "",
        "../auth.json",
        "2026/garden-gate/attachments/../README.md",
        "2026/garden-gate/README.md",
        "2026/garden-gate/attachments/.metadata.json",
    ):
        with pytest.raises((AttachmentError, FileNotFoundError)):
            read_attachment_by_path(bad_path, projects_root=projects_root)

    with pytest.raises(AttachmentError, match="Invalid attachment filename"):
        read_attachment(
            "2026/garden-gate",
            "../README.md",
            projects_root=projects_root,
        )

    with pytest.raises(AttachmentError, match="Confirmation mismatch"):
        trash_attachment(
            "2026/garden-gate",
            item["filename"],
            "wrong.png",
            projects_root=projects_root,
            trash_root=tmp_path / "trash",
        )

    trashed = trash_attachment(
        "2026/garden-gate",
        item["filename"],
        item["filename"],
        projects_root=projects_root,
        trash_root=tmp_path / "trash",
    )
    assert trashed["file_rel_path"] == f"attachments/{item['filename']}"
    assert not (project_dir / "attachments" / item["filename"]).exists()
    assert list_attachments("2026/garden-gate", projects_root=projects_root) == []
    metadata = json.loads(
        (project_dir / "attachments" / ".metadata.json").read_text(encoding="utf-8")
    )
    assert item["filename"] not in metadata["items"]

    restored_meta = restore_trashed_file(
        trashed["trash_id"],
        projects_root=projects_root,
        trash_root=tmp_path / "trash",
    )
    assert restored_meta["attachment_metadata"]["caption"] == "Gate sketch"
    restored = list_attachments("2026/garden-gate", projects_root=projects_root)
    assert len(restored) == 1
    assert restored[0]["filename"] == item["filename"]
    assert restored[0]["caption"] == "Gate sketch"
    assert restored[0]["sha256"] == item["sha256"]


def test_attachment_symlink_is_blocked(tmp_path: Path) -> None:
    projects_root, _db_path, project_dir = create_gate_project(tmp_path)
    attachments_dir = project_dir / "attachments"
    attachments_dir.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(make_image_bytes("PNG"))
    (attachments_dir / "linked.png").symlink_to(outside)

    with pytest.raises(SecurityPathError):
        list_attachments("2026/garden-gate", projects_root=projects_root)
    with pytest.raises(SecurityPathError):
        read_attachment(
            "2026/garden-gate",
            "linked.png",
            projects_root=projects_root,
        )


def test_backups_and_project_delete_keep_attachments(tmp_path: Path) -> None:
    projects_root, db_path, project_dir = create_gate_project(tmp_path)
    item = save_image_bytes(
        "2026/garden-gate",
        make_image_bytes("PNG"),
        original_filename="gate.png",
        caption="Backup me",
        projects_root=projects_root,
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    backup_root = tmp_path / "backup"
    backup = create_backup(
        backup_root=backup_root,
        projects_root=projects_root,
        data_dir=data_dir,
        keep=7,
    )
    snapshot = backup_root / backup["name"]
    backed_image = snapshot / "projects" / "2026" / "garden-gate" / "attachments" / item["filename"]
    backed_metadata = backed_image.parent / ".metadata.json"
    assert backed_image.read_bytes() == make_image_bytes("PNG")
    assert "Backup me" in backed_metadata.read_text(encoding="utf-8")
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = {entry["path"] for entry in manifest["files"]}
    assert f"projects/2026/garden-gate/attachments/{item['filename']}" in manifest_paths
    assert "projects/2026/garden-gate/attachments/.metadata.json" in manifest_paths

    deleted = delete_project(
        "2026/garden-gate",
        confirm_display_name="Garden Gate",
        projects_root=projects_root,
        db_path=db_path,
        trash_root=tmp_path / "trash",
        qdrant_path=tmp_path / "qdrant",
    )
    moved_image = Path(deleted["trash_dir"]) / "garden-gate" / "attachments" / item["filename"]
    assert moved_image.read_bytes() == make_image_bytes("PNG")
    assert not (project_dir / "attachments" / item["filename"]).exists()


def test_import_image_from_url_success_and_redirect(tmp_path: Path, monkeypatch) -> None:
    projects_root, _db_path, project_dir = create_gate_project(tmp_path)
    png = make_image_bytes("PNG", size=(20, 14))
    requests: list[str] = []
    _public_dns(monkeypatch)

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(str(request.url))
        if request.url.path == "/start":
            return httpx2.Response(302, headers={"location": "/images/oak-gate.png"})
        assert request.url.path == "/images/oak-gate.png"
        assert request.headers["accept"] == "image/*"
        return httpx2.Response(
            200,
            headers={"content-type": "image/png", "content-length": str(len(png))},
            content=png,
        )

    _mock_httpx_client(monkeypatch, handler)
    item = import_image_from_url(
        "2026/garden-gate",
        "https://example.test/start",
        caption="Oak gate design",
        projects_root=projects_root,
    )
    assert requests == [
        "https://example.test/start",
        "https://example.test/images/oak-gate.png",
    ]
    assert item["filename"].startswith("oak-gate-")
    assert item["filename"].endswith(".png")
    assert item["source_url"] == "https://example.test/start"
    assert item["caption"] == "Oak gate design"
    assert (project_dir / "attachments" / item["filename"]).read_bytes() == png


def test_url_import_blocks_unsafe_urls_without_network(tmp_path: Path, monkeypatch) -> None:
    projects_root, _db_path, _project_dir = create_gate_project(tmp_path)
    network_calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        network_calls.append(str(request.url))
        return httpx2.Response(200, content=make_image_bytes("PNG"))

    _mock_httpx_client(monkeypatch, handler)
    monkeypatch.setattr(
        attachments.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))],
    )

    bad_urls = [
        "",
        "ftp://example.test/gate.png",
        "file:///etc/passwd",
        "https://user:pass@example.test/gate.png",
        "http://localhost/gate.png",
        "http://myhost.local/gate.png",
        "http://device.internal/gate.png",
        "http://127.0.0.1:8000/gate.png",
        "http://[::1]/gate.png",
        "http://example.test:notaport/gate.png",
        "https://" + "a" * 3000 + ".test/gate.png",
    ]
    for bad_url in bad_urls:
        with pytest.raises(AttachmentFetchError):
            import_image_from_url(
                "2026/garden-gate",
                bad_url,
                projects_root=projects_root,
            )
    assert network_calls == []


def test_url_import_blocks_private_dns_and_unsafe_redirects(
    tmp_path: Path, monkeypatch
) -> None:
    projects_root, _db_path, _project_dir = create_gate_project(tmp_path)
    network_calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        network_calls.append(str(request.url))
        return httpx2.Response(
            302,
            headers={"location": "http://127.0.0.1/secret.png"},
        )

    _mock_httpx_client(monkeypatch, handler)

    monkeypatch.setattr(
        attachments.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("10.0.0.5", 443))],
    )
    with pytest.raises(AttachmentFetchError, match="local/private"):
        import_image_from_url(
            "2026/garden-gate",
            "https://example.test/gate.png",
            projects_root=projects_root,
        )
    assert network_calls == []

    def mixed_getaddrinfo(host, port, *args, **kwargs):
        if host == "example.test":
            return [(2, 1, 6, "", ("93.184.216.34", 443))]
        return [(2, 1, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(attachments.socket, "getaddrinfo", mixed_getaddrinfo)
    with pytest.raises(AttachmentFetchError, match="local/private"):
        import_image_from_url(
            "2026/garden-gate",
            "https://example.test/start",
            projects_root=projects_root,
        )
    assert network_calls == ["https://example.test/start"]


def test_url_import_rejects_bad_content_and_oversize(tmp_path: Path, monkeypatch) -> None:
    projects_root, _db_path, _project_dir = create_gate_project(tmp_path)
    _public_dns(monkeypatch)
    png = make_image_bytes("PNG")

    def make_handler(content_type: str, body: bytes, content_length: str | None = None):
        headers = {"content-type": content_type}
        if content_length is not None:
            headers["content-length"] = content_length
        return lambda request: httpx2.Response(200, headers=headers, content=body)

    _mock_httpx_client(monkeypatch, make_handler("text/html", b"<html>no</html>"))
    with pytest.raises(AttachmentFetchError, match="supported raster image"):
        import_image_from_url(
            "2026/garden-gate", "https://example.test/page", projects_root=projects_root
        )

    _mock_httpx_client(monkeypatch, make_handler("image/svg+xml", b"<svg></svg>"))
    with pytest.raises(AttachmentFetchError, match="supported raster image"):
        import_image_from_url(
            "2026/garden-gate", "https://example.test/vector.svg", projects_root=projects_root
        )

    _mock_httpx_client(
        monkeypatch,
        make_handler("image/png", png, content_length=str(attachments.MAX_IMAGE_BYTES + 1)),
    )
    with pytest.raises(AttachmentFetchError, match="10 MB"):
        import_image_from_url(
            "2026/garden-gate", "https://example.test/huge.png", projects_root=projects_root
        )

    monkeypatch.setattr(attachments, "MAX_IMAGE_BYTES", 32)
    _mock_httpx_client(
        monkeypatch,
        lambda request: httpx2.Response(
            200,
            headers={"content-type": "image/png"},
            content=png,
        ),
    )
    with pytest.raises(AttachmentFetchError, match="10 MB"):
        import_image_from_url(
            "2026/garden-gate", "https://example.test/streamed.png", projects_root=projects_root
        )

    monkeypatch.setattr(attachments, "MAX_IMAGE_BYTES", 10 * 1024 * 1024)
    _mock_httpx_client(
        monkeypatch,
        make_handler("image/png", b"not really a png"),
    )
    with pytest.raises(AttachmentError, match="Unsupported or invalid"):
        import_image_from_url(
            "2026/garden-gate", "https://example.test/fake.png", projects_root=projects_root
        )


def test_url_import_redirect_loop_and_http_error(tmp_path: Path, monkeypatch) -> None:
    projects_root, _db_path, _project_dir = create_gate_project(tmp_path)
    _public_dns(monkeypatch)

    def loop_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": "/loop"})

    _mock_httpx_client(monkeypatch, loop_handler)
    with pytest.raises(AttachmentFetchError, match="Too many redirects"):
        import_image_from_url(
            "2026/garden-gate", "https://example.test/loop", projects_root=projects_root
        )

    _mock_httpx_client(
        monkeypatch,
        lambda request: httpx2.Response(404, headers={"content-type": "text/plain"}),
    )
    with pytest.raises(AttachmentFetchError, match="HTTP 404"):
        import_image_from_url(
            "2026/garden-gate", "https://example.test/missing.png", projects_root=projects_root
        )
