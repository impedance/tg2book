from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from aiohttp.test_utils import TestClient, TestServer
from bs4 import BeautifulSoup
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def publication():
    # test_bot installs process-wide stubs at collection. Use real modules here.
    with patch.dict(sys.modules):
        for name in ("ebooklib", "ebooklib.epub", "dropbox_module", "epub_functions", "publish_http"):
            sys.modules.pop(name, None)
        import publish_http

        yield publish_http, sys.modules["dropbox_module"]


def build_epub(
    *,
    chapter_body=None,
    nav=None,
    ncx=None,
    css=None,
    svg=None,
    manifest_extra="",
    extra_resources=None,
    opf_metadata="",
):
    chapter_body = chapter_body or """<h1 id="top">Отчёт</h1>
<p>Проверено 7 фирм, версия 2.4.1, файл report.pdf, impedance/toolset#315.</p>
<table><tr><th>Компания</th><th>Выручка</th><th>Долг</th><th>Статус</th><th>Шорт-лист</th></tr>
<tr><td>Альфа</td><td>124 000 ₽</td><td>0.5</td><td>проверена</td><td>да</td></tr></table>
<img src="chart.svg" alt="Схема сравнения"/>
<span>К началу</span>"""
    nav = nav or """<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>Содержание</title><link rel="stylesheet" href="style.css"/></head>
<body><nav epub:type="toc"><ol><li><a href="chapter.xhtml#top">Отчёт</a></li></ol></nav></body></html>"""
    ncx = ncx or """<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head><meta name="dtb:uid" content="fixture-book"/></head><docTitle><text>Отчёт</text></docTitle>
<navMap><navPoint id="chapter"><navLabel><text>Отчёт</text></navLabel><content src="chapter.xhtml"/></navPoint></navMap></ncx>"""
    css = css or """@namespace svg url(http://www.w3.org/2000/svg);
@font-face { font-family: Fixture; src: url(book.ttf); }
/* URL in a comment is not a loaded resource: url(https://comment.example.test/x) */
body { font-family: Fixture; background: url(chart.svg); }
"""
    svg = svg or """<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
 width="100" height="100">
<defs><linearGradient id="grad"><stop offset="0" stop-color="#ccc"/></linearGradient>
<path id="shape" d="M0 0h10v10z"/></defs>
<use href="#shape" xlink:href="#shape"/><rect width="25" height="80" fill="url(#grad)"/>
<text x="5" y="95">План</text></svg>"""
    chapter = f"""<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"
 epub:prefix="z3998: http://www.daisy.org/z3998/2012/vocab/structure/#">
<head><title>Отчёт</title><link rel="stylesheet" href="style.css"/></head><body>{chapter_body}</body></html>"""
    resources = {
        "chapter.xhtml": chapter,
        "nav.xhtml": nav,
        "toc.ncx": ncx,
        "style.css": css,
        "chart.svg": svg,
        "book.ttf": "font-fixture",
    }
    if extra_resources:
        resources.update(extra_resources)
    manifest_items = [
        '<item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>',
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
        '<item id="svg" href="chart.svg" media-type="image/svg+xml"/>',
        '<item id="font" href="book.ttf" media-type="font/ttf"/>',
        manifest_extra,
    ]
    opf = f"""<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid"
 prefix="rendition: http://www.idpf.org/vocab/rendition/#">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier id="uid">urn:fixture:offline-book</dc:identifier>
<dc:title>Отчёт</dc:title><dc:language>ru</dc:language>
<dc:source>https://catalog.example.test/record/7</dc:source>
<meta property="dcterms:modified">2026-12-15T00:00:00Z</meta>{opf_metadata}
</metadata><manifest>{''.join(manifest_items)}</manifest>
<spine toc="ncx"><itemref idref="chapter"/></spine></package>"""
    assets = {"chapter.xhtml": chapter, "style.css": css, "chart.svg": svg, "book.ttf": "font-fixture"}
    # Keep manifest resources consistent if a caller supplied a custom nav/ncx body.
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as book:
        book.writestr("mimetype", b"application/epub+zip", compress_type=ZIP_STORED)
        book.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
            '<rootfiles><rootfile full-path="Book/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        book.writestr("Book/content.opf", opf)
        for name, value in resources.items():
            book.writestr("Book/" + name, value.encode() if isinstance(value, str) else value)
    return stream.getvalue()


def test_markdown_rendering_is_offline_safe_and_preserves_substance(publication):
    publish_http, _ = publication
    source = """# Отчёт: https://heading.example.test/path

**Важно:** *см.* [**Договор**](https://link.example.test/a?x=1&y=2).
Ссылка на [Реестр][reg] и автолинк <https://auto.example.test/x>, а также <user@auto.example.test>.

[reg]: https://ref.example.test/r "https://title.example.test/t"

Видимые адреса: https://raw.example.test/a, sub.example.ru/path, www.example.org, user@example.test.
Обычные данные: версия 2.4.1, доля 0.5, 124 000 ₽, report.pdf, src/main.py,
impedance/toolset#315, tg2book-publish-abc.epub, 2026-12-15.

Escaped HTML: <img src="https://rawhtml.example.test/x" alt="Raw"> and
&lt;a href="https://escaped.example.test/x"&gt;ссылка&lt;/a&gt;.

(см. [Договор](https://punct.example.test/a)).

| Компания | Выручка | Долг | Статус | Шорт-лист |
| --- | ---: | ---: | --- | --- |
| **Альфа** | 124 000 ₽ | 0.5 | [проверена](https://cell.example.test/a) | да |
| Бета | 88 400 ₽ | 1.2 | проверена https://cellraw.example.test/x | нет |

```python
assert total < 125000
```

Inline `total < 125000` remains.

![Схема потока заявок](https://image.example.test/flow.png "https://image-title.example.test/t")
"""
    markup = publish_http.render_markdown(source)
    soup = BeautifulSoup(markup, "html.parser")
    visible = soup.get_text(" ", strip=True)
    for forbidden in (
        "http://", "https://", "www.", "example.test", "example.ru", "user@example.test",
        "link.example.test", "auto.example.test", "rawhtml.example.test", "escaped.example.test",
    ):
        assert forbidden not in markup
        assert forbidden not in visible
    assert not soup.find_all("a")
    assert not soup.find_all("img")
    for expected in (
        "Отчёт:", "Важно:", "см.", "Договор", "Реестр", "2.4.1", "0.5",
        "124 000 ₽", "report.pdf", "src/main.py", "impedance/toolset#315",
        "tg2book-publish-abc.epub", "2026-12-15", "Схема потока заявок",
        "assert total < 125000", "total < 125000", "проверена", "ссылка",
    ):
        assert expected in visible
    assert "Raw" in visible
    assert soup.find("strong", string="Договор") is not None
    assert soup.find("strong", string="Альфа") is not None
    assert len(soup.find("table").find_all("tr")) == 3
    assert len(soup.find("table").find_all("tr")[0].find_all(["th", "td"])) == 5


def test_publish_generated_zip_is_offline_safe_and_keeps_local_structure(monkeypatch, publication):
    publish_http, _ = publication
    uploaded = []
    calls = {"count": 0}

    def upload(path, name, *, confirmed):
        calls["count"] += 1
        assert confirmed
        uploaded.append((name, Path(path).read_bytes()))
        return True

    monkeypatch.setattr(publish_http, "upload_to_dropbox", upload)
    markdown = """# Итог https://heading.example.test/x

Стоимость 124 000 ₽. Источник: [Реестр закупок, 15.12.2026](https://example.test/reg).
[Договор](https://example.test/a?x=1&y=2) приложен отдельно.

| Компания | Выручка | Долг | Статус | Шорт-лист |
| --- | ---: | ---: | --- | --- |
| **Альфа** | 124 000 ₽ | 0.5 | [проверена](https://cell.example.test/a) | да |
| Бета | 88 400 ₽ | 1.2 | проверена | нет |

```python
assert total < 125000
```

![Схема потока заявок](https://image.example.test/flow.png)
"""
    status, body = publish_http.publish("Отчёт https://title.example.test/x", markdown, "offline-001")
    assert status == 200 and body["status"] == "uploaded"
    assert calls["count"] == 1
    name, data = uploaded[0]
    assert name == body["filename"] and len(data) == body["bytes"]
    with ZipFile(BytesIO(data)) as book:
        assert book.testzip() is None
        assert book.read("mimetype") == b"application/epub+zip"
        names = set(book.namelist())
        for required in (
            "META-INF/container.xml", "EPUB/content.opf", "EPUB/content.xhtml",
            "EPUB/nav.xhtml", "EPUB/toc.ncx", "EPUB/style/nav.css",
        ):
            assert required in names
        package = ET.fromstring(book.read("EPUB/content.opf"))
        manifest = {item.get("id"): item.get("href") for item in package.findall(".//{*}manifest/{*}item")}
        spine = [manifest[item.get("idref")] for item in package.findall(".//{*}spine/{*}itemref")]
        assert spine == ["content.xhtml"]
        nav = ET.fromstring(book.read("EPUB/nav.xhtml"))
        assert [a.get("href") for a in nav.findall(".//{*}a")] == ["content.xhtml"]
        ncx = ET.fromstring(book.read("EPUB/toc.ncx"))
        assert [content.get("src") for content in ncx.findall(".//{*}content")] == ["content.xhtml"]
        chapter = ET.fromstring(book.read("EPUB/content.xhtml"))
        raw = book.read("EPUB/content.xhtml").decode()
        text = "".join(chapter.itertext())
        for forbidden in ("example.test", "mailto:"):
            assert forbidden not in raw and forbidden not in text
        for element in chapter.iter():
            for attr, value in element.attrib.items():
                if attr.lower() == "xmlns" or attr.lower().startswith("xmlns:") or attr.endswith("}prefix"):
                    continue
                assert "http://" not in value and "https://" not in value and "example.test" not in value
        assert chapter.find(".//{*}a") is None
        assert chapter.find(".//{*}img") is None
        assert chapter.find(".//{*}table") is not None
        assert len(chapter.findall(".//{*}tr")[0]) == 5
        assert chapter.find(".//{*}pre") is not None
        for expected in (
            "Итог", "124 000 ₽", "Реестр закупок, 15.12.2026", "Договор",
            "Альфа", "0.5", "проверена", "assert total < 125000",
            "Схема потока заявок",
        ):
            assert expected in text
        title_node = chapter.find(".//{*}title")
        assert title_node is not None and "title.example.test" not in (title_node.text or "")
        style = book.read("EPUB/style/nav.css").decode()
        assert "http://" not in style and "https://" not in style and "@import" not in style
    # The same generated artifact passes the reusable offline preflight.
    import ready_epub

    ready_epub.validate_offline_epub(data)


@pytest.mark.parametrize(
    "markdown,title",
    [
        ("https://only.example.test/answer", "Ответ"),
        ("[ ](https://emptylabel.example.test/x)", "Ответ"),
        ("`curl https://code.example.test/x`", "Ответ"),
        ("```sh\ncurl https://fence.example.test/x\n```", "Ответ"),
        ("Текст ответа", "https://titleonly.example.test/x"),
    ],
)
def test_publish_rejects_essential_external_content_before_upload(
    monkeypatch, publication, markdown, title
):
    publish_http, _ = publication
    uploads = []
    monkeypatch.setattr(publish_http, "upload_to_dropbox", lambda *a, **k: uploads.append(a) or True)
    if title == "Ответ":
        with pytest.raises(publish_http.OfflineContentError) as direct:
            publish_http.render_markdown(markdown)
        assert "example.test" not in str(direct.value)
        assert "offline" in str(direct.value).lower()
        assert "reader.publish_epub" in str(direct.value)
    status, body = publish_http.publish(title, markdown, "offline-fail")
    assert status == 400 and body == {"status": "offline_content_required"}
    assert uploads == []



def test_remote_image_adaptation_keeps_alt_without_url(publication):
    converter = sys.modules["epub_functions"]
    markup = converter.adapt_content_for_eink(
        '<p>Текст <img src="https://example.test/remote.png" alt="Схема сравнения"/>'
        '<img src="https://example.test/empty.png"/></p>',
        offline_reader=True,
    )
    assert "Схема сравнения" in markup
    assert "example.test" not in markup
    assert "[image:" not in markup
    assert "<img" not in markup


def test_telegram_remote_image_placeholder_is_unchanged(publication):
    converter = sys.modules["epub_functions"]
    markup = converter.adapt_content_for_eink(
        '<p>Текст <img src="https://example.test/remote.png" alt="Схема"/>'
        '<img src="https://example.test/empty.png"/></p>'
    )
    assert "[image: https://example.test/remote.png]" in markup
    assert "[image: https://example.test/empty.png]" in markup
    assert "<img" not in markup


def test_essential_product_identifiers_survive_in_final_epub(monkeypatch, publication):
    publish_http, _ = publication
    uploads = []
    monkeypatch.setattr(
        publish_http, "upload_to_dropbox",
        lambda path, name, *, confirmed: uploads.append((name, Path(path).read_bytes())) or True,
    )
    markdown = """# ASP.NET и Sentry.io

Сравним ASP.NET и Java. Сервис Sentry.io показывает ошибки.
Система работает на example.com, сбой только там.

| Продукт | Домен |
| --- | --- |
| ASP.NET | example.com |
"""
    status, body = publish_http.publish("Отчёт ASP.NET", markdown, "identifiers-001")
    assert status == 200 and body["status"] == "uploaded"
    data = uploads[0][1]
    import ready_epub

    ready_epub.validate_offline_epub(data)
    with ZipFile(BytesIO(data)) as book:
        raw = book.read("EPUB/content.xhtml").decode()
        chapter = ET.fromstring(book.read("EPUB/content.xhtml"))
        text = "".join(chapter.itertext())
        for expected in ("ASP[.]NET", "Sentry[.]io", "example[.]com"):
            assert expected in raw and expected in text
        for forbidden in ("ASP.NET", "Sentry.io", "example.com", "https://", "http://"):
            assert forbidden not in text
        heading = chapter.find(".//{*}h1")
        assert heading is not None and "ASP[.]NET" in "".join(heading.itertext())
        table = chapter.find(".//{*}table")
        assert table is not None and "example[.]com" in "".join(table.itertext())


def test_publish_final_artifact_check_blocks_upload(monkeypatch, publication):
    publish_http, _ = publication
    uploads = []
    monkeypatch.setattr(publish_http, "upload_to_dropbox", lambda *a, **k: uploads.append(a) or True)
    monkeypatch.setattr(
        publish_http, "validate_offline_epub",
        lambda data: (_ for _ in ()).throw(ValueError("offline validation failed")),
    )
    status, body = publish_http.publish("Заголовок", "Текст ответа.", "artifact-fail")
    assert status == 500 and body == {"status": "offline_validation_failed"}
    assert uploads == []


def test_deep_nesting_fallback_is_offline_safe(publication):
    publish_http, _ = publication
    source = "> " * 70 + "Глубокий [текст](https://deep.example.test/a) https://raw.example.test\n"
    markup = publish_http.render_markdown(source)
    assert markup.startswith("<pre>")
    assert "https://" not in markup and "example.test" not in markup
    assert "Глубокий" in markup and "текст" in markup
    with pytest.raises(publish_http.OfflineContentError):
        publish_http.render_markdown("> " * 70 + "https://only-deep.example.test/a\n")


def test_ready_offline_preflight_valid_and_preserves_original_bytes(monkeypatch, tmp_path, capsys):
    import ready_epub

    book = build_epub()
    digest = sha256(book).hexdigest()
    path = tmp_path / "book.epub"
    path.write_bytes(book)
    ready_epub.validate_offline_epub(book)
    result = ready_epub.preflight_epub(path, expected_sha256=digest)
    assert result["sha256"] == digest and result["bytes"] == len(book)
    assert path.read_bytes() == book
    upload = []
    monkeypatch.setattr(ready_epub, "upload_to_dropbox", lambda *a, **k: upload.append(a) or True)
    assert ready_epub.main(["--preflight", str(path), "--sha256", digest]) == 0
    assert upload == []
    out = capsys.readouterr().out
    assert "preflight ok" in out and digest in out
    with pytest.raises(ValueError):
        ready_epub.preflight_epub(path, expected_sha256="0" * 64)
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "ready_epub.py"), "--preflight", str(path)],
        cwd=REPO_ROOT, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0 and digest in proc.stdout


def test_ready_offline_preflight_rejects_external_content(monkeypatch, tmp_path, capsys):
    import ready_epub

    cases = {
        "xhtml link": build_epub(chapter_body='<p><a href="https://bad.example.test/x">ссылка</a></p>'),
        "xhtml image": build_epub(chapter_body='<p><img src="https://bad.example.test/x.png" alt="Схема"/></p>'),
        "visible url": build_epub(chapter_body="<p>См. https://bad.example.test/x.</p>"),
        "visible domain": build_epub(chapter_body="<p>Сайт bad.example.test</p>"),
        "visible email": build_epub(chapter_body="<p>Почта user@example.test</p>"),
        "xhtml alt url": build_epub(chapter_body='<p><img src="chart.svg" alt="https://bad.example.test/x"/></p>'),
        "svg href": build_epub(svg='<svg xmlns="http://www.w3.org/2000/svg"><image href="https://bad.example.test/i.png"/></svg>'),
        "svg xlink": build_epub(svg='<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="https://bad.example.test/i.svg#x"/></svg>'),
        "svg text": build_epub(svg='<svg xmlns="http://www.w3.org/2000/svg"><text>bad.example.test</text></svg>'),
        "css import url": build_epub(css='@import url(https://bad.example.test/a.css); body { color: #000; }'),
        "css import string": build_epub(css='@import "https://bad.example.test/a.css"; body { color: #000; }'),
        "css escaped import": build_epub(css='@\\69mport "https://bad.example.test/a.css"; body { color: #000; }'),
        "css resource": build_epub(css='body { background: url(https://bad.example.test/bg.png); }'),
        "svg presentation url": build_epub(svg='<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url(https://bad.example.test/paint.svg#g)"/></svg>'),
        "domain with in tld": build_epub(chapter_body="<p>Домен example.in</p>"),
        "local script": build_epub(
            chapter_body='<script src="app.js"></script><p>Текст</p>',
            extra_resources={"app.js": "fetch('https://bad.example.test/x')"},
            manifest_extra='<item id="script" href="app.js" media-type="application/javascript"/>',
        ),
        "inline script": build_epub(chapter_body='<script>fetch("https://bad.example.test/x")</script><p>Текст</p>'),
        "event handler": build_epub(chapter_body='<p onclick="alert(1)">Текст</p>'),
        "chapter fragment anchor": build_epub(chapter_body='<p><a href="#note">Сноска</a></p>'),
        "chapter local link": build_epub(chapter_body='<p><a href="chapter.xhtml#top">К началу</a></p>'),
        "svg anchor": build_epub(svg='<svg xmlns="http://www.w3.org/2000/svg"><a href="#note"><text>Ссылка</text></a></svg>'),
        "manifest external": build_epub(manifest_extra='<item id="remote" href="https://bad.example.test/x" media-type="text/html"/>'),
        "missing local asset": build_epub(chapter_body='<p><img src="missing.svg" alt="Схема"/></p>'),
        "malformed xhtml": build_epub(chapter_body="<p>незакрытый"),
        "malformed css": build_epub(css="body { color: #000; /* незакрытый"),
    }
    upload = []
    monkeypatch.setattr(ready_epub, "upload_to_dropbox", lambda *a, **k: upload.append(a) or True)
    for name, book in cases.items():
        path = tmp_path / (name.replace(" ", "-") + ".epub")
        path.write_bytes(book)
        with pytest.raises(ValueError) as exc:
            ready_epub.validate_offline_epub(book)
        assert "bad.example.test" not in str(exc.value)
        assert ready_epub.main(["--preflight", str(path)]) == 1
        err = capsys.readouterr().err
        assert "preflight failed" in err
        assert "bad.example.test" not in err and "Traceback" not in err
    assert upload == []


def test_ready_endpoint_still_transfers_unchanged_epub_bytes(monkeypatch):
    # test_bot installs process-wide stubs at collection. Use real modules here.
    with patch.dict(sys.modules):
        for name in ("ebooklib", "ebooklib.epub", "dropbox_module", "epub_functions", "publish_http", "ready_epub"):
            sys.modules.pop(name, None)
        import publish_http
        import ready_epub

        book = build_epub(chapter_body='<p><a href="https://kept.example.test/x">ссылка</a></p>')
        digest = sha256(book).hexdigest()
        filename = f"tg2book-ready-{digest}.epub"
        bad = build_epub(chapter_body="<p>https://only.example.test/x</p>")
        bad_digest = sha256(bad).hexdigest()
        calls = []

        def upload(path, name, *, confirmed, verified_sha256):
            data = Path(path).read_bytes()
            expected_digest = sha256(data).hexdigest()
            assert confirmed and verified_sha256 == expected_digest
            assert name == f"tg2book-ready-{expected_digest}.epub"
            calls.append((name, data))
            return True

        monkeypatch.setattr(ready_epub, "upload_to_dropbox", upload)
        headers = {
            "Authorization": "Bearer test", "Content-Type": "application/epub+zip",
            "X-EPUB-SHA256": digest,
        }
        async def run():
            async with TestClient(TestServer(publish_http.create_app("test"))) as client:
                response = await client.post("/internal/publish-epub", data=book, headers=headers)
                assert response.status == 200
                assert await response.json() == {
                    "status": "uploaded", "filename": filename, "bytes": len(book), "sha256": digest,
                }
                failed = await client.post(
                    "/internal/publish-epub", data=bad,
                    headers={**headers, "X-EPUB-SHA256": bad_digest},
                )
                assert failed.status == 200

        import asyncio
        asyncio.run(run())
        assert len(calls) == 2
        assert calls[0] == (filename, book)
        assert calls[1] == (f"tg2book-ready-{bad_digest}.epub", bad)
