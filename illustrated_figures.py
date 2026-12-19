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


def lines(spec):
    names = COMMON | {"x_label", "y_label", "unit", "denominator", "period", "x", "series"}
    numeric = "x_values" in spec
    fields(spec, names | ({"x_values"} if numeric else set()))
    x_label, y_label, unit, period = (label(spec[key], 42) for key in
                                    ("x_label", "y_label", "unit", "period"))
    maximum = number(spec["denominator"], 1e-9, 1e12)
    xs = [label(x, 32) for x in sequence(spec["x"], 2, 6)]
    require(len(set(xs)) == len(xs))
    source = sequence(spec["series"], 1, 2)
    plot = Canvas()
    top = plot.text(f"{y_label}: 0–{exact(maximum)} {unit} · {period}", 32, 24, 736) + 32
    base = top + 245
    plot.items.append(f'<path d="M75 {top}V{base}H745" fill="none" stroke="#333" stroke-width="2"/>')
    if numeric:
        values = [number(n, -1e12, 1e12)
                  for n in sequence(spec["x_values"], len(xs), len(xs))]
        require(all(a < b for a, b in zip(values, values[1:])))
    else:
        values = list(range(len(xs)))
    column = [100 + 630 * ((n - values[0]) / (values[-1] - values[0])) for n in values]
    series = []
    for index, row in enumerate(source):
        fields(row, {"label", "values"})
        name = label(row["label"], 60)
        require(not any(previous == name for previous, _ in series))
        ys = [number(n, 0, maximum) for n in sequence(row["values"], len(xs), len(xs))]
        series.append((name, ys))
        points = [(x, base - 245 * n / maximum) for x, n in zip(column, ys)]
        positions = " ".join(f"{x:.3f},{y:.3f}" for x, y in points)
        line_style = 'stroke-dasharray="14 9"' if index else ""
        plot.items.append(
            f'<polyline points="{positions}" fill="none" stroke="#222" stroke-width="4" {line_style}/>'
        )
        for x, y in points:
            plot.items.append(f'<circle cx="{x:.3f}" cy="{y:.3f}" r="{8 if index else 5}" '
                              f'fill="{"#fff" if index else "#222"}" stroke="#222" stroke-width="2"/>')
    # Stagger closely spaced numeric tick labels without changing the coordinates.
    lanes, ticks = [], []
    for idx, x in enumerate(column, 1):
        lane = next((i for i, last_x in enumerate(lanes) if x - last_x >= 34), len(lanes))
        require(lane < 3, "layout_failed")
        if lane == len(lanes):
            lanes.append(x)
        else:
            lanes[lane] = x
        offset = 6 + 34 * lane
        plot.items.append(f'<path d="M{x:.3f} {base}v{offset}" stroke="#777" stroke-width="2"/>')
        ticks.append((idx, int(x), base + offset))
    for idx, x, y in ticks:
        # Keep a close point's leader from running through another digit.
        plot.items.append(f'<rect x="{x-10}" y="{y+3}" width="21" height="30" fill="#fff"/>')
        plot.text(str(idx), x - 9, y, 65)
    axis = "числовая шкала" if numeric else "порядковая шкала"
    y = plot.text(f"{x_label} · {axis}", 32, base + 58 + 34 * (len(lanes) - 1), 736)
    # Values are labeled on the same visual, beside their numbered point group.
    # This avoids colliding labels when series coincide.
    for index, caption in enumerate(xs):
        entry = f"{caption} ({exact(values[index])})" if numeric else caption
        y = plot.text(f"{index + 1}. {entry}", 32, y + 6, 736)
        for style, (name, ys) in enumerate(series):
            y = plot.text(f'{"○" if style else "●"} {name}: {exact(ys[index])} {unit}', 52, y, 696)
    return plot.finish(y + 16)


def comparison_rows(rows):
    canvas = Canvas()
    y = 22
    for left, relationship, right in rows:
        l_end = canvas.text(left, 32, y + 12, 326)
        r_end = canvas.text(right, 435, y + 12, 326)
        if relationship:
            canvas.items.append(
                f'<path d="M362 {y+30}h56m-13 -8l13 8 -13 8" stroke="#222" stroke-width="3" fill="none"/>'
            )
        else:
            canvas.items.append(f'<path d="M399 {y+7}V{max(l_end, r_end)}" stroke="#888" stroke-width="2"/>')
        y = max(l_end, r_end)
        if relationship:
            y = canvas.text(relationship, 32, y + 6, 736)
        y += 14
        canvas.items.append(f'<path d="M25 {y}h750" stroke="#888" stroke-width="2"/>')
        y += 16
    return canvas.finish(y + 8)


def branch(spec):
    fields(spec, COMMON | {"nodes", "edges"})
    nodes = {}
    for entry in sequence(spec["nodes"], 2, 8):
        fields(entry, {"id", "label"})
        key = identifier(entry["id"])
        require(key not in nodes)
        nodes[key] = label(entry["label"], 120)
    require(len(set(nodes.values())) == len(nodes))
    rows, seen, attached = [], set(), set()
    for entry in sequence(spec["edges"], 1, 8):
        fields(entry, {"from", "to", "label"})
        a, b = identifier(entry["from"]), identifier(entry["to"])
        relation = label(entry["label"], 100)
        require(a in nodes and b in nodes and a != b and (a, b, relation) not in seen)
        seen.add((a, b, relation))
        attached.update((a, b))
        rows.append((nodes[a], relation, nodes[b]))
    require(attached == nodes.keys())
    return comparison_rows(rows)


def cards(spec):
    fields(spec, COMMON | {"pairs"})
    return comparison_rows([
        (label(fields(entry, {"left", "right"})["left"], 125), "", label(entry["right"], 125))
        for entry in sequence(spec["pairs"], 1, 6)
    ])


RENDERERS = {"bars": bars, "lines": lines, "branch": branch, "cards": cards}


def render_figure(spec):
    require(type(spec) is dict and COMMON <= spec.keys())
    key = identifier(spec["id"])
    kind = spec["kind"]
    require(type(kind) is str and kind in RENDERERS)
    for name in ("alt", "caption", "source"):
        label(spec[name])
    return key, RENDERERS[kind](spec)
