"""Bounded visual specifications and deterministic, local SVG layout."""
from decimal import Decimal
from functools import lru_cache
from html import escape
import math
import re

from PIL import ImageFont

from offline_content import contains_external_reference

WIDTH = 800
MAX_HEIGHT = 1150
MAX_FIGURES = 8
FONT = 30
LINE = 42
IDENTIFIER = re.compile(r"[a-z][a-z0-9-]{0,30}\Z")
COMMON = {"id", "kind", "alt", "caption", "source"}


class IllustratedError(ValueError):
    def __init__(self, stage="invalid_request"):
        self.stage = stage
        super().__init__(stage)


def require(ok, stage="invalid_request"):
    if not ok:
        raise IllustratedError(stage)


def fields(item, names):
    require(type(item) is dict and item.keys() == names)
    return item


def sequence(items, minimum, maximum):
    require(type(items) is list and minimum <= len(items) <= maximum)
    return items


def label(value, maximum=180):
    require(type(value) is str and 0 < len(value) <= maximum and value == value.strip()
            and all(c.isprintable() for c in value) and "<" not in value and ">" not in value
            and not contains_external_reference(value))
    return value


def identifier(value):
    require(type(value) is str and IDENTIFIER.fullmatch(value))
    return value


def number(value, lower, upper):
    require(type(value) in (int, float) and lower <= value <= upper and math.isfinite(value))
    return value


def exact(value):
    # Decimal spelling is supplied data, not a rounded plotted coordinate.
    return format(Decimal(str(value)), "f")


@lru_cache(maxsize=1)
def _font():
    try:
        return ImageFont.truetype("DejaVuSans.ttf", FONT)
    except OSError:
        raise IllustratedError("layout_failed") from None


def wrap(text, width):
    """Measure actual glyph ink and leave room for reader-side font variation."""
    font = _font()
    max_width = width * 0.90
    lines = []
    line = ""

    def fits(s):
        left, _, right, _ = font.getbbox(s)
        return max(right, font.getlength(s)) - min(0, left) <= max_width

    for word in text.split(" "):
        attempt = f"{line} {word}" if line else word
        if fits(attempt):
            line = attempt
            continue
        if line:
            lines.append(line)
        line = ""
        for char in word:
            require(fits(char), "layout_failed")
            if line and not fits(line + char):
                lines.append(line)
                line = ""
            line += char
    if line:
        lines.append(line)
    return lines


class Canvas:
    def __init__(self):
        self.items = []

    def text(self, value, x, y, width, max_lines=4):
        lines = wrap(value, width)
        require(len(lines) <= max_lines, "layout_failed")
        for line in lines:
            self.items.append(f'<text x="{x}" y="{y + FONT}">{escape(line)}</text>')
            y += LINE
        return y

    def finish(self, height):
        require(0 < height <= MAX_HEIGHT, "layout_failed")
        return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" '
                f'viewBox="0 0 {WIDTH} {height}">'
                f'<rect width="{WIDTH}" height="{height}" fill="#fff"/>'
                f'<g font-family="DejaVu Sans,sans-serif" font-size="{FONT}" fill="#111">'
                + "".join(self.items) + "</g></svg>").encode("utf-8")


def bars(spec):
    fields(spec, COMMON | {"unit", "period", "denominator", "values"})
    unit = label(spec["unit"], 32)
    period = label(spec["period"], 64)
    maximum = number(spec["denominator"], 1e-9, 1e12)
    values = sequence(spec["values"], 1, 6)
    canvas = Canvas()
    y = canvas.text(f"0–{exact(maximum)} {unit} · {period}", 32, 24, 736)
    labels = set()
    for entry in values:
        fields(entry, {"label", "value"})
        name = label(entry["label"], 100)
        require(name not in labels)
        labels.add(name)
        value = number(entry["value"], 0, maximum)
        y = canvas.text(f"{name}: {exact(value)} {unit}", 32, y + 10, 736)
        canvas.items.append(
            f'<rect x="32" y="{y}" width="736" height="22" fill="#ddd"/>'
            f'<rect class="bar" x="32" y="{y}" width="{736 * value / maximum:.8f}" height="22" fill="#333"/>'
        )
        y += 36
    return canvas.finish(y + 16)


RENDERERS = {"bars": bars}


def render_figure(spec):
    require(type(spec) is dict and COMMON <= spec.keys())
    key = identifier(spec["id"])
    kind = spec["kind"]
    require(type(kind) is str and kind in RENDERERS)
    for name in ("alt", "caption", "source"):
        label(spec[name])
    return key, RENDERERS[kind](spec)
