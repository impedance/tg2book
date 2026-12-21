from hashlib import sha256
import importlib.util
import importlib
import sys
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
import pytest

import publish_http
import ready_epub


def make_epub(extra_path=None, *, duplicate_package=False, title="Fixture",
              identifier="urn:fixture-book"):
    stream = BytesIO()
    resources = {
        "chapter.xhtml": ("application/xhtml+xml", b"""<html xmlns="http://www.w3.org/1999/xhtml">
            <head><title>Fixture</title><link rel="stylesheet" href="style.css"/></head>
            <body><table><tr><td>Unicode</td></tr></table><img src="diagram.svg" alt="Diagram"/>
            <img src="cover.png" alt="Cover"/><img src="photo.jpg" alt="Photo"/></body></html>"""),
        "diagram.svg": ("image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="8"/></svg>'),
        "style.css": ("text/css", b"table { border-collapse: collapse }"),
    }
    for name, fmt in (("cover.png", "PNG"), ("photo.jpg", "JPEG")):
        image = BytesIO()
        Image.new("RGB", (4, 4), "blue").save(image, format=fmt)
        resources[name] = (f"image/{fmt.lower()}", image.getvalue())
    manifest = "".join(
        f'<item id="item{i}" href="{name}" media-type="{kind}"/>'
        for i, (name, (kind, _)) in enumerate(resources.items())
    )
    with ZipFile(stream, "w", ZIP_DEFLATED) as z:
        z.writestr("mimetype", ready_epub.MIMETYPE, compress_type=ZIP_STORED)
        rootfile = '<rootfile full-path="Book/content.opf" media-type="application/oebps-package+xml"/>'
        if duplicate_package:
            rootfile += rootfile
        z.writestr("META-INF/container.xml", f"""<container xmlns="{ready_epub.CONTAINER[1:-1]}">
            <rootfiles>{rootfile}</rootfiles></container>""")
        z.writestr("Book/content.opf", f"""<package xmlns="{ready_epub.OPF[1:-1]}">
            <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
            <dc:identifier>{identifier}</dc:identifier><dc:title>{title}</dc:title>
            </metadata><manifest>{manifest}</manifest><spine><itemref idref="item0"/></spine></package>""")
        for name, (_, data) in resources.items():
            z.writestr("Book/" + name, data)
        if extra_path:
            z.writestr(extra_path, b"extra")
    return stream.getvalue()


@pytest.mark.asyncio
async def test_ready_epub_endpoint_preserves_bytes_and_checks_input(monkeypatch):
    book = make_epub()
    digest = sha256(book).hexdigest()
    filename = f"tg2book-ready-{digest}.epub"
    calls = []

    def upload(path, name, *, confirmed, verified_sha256):
        assert Path(path).read_bytes() == book
        assert name == filename and confirmed and verified_sha256 == digest
        calls.append(Path(path))
        return True

    monkeypatch.setattr(ready_epub, "upload_to_dropbox", upload)
    headers = {"Authorization": "Bearer test", "Content-Type": "application/epub+zip",
               "X-EPUB-SHA256": digest}
    async with TestClient(TestServer(publish_http.create_app("test"))) as client:
        for _ in range(2):
            async with client.post("/internal/publish-epub", data=book, headers=headers) as res:
                assert res.status == 200
                assert await res.json() == {
                    "status": "uploaded", "filename": filename, "bytes": len(book), "sha256": digest,
                }
        for data, overrides, status in (
            (book, {"Authorization": "Bearer wrong"}, 401),
            (book, {"X-EPUB-SHA256": "0" * 64}, 400),
            (b"\x00" * (ready_epub.MAX_EPUB + 1), {}, 413),
            (b"not an epub", {"X-EPUB-SHA256": sha256(b"not an epub").hexdigest()}, 400),
        ):
            async with client.post("/internal/publish-epub", data=data,
                                   headers={**headers, **overrides}) as res:
                assert res.status == status
    assert len(calls) == 2 and not any(path.exists() for path in calls)


@pytest.mark.asyncio
async def test_ready_epub_human_names_use_opf_title(monkeypatch):
    book = make_epub(title="Моя книга", identifier="urn:my-book")
    digest = sha256(book).hexdigest()
    calls = []

    def upload_publication(path, legacy_name, *, title, identifier=None,
                           verified_sha256=None):
        assert Path(path).read_bytes() == book
        assert legacy_name == f"tg2book-ready-{digest}.epub"
        assert verified_sha256 == digest
        # The arbitrary OPF dc:identifier must not become the identity.
        assert identifier is None
        calls.append((title, identifier))
        return "2026-01-02 — Моя книга.epub", len(book)

    monkeypatch.setattr(ready_epub, "upload_publication_to_dropbox", upload_publication)
    assert ready_epub.epub_title(book) == "Моя книга"
    assert ready_epub.epub_identifier(book) == "urn:my-book"
    headers = {"Authorization": "Bearer test", "Content-Type": "application/epub+zip",
               "X-EPUB-SHA256": digest, "X-Reader-Filename-V2": "1"}
    async with TestClient(TestServer(publish_http.create_app("test"))) as client:
        async with client.post("/internal/publish-epub", data=book, headers=headers) as res:
            assert res.status == 200
            assert await res.json() == {
                "status": "uploaded", "filename": "2026-01-02 — Моя книга.epub",
                "bytes": len(book), "sha256": digest,
                "title": "Моя книга", "publication_id": digest,
            }
    assert calls == [("Моя книга", None)]


def test_refuse_unsafe_entry():
    with pytest.raises(ValueError):
        ready_epub.validate_epub(make_epub("../outside"))


def test_refuse_duplicate_packages():
    with pytest.raises(ValueError, match="Invalid EPUB package list"):
        ready_epub.validate_epub(make_epub(duplicate_package=True))


def test_dropbox_integrity_and_deduplication(monkeypatch):
    monkeypatch.delitem(sys.modules, "dropbox", raising=False)
    dropbox = importlib.import_module("dropbox")
    import dropbox.files  # noqa: F401  (reimport after delitem needs the submodule bound)
    dropbox.files = sys.modules["dropbox.files"]
    spec = importlib.util.spec_from_file_location(
        "dropbox_loader", Path(__file__).resolve().parents[1] / "dropbox-loader.py",
    )
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    block = b"a" * (4 << 20)
    tail = b"b"
    data = block + tail
    digest = sha256(data).hexdigest()
    content_hash = sha256(sha256(block).digest() + sha256(tail).digest()).hexdigest()
    name = "/Books/fixture.epub"
    metadata = dropbox.files.FileMetadata(
        size=len(data), path_lower=name.lower(), content_hash=content_hash,
    )
    dbx = Mock()
    dbx.files_upload.return_value = metadata
    assert loader.upload_verified(dbx, data, name, digest)
    dbx.files_upload.assert_called_once_with(
        data, name, mode=dropbox.files.WriteMode.add, autorename=False, content_hash=content_hash,
    )
    # Dropbox returns the same metadata for identical bytes in add mode.
    assert loader.upload_verified(dbx, data, name, digest)
    dbx.files_get_metadata.assert_not_called()
    metadata.content_hash = "0" * 64
    assert not loader.upload_verified(dbx, data, name, digest)
    assert not loader.upload_verified(dbx, data, name, "0" * 64)
