"""Offline compiler for complete Markdown articles with optional local figures."""
import argparse
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from bs4 import BeautifulSoup
from ebooklib import epub

from epub_functions import EINK_CSS, adapt_content_for_eink
from illustrated_figures import IllustratedError, MAX_FIGURES, fields, render_figure, require, sequence
from offline_content import OfflineContentError
from ready_epub import validate_offline_epub

FORMAT = 1
COMPILER = "pb970-illustrated/1.1"
LIMIT = 256 * 1024
MARKER = re.compile(r"\{\{figure:([a-z][a-z0-9-]{0,30})\}\}\Z")
FIXED_TIME = datetime(2000, 1, 1)
CHAPTER_LIMIT = 40


def strict_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def precise_float(spelling):
    # Reject precision loss rather than printing a value different from the source.
    require(len(spelling) <= 80)
    value = float(spelling)
    require(math.isfinite(value) and Decimal(spelling) == Decimal(str(value)))
    return value


def decode(raw):
    require(0 < len(raw) < LIMIT)
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object,
                             parse_float=precise_float)
    except (ValueError, RecursionError, InvalidOperation):
        raise IllustratedError() from None
    return payload


def content_layout(title, markdown, figures):
    from publish_http import MARKDOWN, render_markdown

    # Only an unindented, exact, top-level Markdown paragraph is a placeholder.
    # This avoids interpreting code, inline examples or escaped markers.
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    found = {}
    sentinels = {}
    for token in MARKDOWN.parse(normalized):
        if token.type != "paragraph_open" or token.level != 0:
            continue
        start, stop = token.map
        if stop - start != 1:
            continue
        source = lines[start]
        if not source.startswith("{{figure:"):
            continue
        match = MARKER.fullmatch(source)
        require(match is not None)
        key = match[1]
        require(key in figures and key not in found)
        sentinel = f"PB970VISUALBLOCK{len(found)}QZ"
        require(sentinel not in normalized)
        found[key] = sentinel
        sentinels[sentinel] = figures[key]
        lines[start] = sentinel

    require(found.keys() == figures.keys())
    try:
        markup = render_markdown("\n".join(lines))
    except OfflineContentError:
        raise IllustratedError("offline_content_required") from None
    soup = BeautifulSoup(markup, "html.parser")
    for paragraph in soup.find_all("p", recursive=False):
        if paragraph.string not in sentinels:
            continue
        f = sentinels.pop(paragraph.string)
        figure = soup.new_tag("figure")
        figure.append(soup.new_tag("img", attrs={"src": f'fig-{f["id"]}.svg', "alt": f["alt"]}))
        caption = soup.new_tag("figcaption")
        caption.string = f'{f["caption"]} · Источник: {f["source"]}'
        figure.append(caption)
        paragraph.replace_with(figure)
    require(not sentinels, "layout_failed")

    # H1/H2 start chapters; captions never alter ordering or reader TOC.
    chapters = []
    heading, chunks = title, []
    for node in soup.contents:
        if getattr(node, "name", None) in {"h1", "h2"}:
            if "".join(chunks).strip():
                chapters.append((heading, "".join(chunks)))
            heading, chunks = node.get_text(" ", strip=True) or title, []
        chunks.append(str(node))
    if "".join(chunks).strip():
        chapters.append((heading, "".join(chunks)))
    require(0 < len(chapters) <= CHAPTER_LIMIT, "layout_failed")
    return chapters


def package_article(title, chapters, assets, identifier):
    book = epub.EpubBook()
    book.set_identifier(identifier)
    book.set_title(title)
    book.set_language("ru")
    book.add_author("tg2book", uid="author")
    style = epub.EpubItem(uid="style", file_name="style/nav.css", media_type="text/css",
                          content=EINK_CSS + "\nfigure { margin: 0.75em 0; }")
    book.add_item(style)
    for key in sorted(assets):
        book.add_item(epub.EpubItem(uid=f"figure-{key}", file_name=f"fig-{key}.svg",
                                    media_type="image/svg+xml", content=assets[key]))
    items = []
    for index, (caption, markup) in enumerate(chapters, 1):
        item = epub.EpubHtml(uid=f"chapter-{index}", title=caption,
                             file_name=f"chapter-{index}.xhtml", lang="ru")
        item.content = "<html><body>" + adapt_content_for_eink(markup, offline_reader=True) + "</body></html>"
        item.add_item(style)
        book.add_item(item)
        items.append(item)
    book.spine = items
    book.toc = items
    book.add_item(epub.EpubNav())
    book.add_item(epub.EpubNcx())

    raw, stable = BytesIO(), BytesIO()
    epub.write_epub(raw, book, {"mtime": FIXED_TIME})
    with ZipFile(raw) as before, ZipFile(stable, "w") as after:
        for index, name in enumerate(before.namelist()):
            info = ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            after.writestr(info, before.read(name), ZIP_STORED if index == 0 else ZIP_DEFLATED,
                           compresslevel=None if index == 0 else 9)
    return stable.getvalue()


def compile_article(payload):
    from publish_http import sanitize_offline_title, valid_xml_text

    fields(payload, {"version", "title", "markdown", "figures"})
    require(type(payload["version"]) is int and payload["version"] == FORMAT)
    title, markdown = payload["title"], payload["markdown"]
    require(type(title) is str and 0 < len(title.strip()) <= 200 and valid_xml_text(title)
            and type(markdown) is str and bool(markdown.strip()) and valid_xml_text(markdown))
    figures, assets = {}, {}
    for figure in sequence(payload["figures"], 0, MAX_FIGURES):
        key, svg = render_figure(figure)
        require(key not in figures)
        figures[key], assets[key] = figure, svg
    try:
        safe_title = sanitize_offline_title(title)
    except OfflineContentError:
        raise IllustratedError("offline_content_required") from None
    chapters = content_layout(safe_title, markdown, figures)
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    identity = sha256((COMPILER + "\n" + canonical).encode()).hexdigest()
    data = package_article(safe_title, chapters, assets, f"tg2book-illustrated-{identity}")
    try:
        validate_offline_epub(data)
    except ValueError:
        raise IllustratedError("offline_validation_failed") from None
    return data, {"status": "compiled", "sha256": sha256(data).hexdigest(),
                  "bytes": len(data), "figures": len(figures), "chapters": len(chapters),
                  "preflight": "passed", "compiler": COMPILER,
                  "title": safe_title,
                  "identifier": f"tg2book-illustrated-{identity}"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    temporary = None
    try:
        require(args.input.resolve() != args.output.resolve())
        with args.input.open("rb") as source:
            data, receipt = compile_article(decode(source.read(LIMIT)))
        with NamedTemporaryFile(dir=args.output.parent, delete=False) as target:
            temporary = Path(target.name)
            target.write(data)
        temporary.replace(args.output)
    except (IllustratedError, OSError) as exc:
        print(json.dumps({"status": exc.stage if isinstance(exc, IllustratedError) else "io_failed"}))
        return 2
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    print(json.dumps(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
