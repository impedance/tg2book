import importlib.util
import sys
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_STORED, ZipFile

import pytest

from publication_names import (
    FALLBACK_TITLE,
    core_matches_title,
    human_filename,
    parse_human_filename,
    sanitize_filename_title,
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load_loader():
    # test_bot installs a stub `dropbox` module at collection time; the
    # loader must bind the real SDK module (WriteMode.add), then restore.
    saved = {key: sys.modules.pop(key) for key in list(sys.modules)
             if key == "dropbox" or key.startswith("dropbox.")}
    try:
        import dropbox  # noqa: F401

        spec = importlib.util.spec_from_file_location(
            "dropbox_loader_names", ROOT / "dropbox-loader.py")
        loader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loader)
        return loader
    finally:
        for key in [k for k in list(sys.modules)
                    if k == "dropbox" or k.startswith("dropbox.")]:
            del sys.modules[key]
        sys.modules.update(saved)


LOADER = load_loader()


@pytest.mark.parametrize("raw,expected", [
    ("Смета и условия", "Смета и условия"),
    ("  много   пробелов\tи\nпереводов  ", "много пробелов и переводов"),
    ('a/b\\c:d*e?f"g<h>i|j', "a b c d e f g h i j"),
    ("...точки...", "точки"),
    ("", FALLBACK_TITLE),
    ("   ", FALLBACK_TITLE),
    ("???", FALLBACK_TITLE),
    ("\x00\x1f\x7f", FALLBACK_TITLE),
    ("CON", "CON_"),
    ("com1", "com1_"),
    ("Обычное.con", "Обычное.con"),
    ("Эмодзи 📖 и ₽", "Эмодзи 📖 и ₽"),
    ("Заголовок — с тире", "Заголовок — с тире"),
])
def test_sanitize_filename_title(raw, expected):
    assert sanitize_filename_title(raw) == expected
    # Sanitized stems are fixed points (used by filename parsing).
    assert sanitize_filename_title(expected) == expected


def test_human_filename_format_and_collision():
    from publication_names import collision_filename

    assert human_filename("2026-01-02", "Смета", "abcdef12") == "2026-01-02 — Смета.epub"
    assert collision_filename("2026-01-02", "Смета", "abcdef12") == \
        "2026-01-02 — Смета-abcdef12.epub"
    assert collision_filename("2026-01-02", "Смета", "abcdef12", counter=2) == \
        "2026-01-02 — Смета-abcdef12 — 2.epub"
    assert human_filename("2026-01-02", "", "abcdef12") == \
        f"2026-01-02 — {FALLBACK_TITLE}.epub"


def test_human_filename_truncation_keeps_identity():
    from publication_names import collision_filename

    title = "Я" * 200
    name = human_filename("2026-01-02", title, "0123abcd")
    assert len(name.encode("utf-8")) <= 255
    assert name.endswith("-0123abcd.epub")
    parsed = parse_human_filename(name)
    assert parsed and core_matches_title(parsed[1], title, "0123abcd")
    longer = collision_filename("2026-01-02", title, "0123abcd", counter=2)
    assert len(longer.encode("utf-8")) <= 255 and longer.endswith("-0123abcd — 2.epub")


def test_parse_human_filename_rejects_foreign_shapes():
    assert parse_human_filename("tg2book-ready-" + "0" * 64 + ".epub") is None
    assert parse_human_filename("2026-13-02 — Смета.epub") is None
    assert parse_human_filename("2026-01-02 — Смета?.epub") is None
    assert parse_human_filename("2026-01-02 — .epub") is None
    parsed = parse_human_filename("2026-01-02 — Смета — 2.epub")
    assert parsed == ("2026-01-02", "Смета — 2", "Смета", 2)
    parsed = parse_human_filename("2026-01-02 — А — 2.epub")
    assert parsed[1] == "А — 2" and core_matches_title(parsed[1], "А — 2", "unused0")


def make_epub(identifier, title="Смета", comment=b""):
    stream = BytesIO()
    with ZipFile(stream, "w") as book:
        book.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        book.writestr("META-INF/container.xml",
                      '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                      '<rootfiles><rootfile full-path="Book/content.opf"/></rootfiles></container>')
        book.writestr("Book/content.opf",
                      '<package xmlns="http://www.idpf.org/2007/opf"><metadata>'
                      '<dc:identifier xmlns:dc="http://purl.org/dc/elements/1.1/">'
                      f"{identifier}</dc:identifier>"
                      '<dc:title xmlns:dc="http://purl.org/dc/elements/1.1/">'
                      f"{title}</dc:title></metadata></package>".replace("dc:", "dc:"))
        book.writestr("Book/content.xhtml", "<html/>")
        if comment:
            book.comment = comment
    return stream.getvalue()


class ConflictReason:
    def is_conflict(self):
        return True


class FakeUploadError:
    def is_path(self):
        return True

    def get_path(self):
        return SimpleNamespace(reason=ConflictReason())


class FakeConflict(Exception):
    error = FakeUploadError()


class Entry:
    def __init__(self, name, data, folder="/Apps/Dropbox PocketBook/from-bot/"):
        self.name = name
        self.path_display = folder + name
        self.path_lower = self.path_display.lower()
        self.size = len(data)
        self.content_hash = LOADER.dropbox_content_hash(data)


class FakeDBX:
    def __init__(self):
        self.files = {}  # path_lower -> (Entry, bytes)
        self.uploads = []
        self.download_failures = set()
        self.lose_next_response = False
        self.conflict_once = False

    def seed(self, name, data):
        entry = Entry(name, data)
        self.files[entry.path_lower] = (entry, data)
        return entry

    def files_list_folder(self, folder, limit=None):
        entries = [entry for entry, _ in self.files.values()]
        return SimpleNamespace(entries=entries, has_more=False, cursor="")

    def files_list_folder_continue(self, cursor):  # pragma: no cover
        raise AssertionError("no pagination expected")

    def files_download(self, path_lower):
        if path_lower in self.download_failures:
            raise RuntimeError("download failed")
        entry, data = self.files[path_lower]
        return entry, SimpleNamespace(content=data)

    def files_upload(self, data, path, mode=None, autorename=None, content_hash=None):
        self.uploads.append(path)
        entry = Entry(path.rsplit("/", 1)[-1], data, folder=path.rsplit("/", 1)[0] + "/")
        if self.conflict_once:
            self.conflict_once = False
            self.files[entry.path_lower] = (entry, b"foreign")
            raise FakeConflict()
        if entry.path_lower in self.files:
            raise FakeConflict()
        self.files[entry.path_lower] = (entry, data)
        if self.lose_next_response:
            self.lose_next_response = False
            raise RuntimeError("response lost after write")
        return entry


FOLDER = "/Apps/Dropbox PocketBook/from-bot/"
IDENT_A = "tg2book-publish-" + "a" * 64


def test_first_upload_uses_human_name_and_add_mode():
    dbx = FakeDBX()
    data = make_epub(IDENT_A)
    result = LOADER.upload_publication(
        dbx, data, FOLDER, title="Смета", date_part="2026-01-02",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub")
    assert result == ("2026-01-02 — Смета.epub", len(data))
    assert dbx.uploads == [FOLDER + "2026-01-02 — Смета.epub"]


def test_repeat_next_day_and_changed_bytes_returns_first_name():
    dbx = FakeDBX()
    first = LOADER.upload_publication(
        dbx, make_epub(IDENT_A), FOLDER, title="Смета", date_part="2026-01-02",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub")
    again_data = make_epub(IDENT_A, comment=b"rebuilt zip differs")
    repeat = LOADER.upload_publication(
        dbx, again_data, FOLDER, title="Смета", date_part="2026-01-05",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub")
    assert repeat == first == ("2026-01-02 — Смета.epub", len(make_epub(IDENT_A)))
    assert len(dbx.uploads) == 1


def test_lost_response_after_write_resolves_on_retry():
    dbx = FakeDBX()
    dbx.lose_next_response = True
    data = make_epub(IDENT_A)
    assert LOADER.upload_publication(
        dbx, data, FOLDER, title="Смета", date_part="2026-01-02",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub") is None
    assert LOADER.upload_publication(
        dbx, data, FOLDER, title="Смета", date_part="2026-01-03",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub") == \
        ("2026-01-02 — Смета.epub", len(data))
    assert len(dbx.uploads) == 1


def test_collision_never_overwrites_and_is_case_insensitive():
    dbx = FakeDBX()
    ident_b = "tg2book-publish-" + "b" * 64
    ident_c = "tg2book-publish-" + "c" * 64
    first = LOADER.upload_publication(
        dbx, make_epub(IDENT_A), FOLDER, title="Смета", date_part="2026-01-02",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub")
    # Same title, different case in the incoming title: Dropbox paths are
    # case-insensitive, so this must suffix rather than overwrite.
    second = LOADER.upload_publication(
        dbx, make_epub(ident_b), FOLDER, title="СМЕТА", date_part="2026-01-02",
        identifier=ident_b, legacy_name=ident_b + ".epub")
    third = LOADER.upload_publication(
        dbx, make_epub(ident_c), FOLDER, title="Смета", date_part="2026-01-02",
        identifier=ident_c, legacy_name=ident_c + ".epub")
    assert first[0] == "2026-01-02 — Смета.epub"
    # Deterministic per-publication suffix from its identifier hash.
    assert second[0] == "2026-01-02 — СМЕТА-bbbbbbbb.epub"
    assert third[0] == "2026-01-02 — Смета-cccccccc.epub"
    assert len(dbx.files) == 3
    # Repeats resolve through their own suffix without scanning foreign
    # same-title files by download: no extra uploads happen.
    uploads = len(dbx.uploads)
    assert LOADER.upload_publication(
        dbx, make_epub(ident_c), FOLDER, title="Смета", date_part="2026-01-09",
        identifier=ident_c, legacy_name=ident_c + ".epub") == third
    assert len(dbx.uploads) == uploads


def test_typed_conflict_race_re_resolves_to_suffix():
    dbx = FakeDBX()
    dbx.conflict_once = True
    data = make_epub(IDENT_A)
    result = LOADER.upload_publication(
        dbx, data, FOLDER, title="Смета", date_part="2026-01-02",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub")
    assert result == ("2026-01-02 — Смета-aaaaaaaa.epub", len(data))


def test_legacy_markdown_found_only_by_identifier():
    dbx = FakeDBX()
    data = make_epub(IDENT_A)
    dbx.seed(IDENT_A + ".epub", data)
    assert LOADER.upload_publication(
        dbx, make_epub(IDENT_A, comment=b"x"), FOLDER, title="Смета",
        date_part="2026-01-02", identifier=IDENT_A,
        legacy_name=IDENT_A + ".epub") == (IDENT_A + ".epub", len(data))
    assert dbx.uploads == []
    # A squatter at the legacy name with another identifier is not returned.
    dbx2 = FakeDBX()
    dbx2.seed(IDENT_A + ".epub", make_epub("tg2book-publish-" + "z" * 64))
    result = LOADER.upload_publication(
        dbx2, data, FOLDER, title="Смета", date_part="2026-01-02",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub")
    assert result == ("2026-01-02 — Смета.epub", len(data))


def test_ready_sha_match_without_identifier():
    dbx = FakeDBX()
    data = make_epub("urn:ready")
    digest = sha256(data).hexdigest()
    dbx.seed("2025-12-31 — Старая дата.epub", make_epub("urn:other"))
    legacy = f"tg2book-ready-{digest}.epub"
    dbx.seed(legacy, data)
    assert LOADER.upload_publication(
        dbx, data, FOLDER, title="Смета", date_part="2026-01-02",
        verified_sha256=digest, legacy_name=legacy) == (legacy, len(data))
    assert dbx.uploads == []
    # Legacy name squatted by different bytes: content_hash check rejects it
    # and the human name is used instead.
    dbx2 = FakeDBX()
    dbx2.seed(legacy, make_epub("urn:other"))
    assert LOADER.upload_publication(
        dbx2, data, FOLDER, title="Смета", date_part="2026-01-02",
        verified_sha256=digest, legacy_name=legacy) == \
        ("2026-01-02 — Смета.epub", len(data))


def test_ready_same_title_and_identifier_different_bytes_not_matched():
    # Different EPUB editions routinely keep one dc:identifier; for ready
    # publications the verified SHA/content_hash is the only identity.
    dbx = FakeDBX()
    first_data = make_epub("urn:same-book", title="Смета")
    second_data = make_epub("urn:same-book", title="Смета", comment=b"new edition")
    first_digest = sha256(first_data).hexdigest()
    second_digest = sha256(second_data).hexdigest()
    first = LOADER.upload_publication(
        dbx, first_data, FOLDER, title="Смета", date_part="2026-01-02",
        verified_sha256=first_digest, identifier="urn:same-book",
        legacy_name=f"tg2book-ready-{first_digest}.epub")
    second = LOADER.upload_publication(
        dbx, second_data, FOLDER, title="Смета", date_part="2026-01-02",
        verified_sha256=second_digest, identifier="urn:same-book",
        legacy_name=f"tg2book-ready-{second_digest}.epub")
    assert first == ("2026-01-02 — Смета.epub", len(first_data))
    assert second == (f"2026-01-02 — Смета-{second_digest[:8]}.epub", len(second_data))
    # And the identical bytes still dedup by content hash alone.
    assert LOADER.upload_publication(
        dbx, second_data, FOLDER, title="Смета", date_part="2026-01-07",
        verified_sha256=second_digest, identifier="urn:same-book",
        legacy_name=f"tg2book-ready-{second_digest}.epub") == second


def test_publication_writes_use_fresh_single_attempt_client(monkeypatch, tmp_path):
    store = FakeDBX()
    clients = []

    class FakeClient:
        def __init__(self, token, session=None, **kwargs):
            self.session = session
            clients.append(self)

        def files_list_folder(self, folder, limit=None):
            return store.files_list_folder(folder, limit=limit)

        def files_download(self, path_lower):
            return store.files_download(path_lower)

        def files_upload(self, data, path, **kwargs):
            return store.files_upload(data, path, **kwargs)

    monkeypatch.setattr(LOADER.dropbox, "Dropbox", FakeClient)
    epub = tmp_path / "book.epub"
    epub.write_bytes(make_epub(IDENT_A))
    assert LOADER.upload_file(
        str(epub), FOLDER + "placeholder.epub", "token",
        publication_title="Смета", publication_date="2026-01-02",
        epub_identifier_value=IDENT_A,
        publication_legacy_name=IDENT_A + ".epub")
    read_clients = [c for c in clients if c.session is None]
    write_clients = [c for c in clients if c.session is not None]
    assert len(read_clients) == 1
    assert write_clients and all(
        isinstance(c.session, LOADER.SingleAttemptSession) for c in write_clients)
    assert store.uploads == [FOLDER + "2026-01-02 — Смета.epub"]


def test_candidate_download_failure_fails_closed():
    dbx = FakeDBX()
    entry = dbx.seed("2026-01-02 — Смета.epub", make_epub(IDENT_A))
    dbx.download_failures.add(entry.path_lower)
    assert LOADER.upload_publication(
        dbx, make_epub(IDENT_A), FOLDER, title="Смета", date_part="2026-01-02",
        identifier=IDENT_A, legacy_name=IDENT_A + ".epub") is None
    assert dbx.uploads == []


def test_sdk_dropbox_api_arg_header_is_ascii():
    # Run in a child process: other test modules stub `dropbox` in
    # sys.modules, and importing the real SDK here would pollute them.
    import subprocess

    code = (
        "import json, requests\n"
        "from dropbox import Dropbox\n"
        "captured = {}\n"
        "class FakeSession(requests.Session):\n"
        "    def send(self, request, **kwargs):\n"
        "        captured['arg'] = request.headers.get('Dropbox-API-Arg', '')\n"
        "        response = requests.Response()\n"
        "        response.status_code = 200\n"
        "        response.headers['x-dropbox-request-id'] = 'test'\n"
        "        response.headers['Content-Type'] = 'application/json'\n"
        "        meta = {'name': '2026-01-02 — Смета.epub',"
        " 'path_lower': '/apps/x/2026-01-02 — смета.epub',"
        " 'path_display': '/Apps/X/2026-01-02 — Смета.epub', 'id': 'id:1',"
        " 'client_modified': '2026-01-02T00:00:00Z',"
        " 'server_modified': '2026-01-02T00:00:00Z', 'rev': '012345678',"
        " 'size': 4, 'content_hash': '0' * 64}\n"
        "        response._content = json.dumps(meta).encode()\n"
        "        return response\n"
        "dbx = Dropbox('token', session=FakeSession(), max_retries_on_error=0)\n"
        "metadata = dbx.files_upload(b'data', '/Apps/X/2026-01-02 — Смета.epub')\n"
        "print(metadata.name)\n"
        "print(captured['arg'])\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
        cwd=str(ROOT))
    assert result.returncode == 0, result.stderr
    name, header = result.stdout.splitlines()[-2:]
    import json

    assert name == "2026-01-02 — Смета.epub"
    assert all(ord(char) < 128 for char in header)
    assert json.loads(header)["path"] == "/Apps/X/2026-01-02 — Смета.epub"
    return

