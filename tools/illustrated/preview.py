"""Render fixture SVG and caption proofs (optional CairoSVG 2.8.2, not runtime)."""
from io import BytesIO
from pathlib import Path
import sys
from zipfile import ZipFile

import cairosvg
from lxml import etree
from PIL import Image, ImageDraw, ImageFont


def main():
    source, output = map(Path, sys.argv[1:3])
    output.mkdir(exist_ok=True, parents=True)
    with ZipFile(source) as book:
        for name in book.namelist():
            if not name.startswith("EPUB/chapter-") or not name.endswith(".xhtml"):
                continue
            root = etree.fromstring(book.read(name))
            for figure in root.xpath('//*[local-name()="figure"]'):
                img, caption = list(figure)
                alt = img.attrib["alt"]
                resource = img.attrib["src"]
                asset = book.read(f"EPUB/{resource}")
                png = cairosvg.svg2png(bytestring=asset, output_width=743)
                render = Image.open(BytesIO(png)).convert("RGBA")
                for scale in [1.0, 1.35]:
                    page = Image.new("L", (825, 1200), 255)
                    page.paste(render.convert("L"), (41, 30), render.getchannel("A"))
                    draw = ImageDraw.Draw(page)
                    font = ImageFont.truetype("DejaVuSans.ttf", round(25 * scale))
                    y = 30 + render.height + 16
                    line = ""
                    for word in ("".join(caption.itertext()) + " | Alt: " + alt).split():
                        proposed = (line + " " + word).strip()
                        if draw.textlength(proposed, font=font) > 743:
                            draw.text((41, y), line, font=font, fill=17)
                            y += round(font.size * 1.35)
                            line = word
                        else:
                            line = proposed
                    if y + font.size > 1200:
                        raise ValueError(f"{resource} requires a caption spill to the next page")
                    draw.text((41, y), line, font=font, fill=17)
                    page.quantize(colors=16).save(output / f"{Path(resource).stem}-{scale}.png")


if __name__ == "__main__":
    main()
