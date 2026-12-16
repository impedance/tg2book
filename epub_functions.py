import io
import logging
import uuid
from copy import deepcopy
from typing import Optional

from ebooklib import epub
import html

DEJAVU_DIR = "/usr/share/fonts/truetype/dejavu"


def _load_font(size: int, bold: bool = False):
    try:
        from PIL import ImageFont
    except ImportError:
        logging.warning("Pillow is missing — EPUB is built without a cover image")
        return None

    filename = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    try:
        return ImageFont.truetype(f"{DEJAVU_DIR}/{filename}", size=size)
    except OSError:
        logging.warning("Failed to load %s — EPUB cover font unavailable", filename)
        return None


COVER_W, COVER_H = 1200, 1800
COVER_MARGIN = 96


def _cover_title(title: str, limit: int = 120) -> str:
    title = " ".join((title or "Без названия").split())
    if len(title) <= limit:
        return title
    cut = title[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > 40 else cut).rstrip(" ,.;:-—") + "…"


def _fit_title(draw, title, max_width, max_height, sizes=(150, 132, 116, 100, 88, 78, 68, 60, 54)):
    """Pick the largest font size whose wrapped title fits the given box."""
    best = None
    for size in sizes:
        font = _load_font(size=size, bold=True)
        if font is None:
            return None
        lines, current = [], ""
        for word in title.split():
            trial = f"{current} {word}".strip()
            if not current or draw.textlength(trial, font=font) <= max_width:
                current = trial
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        line_height = int(size * 1.18)
        fits = (
            len(lines) * line_height <= max_height
            and all(draw.textlength(line, font=font) <= max_width for line in lines)
        )
        best = (font, lines, line_height)
        if fits:
            return best
    return best


def _render_text_cover_png(title: str, author: str) -> Optional[bytes]:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None

    title = _cover_title(title)
    author = (author or "").strip()
    width, height = COVER_W, COVER_H
    # E-ink grayscale discipline: pure white bg, near-black text, gray accent
    # (PB970: 16 gray levels — blue accent would flatten into meaningless gray).
    background = (255, 255, 255)
    text_color = (20, 20, 20)
    accent = (110, 110, 110)

    image = Image.new("RGB", (width, height), background)
    draw = ImageDraw.Draw(image)

    margin_x = COVER_MARGIN
    # Accent bar at the very top-left, as the visual anchor of the cover.
    draw.rectangle((margin_x, COVER_MARGIN, margin_x + 180, COVER_MARGIN + 10), fill=accent)

    fitted = _fit_title(
        draw, title, width - 2 * margin_x, int(height * 0.58)
    )
    if fitted is None:
        return None
    title_font, title_lines, line_height = fitted

    y = COVER_MARGIN + 120
    for line in title_lines:
        draw.text((margin_x, y), line, font=title_font, fill=text_color)
        y += line_height

    draw.rectangle((margin_x, y + 40, margin_x + 260, y + 48), fill=accent)

    if author:
        author_font = _load_font(size=52, bold=False)
        if author_font is not None:
            draw.text(
                (margin_x, height - COVER_MARGIN - 130),
                f"Источник: {author}",
                fill=(60, 60, 60),
                font=author_font,
            )

    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()

# E-ink profile `send-to-book/inkpad-lite-970 v1` (approved in san-obsid #169):
# static XHTML/CSS only, serif body, grayscale discipline, narrow-screen safe.
EINK_CSS = """
body { color: #000; background: #fff; font-family: Georgia, "Times New Roman", serif; margin: 5%; line-height: 1.6; text-align: left; }
h1 { font-size: 1.5em; line-height: 1.25; }
h2 { font-size: 1.3em; }
h3 { font-size: 1.15em; }
h1, h2, h3 { font-weight: bold; page-break-after: avoid; margin: 1em 0 0.5em; }
p, li { font-size: 1em; }
p { margin-top: 0.5em; margin-bottom: 0.5em; }
blockquote { margin: 0.8em 0; padding-left: 0.8em; border-left: 2px solid #666; color: #222; }
code, pre { font-family: monospace; font-size: 0.9em; white-space: pre-wrap; word-wrap: break-word; }
pre { border: 1px solid #999; padding: 6px; }
img { max-width: 100%; height: auto; }
table { width: 100%; border-collapse: collapse; font-size: 0.85em; margin: 0.8em 0; }
th, td { border: 1px solid #666; padding: 4px; text-align: left; word-break: break-word; }
a { color: #000; text-decoration: underline; }
"""

# Tables wider than this are stacked into h4+ul blocks (no horizontal scroll on 825px panel).
MAX_TABLE_COLS = 5


def adapt_content_for_eink(content, *, offline_reader=False):
    """Per-type branching for the 825px grayscale panel (V1).

    - narrow tables (<=5 cols): kept, styled by EINK_CSS;
    - wide tables: converted to stacked ``h4`` + ``ul`` blocks;
    - remote <img> (http/https src): in offline reader publication replaced
      with meaningful alt text only (no URL); Telegram keeps its existing
      ``[image: URL]`` placeholder. Local images stay, CSS constrains them.
    Falls back to the original content if parsing fails.
    """
    if not content or ("<table" not in content and "<img" not in content
                       and "<pre" not in content):
        return content
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return content
    # Device-verified (PB970, 26.09.2026): the reader ignores CSS
    # borders/backgrounds, so structural framing uses HTML attributes.
    try:
        soup = BeautifulSoup(f"<div>{content}</div>", "lxml")
        for img in soup.find_all("img"):
            src = (img.get("src") or "").strip()
            if src.startswith("http://") or src.startswith("https://"):
                if not offline_reader:
                    img.replace_with(f"[image: {src}]")
                    continue
                alt = img.get("alt") or ""
                if alt.strip():
                    img.replace_with(alt)
                else:
                    img.decompose()
        for pre in soup.find_all("pre"):
            # Code panel as a bordered single-cell table: CSS background
            # on <pre> is ignored by the reader, so the gray fill goes in
            # the legacy bgcolor attribute (pending device check).
            frame = soup.new_tag("table", border="1", cellpadding="6",
                                 cellspacing="0", width="100%")
            row = soup.new_tag("tr")
            cell = soup.new_tag("td", bgcolor="#E8E8E8")
            pre.replace_with(frame)
            frame.append(row)
            row.append(cell)
            cell.append(pre.extract())
        for table in soup.find_all("table"):
            if table.get("border") is not None:
                continue  # code panel frame, already attribute-styled
            rows = table.find_all("tr")
            ncols = max((len(r.find_all(["th", "td"])) for r in rows), default=0)
            if ncols <= MAX_TABLE_COLS or not rows:
                # Attribute borders: CSS th/td borders are ignored on device.
                table["border"] = "1"
                table["cellpadding"] = "4"
                table["cellspacing"] = "0"
                table["width"] = "100%"
                continue
            header = rows[0].find_all(["th", "td"], recursive=False)
            replacement = soup.new_tag("div")
            for number, row in enumerate(rows[1:], 1):
                cells = row.find_all(["th", "td"], recursive=False)
                title = soup.new_tag("h4")
                title.string = f"Запись {number}"
                replacement.append(title)
                items = soup.new_tag("ul")
                for i in range(max(len(header), len(cells))):
                    item = soup.new_tag("li")
                    label = soup.new_tag("b")
                    if i < len(header):
                        for child in header[i].contents:
                            label.append(deepcopy(child))
                    else:
                        label.string = f"Поле {i + 1}"
                    item.append(label)
                    item.append(": ")
                    if i < len(cells):
                        for child in list(cells[i].contents):
                            item.append(child.extract())
                    items.append(item)
                replacement.append(items)
            if rows[1:]:
                table.replace_with(replacement)
        body = soup.find("div")
        return "".join(str(c) for c in body.contents) if body else content
    except Exception:
        return content


def create_epub(title, author, content, output_path, source_url=None, *,
                identifier=None, include_cover=True, offline_reader=False):
    # Create the EPUB book
    book = epub.EpubBook()
    # Stable unique identifier per book (was a constant "id123456" shared by all books).
    book.set_identifier(identifier or f"tg2book-{uuid.uuid4().hex}")
    book.set_title(title or "Untitled")
    book.set_language("ru")
    book.add_author(author or "")

    cover_png = _render_text_cover_png(title=title, author=author) if include_cover else None
    if cover_png:
        # Only embed cover metadata (no extra cover page), so we don't add a blank first page.
        book.set_cover("cover.png", cover_png, create_page=False)

    nav_css = epub.EpubItem(uid="style_nav", file_name="style/nav.css", media_type="text/css", content=EINK_CSS)

    # Create main content, adapted for the e-ink panel
    main_content = epub.EpubHtml(title=title, file_name='content.xhtml', lang='ru')

    safe_title = html.escape(title or "Untitled")
    body_html = adapt_content_for_eink(content or "", offline_reader=offline_reader)
    source_section = ""
    if source_url:
        source_section = f"<section><h2>Источник</h2><p><a href=\"{html.escape(source_url, quote=True)}\">{html.escape(source_url)}</a></p></section>"

    main_content.content = f'''
    <html lang="ru">
        <head>
            <title>{safe_title}</title>
            <link rel="stylesheet" type="text/css" href="style/nav.css" />
        </head>
        <body>
            {body_html}
            {source_section}
        </body>
    </html>
    '''

    # Attach the stylesheet through EbookLib, which builds its own XHTML head.
    main_content.add_item(nav_css)
    book.add_item(main_content)

    # TOC data (NCX + Nav package items + toc). Device-verified: Nav must
    # NOT be in the spine — on PB970 it renders as an empty first page
    # with a single link. NCX alone drives the reader TOC.
    nav = epub.EpubNav()
    book.add_item(nav)
    book.add_item(epub.EpubNcx())
    book.toc = [main_content]

    # Add CSS file
    book.add_item(nav_css)

    book.spine = [main_content]

    # Write to the file
    epub.write_epub(output_path, book, {})

    return output_path
