from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import socket
import stat
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from aiohttp import ClientSession, UnixConnector
from aiohttp.test_utils import TestClient, TestServer
import pytest

@pytest.fixture
def publication():
    # test_bot installs process-wide stubs at collection. Use real modules here.
    with patch.dict(sys.modules):
        for name in ("ebooklib", "ebooklib.epub", "dropbox_module", "epub_functions", "publish_http"):
            sys.modules.pop(name, None)
        import publish_http

        yield publish_http, sys.modules["dropbox_module"]


TOKEN = "fixture-only-token-that-is-not-secret"
PAYLOAD = {
    "title": "Смета <2026> & условия",
    "request_id": "test-001",
    "markdown": """# Итог

Стоимость 124 000 ₽ при условии оплаты до 8 мая.
[Договор](https://example.test/a?x=1&y=2)

- проверить сроки
- сравнить суммы

```python
assert total < 125000
```

| Сумма | Статус |
| --- | --- |
| 124000 | готово | сохранить также |

<img src="https://example.test/remote"/>
""",
}


@pytest.mark.asyncio
async def test_publication_epub_repeat_and_http_guards(monkeypatch, publication):
    publish_http, _ = publication
    objects = {}
    local_paths = []
    identifiers = {}

    def upload(path, name, *, confirmed):
        assert confirmed
        path = Path(path)
        local_paths.append(path)
        with ZipFile(path) as book:
            assert book.testzip() is None
            assert book.read("mimetype") == b"application/epub+zip"
            for member in book.namelist():
                if member.endswith((".xml", ".xhtml", ".opf", ".ncx")):
                    ET.fromstring(book.read(member))
            package = ET.fromstring(book.read("EPUB/content.opf"))
            identifier = package.findtext(".//{http://purl.org/dc/elements/1.1/}identifier")
            identifiers[name] = identifier
            manifest = {
                item.get("id"): item.get("href")
                for item in package.findall(".//{*}manifest/{*}item")
            }
            spine = package.findall(".//{*}spine/{*}itemref")
            assert [manifest[item.get("idref")] for item in spine] == ["content.xhtml"]
            chapter = ET.fromstring(book.read("EPUB/content.xhtml"))
            assert chapter.find(".//{*}a") is None
            assert chapter.find(".//{*}img") is None
            assert len(chapter.findall(".//{*}li")) == 2
            assert chapter.find(".//{*}table").get("border") == "1"
            assert chapter.find(".//{*}td").get("bgcolor") == "#E8E8E8"
            text = "".join(chapter.itertext())
            assert "https://" not in text and "example.test" not in text
            for expected in ("Итог", "124 000 ₽", "до 8 мая", "Договор",
                             "assert total < 125000", "Сумма", "Статус",
                             "124000", "готово", "сохранить также"):
                assert expected in text
        objects[name] = path.read_bytes()
        return True

    monkeypatch.setattr(publish_http, "upload_to_dropbox", upload)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    async with TestClient(TestServer(publish_http.create_app(TOKEN))) as client:
        route = "/internal/publish"
        assert (await client.post(route, json=PAYLOAD)).status == 401
        oversized = dict(PAYLOAD, markdown="я" * publish_http.MAX_BODY)
        with BytesIO(json.dumps(oversized, ensure_ascii=False).encode()) as body:
            headers = {**auth, "Content-Type": "application/json"}
            assert (await client.post(route, data=body, headers=headers)).status == 413
        assert (await client.post(route, json=dict(PAYLOAD, request_id="../a"), headers=auth)).status == 400
        assert not objects
        results = []
        for request_id in ("test-001", "test-002", "test-001"):
            response = await client.post(route, json=dict(PAYLOAD, request_id=request_id), headers=auth)
            assert response.status == 200
            result = await response.json()
            assert result["status"] == "uploaded"
            expected_id = "tg2book-publish-" + sha256(request_id.encode()).hexdigest()
            assert result["filename"] == expected_id + ".epub"
            assert identifiers[result["filename"]] == expected_id
            assert result["bytes"] == len(objects[result["filename"]])
            results.append(result["filename"])
    assert results[0] == results[2] != results[1]
    assert len(set(identifiers.values())) == 2
    assert all(not path.parent.exists() for path in local_paths)


@pytest.mark.parametrize("exit_code,stdout", [(0, b""), (1, "Успешно завершено!".encode()), (None, b"")])
def test_unconfirmed_dropbox_upload_cleans_temp(monkeypatch, publication, exit_code, stdout):
    publish_http, dropbox_module = publication
    paths = []
    monkeypatch.setattr(dropbox_module, "refresh_access_token", lambda *, timeout: TOKEN)

    def run(command, *, env, capture_output, timeout):
        path = Path(command[2])
        paths.append(path)
        assert path.is_file()
        assert TOKEN not in command
        assert env["TG2BOOK_LOADER_ACCESS_TOKEN"] == TOKEN
        assert command[3] == dropbox_module.DROPBOX_FOLDER + path.name
        assert timeout == 20 and capture_output
        if exit_code is None:
            raise subprocess.TimeoutExpired(command, timeout)
        return SimpleNamespace(returncode=exit_code, stdout=stdout)

    monkeypatch.setattr(dropbox_module.subprocess, "run", run)
    assert publish_http.publish(**PAYLOAD) == (502, {"status": "upload_failed"})
    assert len(paths) == 1 and not paths[0].parent.exists()


def test_confirmed_loader_exit(monkeypatch, publication, tmp_path):
    _, dropbox_module = publication
    path = tmp_path / "test.epub"
    path.touch()
    monkeypatch.setattr(dropbox_module, "refresh_access_token", lambda *, timeout: TOKEN)
    monkeypatch.setattr(dropbox_module.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout="[LOADER] Успешно завершено!".encode(),
    ))
    assert dropbox_module.upload_to_dropbox(str(path), confirmed=True)


@pytest.mark.asyncio
async def test_human_names_require_header_opt_in(monkeypatch, publication):
    publish_http, _ = publication
    calls = []

    def upload_publication(path, legacy_name, *, title, identifier=None, verified_sha256=None):
        calls.append((Path(path).name, legacy_name, title, identifier, verified_sha256))
        assert identifier == legacy_name.removesuffix(".epub")
        assert verified_sha256 is None
        return "2026-01-02 — Смета 2026 условия.epub", 4321

    monkeypatch.setattr(publish_http, "upload_publication_to_dropbox", upload_publication)
    auth = {"Authorization": f"Bearer {TOKEN}", "X-Reader-Filename-V2": "1"}
    async with TestClient(TestServer(publish_http.create_app(TOKEN))) as client:
        response = await client.post("/internal/publish", json=PAYLOAD, headers=auth)
        assert response.status == 200
        result = await response.json()
    expected_id = "tg2book-publish-" + sha256(PAYLOAD["request_id"].encode()).hexdigest()
    assert result == {
        "status": "uploaded",
        "filename": "2026-01-02 — Смета 2026 условия.epub",
        "bytes": 4321,
        "publication_id": expected_id,
        "title": PAYLOAD["title"],
    }
    assert calls == [(expected_id + ".epub", expected_id + ".epub",
                      PAYLOAD["title"], expected_id, None)]


def test_publication_loader_parsing_and_date(monkeypatch, publication, tmp_path):
    _, dropbox_module = publication
    path = tmp_path / "local.epub"
    path.write_bytes(b"book")
    commands = []
    monkeypatch.setattr(dropbox_module, "refresh_access_token", lambda *, timeout: TOKEN)
    monkeypatch.setattr(dropbox_module, "today_iso", lambda: "2026-01-02")

    def run(command, *, env, capture_output, timeout):
        commands.append(command)
        return SimpleNamespace(
            returncode=0,
            stdout=("TG2BOOK_FILENAME=2026-01-02 — Смета.epub\n"
                    "TG2BOOK_BYTES=1234\nУспешно завершено!").encode(),
        )

    monkeypatch.setattr(dropbox_module.subprocess, "run", run)
    assert dropbox_module.upload_publication_to_dropbox(
        str(path), "tg2book-publish-x.epub", title="-Смета",
        identifier="tg2book-publish-x") == ("2026-01-02 — Смета.epub", 1234)
    command = commands[0]
    # "--flag=value" form: a title starting with "-" must not become an option.
    assert "--publication-date=2026-01-02" in command
    assert "--publication-title=-Смета" in command
    assert "--epub-identifier=tg2book-publish-x" in command
    assert "--publication-legacy-name=tg2book-publish-x.epub" in command
    assert TOKEN not in command

    def run_bad(command, *, env, capture_output, timeout):
        return SimpleNamespace(
            returncode=0,
            stdout=("TG2BOOK_FILENAME=../escape.epub\n"
                    "TG2BOOK_BYTES=1\nУспешно завершено!").encode(),
        )

    monkeypatch.setattr(dropbox_module.subprocess, "run", run_bad)
    assert dropbox_module.upload_publication_to_dropbox(
        str(path), "tg2book-publish-x.epub", title="Смета",
        identifier="tg2book-publish-x") is None


@pytest.mark.asyncio
async def test_listener_disabled_by_default(monkeypatch, publication):
    publish_http, _ = publication
    monkeypatch.delenv("TG2BOOK_PUBLISH_ENABLED", raising=False)
    monkeypatch.setenv("TG2BOOK_PUBLISH_BIND", "127.0.0.1")
    monkeypatch.setattr(publish_http.web, "AppRunner", lambda *a, **k: pytest.fail("listener started"))
    async with publish_http.publication_listener():
        pass


@pytest.fixture
def socket_path(monkeypatch, publication, tmp_path):
    publish_http, _ = publication
    directory = tmp_path / "socket"
    directory.mkdir()
    directory.chmod(0o2750)
    monkeypatch.setattr(publish_http, "SOCKET_DIR", directory)
    monkeypatch.setenv("TG2BOOK_PUBLISH_ENABLED", "1")
    monkeypatch.setenv("TG2BOOK_PUBLISH_TOKEN", TOKEN)
    return directory / "publish.sock"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "symlink", "active"])
async def test_listener_refuses_existing_entry(publication, socket_path, kind):
    publish_http, _ = publication
    with socket.socket(socket.AF_UNIX) as active:
        if kind == "file":
            socket_path.write_text("keep")
        elif kind == "symlink":
            socket_path.symlink_to("missing")
        else:
            active.bind(str(socket_path))
            active.listen()
        original = socket_path.lstat()
        with pytest.raises((ValueError, RuntimeError)):
            async with publish_http.publication_listener():
                pytest.fail("unexpected listener")
        assert socket_path.lstat().st_ino == original.st_ino


@pytest.mark.asyncio
async def test_listener_reclaims_stale_socket_and_locks_directory(publication, socket_path):
    publish_http, _ = publication
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(socket_path))
    async with publish_http.publication_listener():
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o660
        async with ClientSession(connector=UnixConnector(path=str(socket_path))) as client:
            response = await client.post("http://reader/internal/publish", json=PAYLOAD)
            assert response.status == 401
        with pytest.raises(BlockingIOError):
            async with publish_http.publication_listener():
                pytest.fail("second producer started")
    assert not socket_path.exists()
    async with publish_http.publication_listener():
        assert socket_path.is_socket()
    assert not socket_path.exists()


def test_cyrillic_cover_loads_system_regular_and_bold(publication):
    from PIL import Image, ImageFont

    converter = sys.modules["epub_functions"]
    for bold, style in ((False, "Book"), (True, "Bold")):
        font = converter._load_font(56, bold=bold)
        assert isinstance(font, ImageFont.FreeTypeFont)
        assert font.getname() == ("DejaVu Sans", style)
        assert Path(font.path).parent == Path(converter.DEJAVU_DIR)
        assert bytes(font.getmask("Ж")) != bytes(font.getmask("Я"))
    cover = converter._render_text_cover_png("Проверка кириллической обложки", "История науки")
    assert Image.open(BytesIO(cover)).size == (1200, 1800)


def test_telegram_builder_keeps_live_v3_layout(publication, tmp_path):
    publish_http, _ = publication
    path = tmp_path / "telegram.epub"
    publish_http.create_epub(
        "Пример", "Автор",
        "<table><tr><th>Тариф</th></tr><tr><td>12 ₽</td></tr></table>"
        "<pre><code>count &lt; 12</code></pre>",
        str(path),
        source_url="https://example.test/post",
    )
    with ZipFile(path) as book:
        chapter = ET.fromstring(book.read("EPUB/content.xhtml"))
        tables = chapter.findall(".//{*}table")
        assert [table.get("border") for table in tables] == ["1", "1"]
        assert tables[0].find(".//{*}td").text == "12 ₽"
        assert tables[1].find(".//{*}td").get("bgcolor") == "#E8E8E8"
        assert tables[1].find(".//{*}code").text == "count < 12"
        assert chapter.find(".//{*}link").get("href") == "style/nav.css"
        assert chapter.find(".//{*}a").get("href") == "https://example.test/post"
def test_markdown_tables_survive_epub(publication, tmp_path):
    converter, _ = publication
    source = '''| Name | Amount |
| :--- | ---: |
| **Bold** | [link](https://example.test/) | extra |
| escaped \\| pipe | `code` |
| empty | |

| A | B | C | D | E |
|---|---|---|---|---|
| 1 | 2 | 3 | 4 | 5 |

| A | B | C | D | E | F |
|---|---|---|---|---|---|
| alpha | **beta** | gamma | delta | epsilon | [zeta](https://example.test/) |

```
| code | block |
| --- | --- |
```
'''
    markup = converter.render_markdown(source)
    assert '<table>' in markup
    path = tmp_path / 'tables.epub'
    converter.create_epub('Таблицы', 'test', markup, str(path), include_cover=False)
    with ZipFile(path) as book:
        root = ET.fromstring(book.read('EPUB/content.xhtml'))
    text = ''.join(root.itertext())
    for value in ('Bold', 'extra', 'escaped | pipe', 'code', 'alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta'):
        assert value in text
    assert len(root.findall('.//{*}table')) == 3  # two data tables and code panel
    assert root.find('.//{*}strong') is not None
    assert root.find('.//{*}a') is None
    assert 'https://' not in text and 'example.test' not in text
    assert 'link' in text and 'zeta' in text
    assert root.find('.//{*}pre') is not None


def test_table_cells_and_alignment(publication, tmp_path):
    converter, _ = publication
    source = ("| A | B |\n| :--- | ---: |\n"
              "| *first* | `a\\|b` | **extra** |\n"
              "| empty | |\n\n"
              "> | X | Y |\n> |---|---|\n> | x | y | surplus |\n")
    path = tmp_path / 'cells.epub'
    converter.create_epub('test', 'test', converter.render_markdown(source), str(path), include_cover=False)
    with ZipFile(path) as book:
        root = ET.fromstring(book.read('EPUB/content.xhtml'))
    tables = root.findall('.//{*}table')
    assert len(tables) == 2
    for table in tables:
        assert all(table.get(k) == v for k, v in
                   [('border', '1'), ('cellpadding', '4'), ('cellspacing', '0'), ('width', '100%')])
    rows = tables[0].findall('.//{*}tr')
    assert [len(row) for row in rows] == [2, 3, 2]
    assert rows[0][0].get('style') == 'text-align:left'
    assert rows[0][1].get('style') == 'text-align:right'
    assert rows[1][1].find('{*}code').text == 'a|b'
    assert rows[1][2].find('{*}strong').text == 'extra'
    assert ''.join(rows[2][1].itertext()) == ''
    assert 'surplus' in ''.join(tables[1].itertext())
