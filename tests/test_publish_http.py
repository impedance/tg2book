from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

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
            assert next(chapter.iterfind(".//{*}a")).get("href") == "https://example.test/a?x=1&y=2"
            assert chapter.find(".//{*}img") is None
            assert len(chapter.findall(".//{*}li")) == 2
            assert chapter.find(".//{*}table").get("border") == "1"
            assert chapter.find(".//{*}td").get("bgcolor") == "#E8E8E8"
            text = "".join(chapter.itertext())
            for expected in ("Итог", "124 000 ₽", "до 8 мая", "assert total < 125000",
                             "Сумма", "Статус", "124000", "готово", "сохранить также"):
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
async def test_listener_disabled_and_public_bind_refused(monkeypatch, publication):
    publish_http, _ = publication
    monkeypatch.delenv("TG2BOOK_PUBLISH_BIND", raising=False)
    monkeypatch.setattr(publish_http.web, "AppRunner", lambda *a, **k: pytest.fail("listener started"))
    async with publish_http.publication_listener():
        pass
    monkeypatch.setenv("TG2BOOK_PUBLISH_BIND", "0.0.0.0")
    with pytest.raises(ValueError):
        async with publish_http.publication_listener():
            pass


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
