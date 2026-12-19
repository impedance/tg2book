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

    def upload(path, name, *, confirmed, verified_sha256, single_attempt):
        assert single_attempt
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

    def upload(path, name, *, confirmed, verified_sha256, single_attempt):
        assert single_attempt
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


def test_B03_quantitative_x_is_proportional_and_explicit(tmp_path):
    spec = article()
    line = spec["figures"][1]
    line["x"] = ["Начало", "Первый замер", "Последний замер"]
    line["x_values"] = [0, 1, 100]
    line["x_label"] = "Время, минуты"
    for series in line["series"]:
        series["values"].append(series["values"][0])
    result, receipt, book = run(tmp_path, spec)
    assert result.returncode == 0, receipt
    with zipfile.ZipFile(book) as archive:
        svg = etree.fromstring(archive.read("EPUB/fig-line.svg"))
    xs = [float(node.attrib["cx"]) for node in list(svg.iter(SVG + "circle"))[:3]]
    assert (xs[1] - xs[0]) / (xs[2] - xs[0]) == pytest.approx(0.01)
    assert "100" in " ".join(svg.itertext())


def test_B03_ordinal_x_does_not_claim_quantitative_distances(tmp_path):
    result, receipt, book = run(tmp_path, article())
    assert result.returncode == 0, receipt
    with zipfile.ZipFile(book) as archive:
        svg = etree.fromstring(archive.read("EPUB/fig-line.svg"))
    assert "порядковая шкала" in " ".join(svg.itertext()).lower()


def test_B04_neutral_peers_and_directed_branches_are_distinct(tmp_path):
    result, receipt, book = run(tmp_path, article())
    assert result.returncode == 0, receipt
    with zipfile.ZipFile(book) as archive:
        figures = {v["kind"]: etree.fromstring(archive.read(f'EPUB/fig-{v["id"]}.svg'))
                   for v in article()["figures"] if v["kind"] in {"cards", "branch"}}
    def has_arrow(svg):
        return any("l13 8 -13 8" in node.get("d", "") for node in svg.iter(SVG + "path"))
    assert has_arrow(figures["branch"])
    assert not has_arrow(figures["cards"])


def test_B05_unicode_separator_does_not_shift_markdown_line_map(tmp_path):
    spec = article()
    spec["markdown"] = "Первая фраза.\u2028Вторая фраза.\n\n" + spec["markdown"]
    result, receipt, book = run(tmp_path, spec)
    assert result.returncode == 0, receipt
    with zipfile.ZipFile(book) as archive:
        prose = archive.read("EPUB/chapter-1.xhtml").decode()
    assert "Первая фраза." in prose and "Вторая фраза." in prose


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [503, 429, 307, 401, "lost_response"])
async def test_B08_counts_actual_sdk_upload_attempts(monkeypatch, actual_publication, failure):
    from unittest.mock import AsyncMock
    import runpy
    from aiohttp.test_utils import make_mocked_request
    import dropbox.dropbox_client
    import requests

    publish_http, ready_epub = actual_publication
    import dropbox_module
    calls = []

    def send(self, request, **kwargs):
        calls.append(request)
        assert request.method == "POST" and "/2/files/upload" in request.url
        if failure == "lost_response" or len(calls) > 1:
            raise requests.ConnectionError("synthetic disconnected response")
        response = requests.Response()
        response.status_code = failure
        response.url = request.url
        response.request = request
        response.headers = requests.structures.CaseInsensitiveDict({
            "Content-Type": "application/json", "Retry-After": "0",
        })
        if failure == 307:
            response.headers["Location"] = request.url + "?redirect=yes"
        response._content = (b'{"error":{"reason":{".tag":"too_many_requests"},'
                             b'"retry_after":1},"error_summary":"too_many_requests/"}'
                             if failure == 429 else b"offline failure")
        if failure == 401:
            response._content = b'{"error":{".tag":"expired_access_token"}}'
        return response

    def fake_child(command, *, env, capture_output, timeout):
        # Exercise the actual CLI, SDK and HTTP preparation, without a network or child process.
        monkeypatch.setenv("TG2BOOK_LOADER_ACCESS_TOKEN", env["TG2BOOK_LOADER_ACCESS_TOKEN"])
        monkeypatch.setattr(sys, "argv", command[1:])
        from contextlib import redirect_stdout, redirect_stderr
        from io import StringIO
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                runpy.run_path(command[1], run_name="__main__")
                code = 0
            except SystemExit as exc:
                code = exc.code
        return subprocess.CompletedProcess(command, code, stdout.getvalue().encode(), stderr.getvalue().encode())

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(dropbox.dropbox_client.time, "sleep", lambda _: None)
    monkeypatch.setattr(dropbox_module, "refresh_access_token", lambda *, timeout: "fake-local-token")
    monkeypatch.setattr(dropbox_module.subprocess, "run", fake_child)
    app = publish_http.create_app("local-test")
    async def post(payload):
        request = make_mocked_request(
            "POST", "/internal/publish-illustrated", app=app,
            headers={"Authorization": "Bearer local-test", "Content-Type": "application/json"},
        )
        match = await app.router.resolve(request)
        request.read = AsyncMock(return_value=json.dumps(payload).encode())
        return await match.handler(request)

    bad = article()
    bad["figures"][0]["values"][0]["value"] = -1
    assert (await post(bad)).status == 400
    assert calls == []
    answer = await post(article())
    receipt = json.loads(answer.body)
    assert answer.status == 502 and receipt["status"] == "upload_unconfirmed"
    assert len(calls) == 1
    assert receipt["sha256"] == hashlib.sha256(calls[0].body).hexdigest()
    assert receipt["bytes"] == len(calls[0].body)
    assert receipt["filename"].endswith(receipt["sha256"] + ".epub")


def test_B06_numeric_precision_cannot_be_silently_discarded(tmp_path):
    payload = json.dumps(article()).replace('"value": 20', '"value": 0.1234567890123456789', 1)
    source = tmp_path / "input.json"
    source.write_text(payload)
    output = tmp_path / "result.epub"
    result = subprocess.run([sys.executable, "-m", "illustrated_epub", str(source), str(output)],
                            cwd=ROOT, capture_output=True, text=True, timeout=15)
    assert result.returncode == 2 and json.loads(result.stdout)["status"] == "invalid_request"
    assert not output.exists()


@pytest.mark.parametrize("x", [[0, 0], [1, 0], [0, 1, 100], [None, 1], [0, 10**13]])
def test_B06_ambiguous_quantitative_x_is_rejected(tmp_path, x):
    spec = article()
    spec["figures"][1]["x_values"] = x
    result, receipt, book = run(tmp_path, spec)
    assert result.returncode == 2 and receipt["status"] == "invalid_request"
    assert not book.exists()
