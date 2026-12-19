"""Repeat the old manual packaging/preview steps for one frozen Russian fixture.

SVG coordinates and labels came from hand placement. Their authoring time was
not instrumented. No network or Dropbox credentials are used.
"""
import json
from hashlib import sha256
from pathlib import Path
import cairosvg
import sys
from time import perf_counter

from epub_functions import create_epub
from publish_http import render_markdown
from ready_epub import preflight_epub

MANUAL = {
    "bar": '<text x="20" y="35">Первая группа: 20 ч</text><rect x="20" y="45" width="500" height="22"/><text x="20" y="105">Вторая группа: 12 ч</text><rect x="20" y="115" width="300" height="22"/><text x="20" y="175">Одни сутки, из 24 ч; НИИ</text>',
    "line": '<polyline points="150,140 650,105" fill="none" stroke="#111"/><polyline points="150,70 650,35" fill="none" stroke="#555" stroke-dasharray="5 5"/><text x="20" y="149">А: 0.25</text><text x="660" y="114">0.5</text><text x="20" y="79">Б: 0.75</text><text x="660" y="44">1</text><text x="140" y="185">Неделя 1</text><text x="610" y="185">Неделя 2</text>',
    "branch": '<text x="20" y="40">Сверхдлинноенаименованиеподразделения</text><text x="20" y="105">Новая версия → Сверка изменений</text><text x="20" y="165">Нет версии → Возврат с замечанием</text>',
    "cards": '<text x="20" y="50">Изменение данных → Сверить версию</text><text x="20" y="125">Ошибка окружения → Проверить настройки</text>',
}


def main():
    source = json.loads(Path(sys.argv[1]).read_text())
    folder = Path(sys.argv[2])
    folder.mkdir(exist_ok=True, parents=True)
    t = perf_counter()
    for f in source["figures"]:
        name = f["id"]
        image = f'<svg xmlns="http://www.w3.org/2000/svg" width="800" height="200" viewBox="0 0 800 200"><g font-family="DejaVu Sans" font-size="24">{MANUAL[name]}</g></svg>'
        (folder / f"{name}.svg").write_text(image)
    export = perf_counter()
    for f in source["figures"]:
        name = f["id"]
        cairosvg.svg2png(url=str(folder / f"{name}.svg"),
                         write_to=str(folder / f"{name}.png"))
    preview = perf_counter()
    body = render_markdown(source["markdown"])
    # Baseline models the old manual copy, pack and relink step. EbookLib
    # supplies the normal archive; rebuild it with the operator's figures.
    from io import BytesIO
    from zipfile import ZipFile
    from html import escape
    for f in source["figures"]:
        name = f["id"]
        body = body.replace(f"<p>{{{{figure:{name}}}}}</p>",
                            f'<figure><img src="{name}.svg" alt="{escape(f["alt"])}"/><figcaption>{escape(f["caption"])} — {escape(f["source"])}</figcaption></figure>')
    path = folder / "manual.epub"
    create_epub(source["title"], "Synthetic", body, path, include_cover=False,
                offline_reader=True)
    buffer = BytesIO()
    with ZipFile(path) as old, ZipFile(buffer, "w") as new:
        for entry in old.infolist():
            content = old.read(entry)
            if entry.filename == "EPUB/content.opf":
                manifest = "".join(f'<item id="manual-{f["id"]}" href="{f["id"]}.svg" media-type="image/svg+xml"/>' for f in source["figures"])
                content = content.replace(b"</manifest>", manifest.encode() + b"</manifest>")
            new.writestr(entry, content)
        for f in source["figures"]:
            name = f["id"] + ".svg"
            new.write(folder / name, "EPUB/" + name)
    path.write_bytes(buffer.getvalue())
    packed = perf_counter()
    receipt = preflight_epub(path)
    checked = perf_counter()
    assert sha256(path.read_bytes()).hexdigest() == receipt["sha256"]
    end = perf_counter()
    print(json.dumps({"export_ms": (export-t)*1000, "preview_ms": (preview-export)*1000,
                      "pack_ms":(packed-preview)*1000,"preflight_ms":(checked-packed)*1000,
                      "mock_verify_ms":(end-checked)*1000, "bytes":receipt["bytes"]}))


if __name__ == "__main__":
    main()
