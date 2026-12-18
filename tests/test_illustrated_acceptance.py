"""Executable offline and HTTP contracts for impedance/toolset#201."""
import copy
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import zipfile

from lxml import etree
import pytest

from ready_epub import validate_offline_epub

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/illustrated/article.json"
SVG = "{http://www.w3.org/2000/svg}"


@pytest.fixture
def actual_publication():
    from unittest.mock import patch
    # test_bot sets module-level shims on collection. Use real rendering
    # and keep the only mocked runtime boundary at the Dropbox uploader.
    with patch.dict(sys.modules):
        for name in ("ebooklib", "ebooklib.epub", "dropbox_module", "epub_functions",
                     "publish_http", "ready_epub", "illustrated_epub", "illustrated_figures"):
            sys.modules.pop(name, None)
        import publish_http
        import ready_epub
        yield publish_http, ready_epub


def article():
    return json.loads(FIXTURE.read_text())


def run(tmp_path, spec, name="result.epub"):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(spec, ensure_ascii=False))
    output = tmp_path / name
    cmd = [sys.executable, "-m", "illustrated_epub", str(source), str(output)]
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=15)
    assert result.stdout, result.stderr
    return result, json.loads(result.stdout), output


def test_B01_B02_B03_B04_B05_B07_offline_readable_and_deterministic(tmp_path):
    result, receipt, book = run(tmp_path, article())
    assert result.returncode == 0, receipt
    data = book.read_bytes()
    assert receipt["status"] == "compiled"
    assert receipt["sha256"] == hashlib.sha256(data).hexdigest()
    assert receipt["bytes"] == len(data)
    validate_offline_epub(data)
    with zipfile.ZipFile(BytesIO(data)) as archive:
        paths = archive.namelist()
        assert paths[0] == "mimetype"
        assert len([n for n in paths if n.endswith(".svg")]) == 4
        chapters = [etree.fromstring(archive.read(n)) for n in paths
                    if "/chapter-" in n and n.endswith(".xhtml")]
        assert len(chapters) == 2 and "Итог" in "".join(chapters[0].itertext())
        text = " ".join("".join(chapter.itertext()) for chapter in chapters)
        for expected in ["НИИ", "20 ч", "12 ч", "0,25", "{{figure:literal}}", "Шесть"]:
            assert expected in text
        assert [x.get("alt") for c in chapters for x in c.iter()
                if etree.QName(x).localname == "img"] == [
            v["alt"] for v in article()["figures"]
        ]
        for c in chapters:
            assert not c.xpath('//*[local-name()="a"]')
        nav = etree.fromstring(archive.read("EPUB/nav.xhtml"))
        assert len(nav.xpath('//*[local-name()="nav"]//*[local-name()="a"]')) == 2
        bars = etree.fromstring(archive.read("EPUB/fig-bar.svg"))
        widths = [float(x.get("width")) for x in bars.iter(SVG + "rect") if x.get("class") == "bar"]
        assert widths[0] / widths[1] == pytest.approx(20 / 12)
        lines = etree.fromstring(archive.read("EPUB/fig-line.svg"))
        assert len(list(lines.iter(SVG + "circle"))) == 4
        for n in [x for x in paths if x.endswith(".svg")]:
            svg = etree.fromstring(archive.read(n))
            _, _, width, height = map(int, svg.attrib["viewBox"].split())
            assert width <= 825 and height <= 1200
    repeat, same, other = run(tmp_path, article(), "again.epub")
    assert repeat.returncode == 0
    assert same["sha256"] == receipt["sha256"]
    assert other.read_bytes() == data


def test_B05_no_figures_or_dummy_marker(tmp_path):
    result, receipt, book = run(tmp_path, {"version": 1, "title": "Без рисунков",
                                         "markdown": "## Итог\n\nТолько текст.", "figures": []})
    assert result.returncode == 0, receipt
    with zipfile.ZipFile(book) as archive:
        assert not any(n.endswith(".svg") for n in archive.namelist())


@pytest.mark.parametrize("bad", ["duplicate", "dangling", "orphan", "url", "nan", "too_many",
                                      "unknown", "bad_scale", "null", "deep"])
def test_B06_invalid_inputs_are_bounded_and_do_not_create_output(tmp_path, bad):
    spec = copy.deepcopy(article())
    bar = spec["figures"][0]
    if bad == "duplicate":
        spec["figures"].append(bar.copy())
    elif bad == "dangling":
        spec["markdown"] += "\n\n{{figure:missing}}"
    elif bad == "orphan":
        spec["markdown"] = spec["markdown"].replace("{{figure:bar}}", "Нет рисунка.")
    elif bad == "url":
        bar["source"] = "https://example.test/"
    elif bad == "nan":
        bar["values"][0]["value"] = float("nan")
    elif bad == "too_many":
        bar["values"] *= 20
    elif bad == "unknown":
        bar["asset"] = "external.svg"
    elif bad == "bad_scale":
        bar["values"][0]["value"] = 25
    elif bad == "null":
        bar["values"][0]["value"] = None
    else:
        bar["source"] = []
        node = bar["source"]
        for _ in range(120):
            node.append([])
            node = node[0]
    result, receipt, output = run(tmp_path, spec)
    assert result.returncode == 2
    assert receipt["status"] == "invalid_request"
    assert len(result.stdout) < 250 and not output.exists()


@pytest.mark.asyncio
async def test_B08_one_checked_upload_rejects_bad_content_and_preserves_receipt(monkeypatch, actual_publication):
    from unittest.mock import AsyncMock
    from aiohttp.test_utils import make_mocked_request
    publish_http, ready_epub = actual_publication
    create_app = publish_http.create_app

    calls = []

    def upload(path, name, *, confirmed, verified_sha256):
        data = Path(path).read_bytes()
        validate_offline_epub(data)
        assert confirmed and hashlib.sha256(data).hexdigest() == verified_sha256
        calls.append((name, data))
        return True

    monkeypatch.setattr(ready_epub, "upload_to_dropbox", upload)
    app = create_app("local-test")
    route = "/internal/publish-illustrated"

    async def post(payload, token=True):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer local-test"
        request = make_mocked_request("POST", route, headers=headers, app=app)
        match = await app.router.resolve(request)
        request.read = AsyncMock(return_value=json.dumps(payload).encode())
        return await match.handler(request)

    denied = await post(article(), False)
    assert denied.status == 401
    bad = article()
    bad["figures"][0]["values"][0]["value"] = -1
    response = await post(bad)
    assert response.status == 400
    assert calls == []
    response = await post(article())
    assert response.status == 200
    receipt = json.loads(response.body)
    assert len(calls) == 1
    name, data = calls[0]
    assert receipt == {"status": "uploaded", "filename": name,
                       "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


@pytest.mark.asyncio
async def test_B08_uncertain_upload_returns_identity_and_never_retries(monkeypatch, actual_publication):
    from unittest.mock import AsyncMock
    from aiohttp.test_utils import make_mocked_request
    publish_http, ready_epub = actual_publication
    create_app = publish_http.create_app

    calls = []

    def upload(path, name, *, confirmed, verified_sha256):
        calls.append((name, verified_sha256))
        return False

    monkeypatch.setattr(ready_epub, "upload_to_dropbox", upload)
    app = create_app("local-test")
    request = make_mocked_request(
        "POST", "/internal/publish-illustrated", app=app,
        headers={"Authorization": "Bearer local-test", "Content-Type": "application/json"},
    )
    match = await app.router.resolve(request)
    request.read = AsyncMock(return_value=json.dumps(article()).encode())
    response = await match.handler(request)
    receipt = json.loads(response.body)
    assert response.status == 502 and receipt["status"] == "upload_unconfirmed"
    assert calls == [(receipt["filename"], receipt["sha256"])]


def test_B03_separate_metric_scales_preserve_real_zero(tmp_path):
    spec = article()
    first = spec["figures"][0]
    second = copy.deepcopy(first)
    second.update(id="cost", unit="руб", denominator=100)
    second["values"][0]["value"] = 100
    second["values"][1]["value"] = 0
    spec["figures"].append(second)
    spec["markdown"] += "\n\n{{figure:cost}}"
    result, receipt, book = run(tmp_path, spec)
    assert result.returncode == 0, receipt
    with zipfile.ZipFile(book) as archive:
        time_svg = etree.fromstring(archive.read("EPUB/fig-bar.svg"))
        cost_svg = etree.fromstring(archive.read("EPUB/fig-cost.svg"))
    assert "0–24 ч" in " ".join(time_svg.itertext())
    assert "0–100 руб" in " ".join(cost_svg.itertext()) and "0 руб" in " ".join(cost_svg.itertext())
    widths = [float(x.get("width")) for x in cost_svg.iter(SVG + "rect") if x.get("class") == "bar"]
    assert widths[0] > 0 and widths[1] == 0


def test_B04_dense_plate_fails_without_writing_epub(tmp_path):
    spec = article()
    card = spec["figures"][-1]
    card["pairs"] = [{"left": "Широкая длинная фраза " * 5 + "шаг",
                      "right": "Ещё одна длинная фраза " * 5 + "шаг"} for _ in range(6)]
    result, receipt, path = run(tmp_path, spec)
    assert result.returncode == 2 and receipt["status"] == "layout_failed"
    assert not path.exists()
