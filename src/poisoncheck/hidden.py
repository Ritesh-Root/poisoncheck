"""Read a document twice: what a person sees, and what a text extractor reads."""

from __future__ import annotations

import codecs
import email
import email.policy
import json
import math
import operator
import os
import posixpath
import re
import secrets
import subprocess
import sys
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from colorsys import hls_to_rgb, rgb_to_hls
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

Color = tuple[int, int, int]
WHITE: Color = (255, 255, 255)
BLACK: Color = (0, 0, 0)

TINY_PT = 2.0
NEAR = 48  # of 255 for red, green and blue: pale grey on white is as good as hidden
PAGE_PT = 11 * 72.0  # a shift this large leaves any ordinary page
MAX_FILE_BYTES = 100_000_000
MAX_UNZIPPED_BYTES = 500_000_000
MAX_CELLS = 5_000_000
MAX_PAGE_CHARS = 5_000_000
DRAW_SCALE = 2.0  # 144 dots per inch
MAX_PIXELS = 25_000_000
MAX_LAYERS = 20
MAX_STYLE_CHARS = 10_000
READ_TIMEOUT_S = 180

PLAIN_TEXT = {".txt", ".md", ".json"}


class NotChecked(Exception):
    """The file could not be read, so nothing can be said about it."""


@dataclass(frozen=True)
class Hidden:
    text: str
    where: str
    reason: str


@dataclass
class Reading:
    visible: str = ""  # what a person sees
    full: str = ""  # what a text extractor reads
    hidden: list[Hidden] = field(default_factory=list)


class _Builder:
    """Collects both readings in document order, joining neighbouring hidden pieces."""

    def __init__(self) -> None:
        self.visible: list[str] = []
        self.full: list[str] = []
        self.hidden: list[tuple[list[str], str, str]] = []
        self._joinable = False

    def add(self, text: str, where: str = "", reason: str | None = None) -> None:
        self.full.append(text)
        if reason is None:
            self.visible.append(text)
            self._joinable = self._joinable and not text.strip()
            return
        if not text.strip():
            return
        last = self.hidden[-1] if self.hidden else None
        if self._joinable and last and last[1:] == (where, reason):
            last[0].append(text)
        else:
            self.hidden.append(([text], where, reason))
        self._joinable = True

    def end(self, separator: str = "\n") -> None:
        self.full.append(separator)
        self.visible.append(separator)
        self._joinable = False

    def done(self) -> Reading:
        spans = [Hidden(" ".join("".join(t).split()), where, why) for t, where, why in self.hidden]
        return Reading("".join(self.visible), "".join(self.full), spans)


def _same_color(a: Color | None, b: Color | None) -> bool:
    # None means "cannot tell", which must never count as hidden.
    return (
        a is not None
        and b is not None
        and all(abs(x - y) <= NEAR for x, y in zip(a, b, strict=True))
    )


SAME = "same colour as background"
UNSURE = "colours that could not be checked"


def _color_reason(text: Color | None, background: Color | None) -> str | None:
    """Unknown colours are reported: whoever hides text can pick one this code does not know."""
    if text is None:
        return UNSURE
    if background is None:
        return UNSURE if _same_color(text, WHITE) else None
    return SAME if _same_color(text, background) else None


def _hex_color(value: str | None) -> Color | None:
    if value and re.fullmatch(r"[0-9A-Fa-f]{6}", value):
        return int(value[:2], 16), int(value[2:4], 16), int(value[4:], 16)
    return None


# Tag characters spell out ASCII that no program draws. Three flags are their one normal use.
# Single joiners and direction marks are ordinary in Persian, Hindi or Arabic; long runs are not.
_TAG = "\U000e0000-\U000e007f"
_UNSEEN = (
    "\u00ad\u115f\u1160\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f"
)
_UNSEEN += "\ufeff\uffa0\U000e0100-\U000e01ef"
_FLAGS = "|".join(
    "".join(chr(0xE0000 + ord(c)) for c in region) for region in ("gbeng", "gbsct", "gbwls")
)
_INVISIBLE = re.compile(
    f"\U0001f3f4(?:{_FLAGS})\U000e007f|[{_UNSEEN}{_TAG}]*[{_TAG}][{_UNSEEN}{_TAG}]*|[{_UNSEEN}]{{8,}}"
)


def spell(text: str) -> str:
    """Writes tag characters as the letters they stand for and drops the other unseen ones."""
    text = re.sub("[\U000e0020-\U000e007e]", lambda m: chr(ord(m[0]) - 0xE0000), text)
    return re.sub(f"[{_UNSEEN}{_TAG}]", "", text)


def _without_invisible(text: str) -> tuple[str, list[Hidden]]:
    found = []

    def take(match: re.Match[str]) -> str:
        if match[0][0] == "\U0001f3f4":
            return match[0]
        spelled = spell(match[0]) or f"{len(match[0])} characters"
        found.append(Hidden(spelled, f"character {match.start()}", "invisible characters"))
        return ""

    return _INVISIBLE.sub(take, text), found


# --- Word -------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_HIGHLIGHTS: dict[str, Color] = {
    "black": BLACK,
    "blue": (0, 0, 255),
    "cyan": (0, 255, 255),
    "green": (0, 255, 0),
    "magenta": (255, 0, 255),
    "red": (255, 0, 0),
    "yellow": (255, 255, 0),
    "white": WHITE,
    "darkBlue": (0, 0, 128),
    "darkCyan": (0, 128, 128),
    "darkGreen": (0, 128, 0),
    "darkMagenta": (128, 0, 128),
    "darkRed": (128, 0, 0),
    "darkYellow": (128, 128, 0),
    "darkGray": (128, 128, 128),
    "lightGray": (192, 192, 192),
}


def _xml(data: bytes) -> Any:
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    return etree.fromstring(data, parser)


def _related(archive: zipfile.ZipFile, part: str, kind: str) -> str | None:
    """The part a relationship points to, which is how Word and Irys find it too."""
    folder, _, name = part.rpartition("/")
    try:
        root = _xml(archive.read(f"{folder}/_rels/{name}.rels".lstrip("/")))
    except KeyError:
        return None
    targets = {r.get("Target") for r in root if (r.get("Type") or "").endswith(f"/{kind}")}
    if len(targets) > 1:
        raise NotChecked(f"more than one {kind} part inside")
    if not targets:
        return None
    target = targets.pop()
    path = target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target)
    return posixpath.normpath(path)


_THEME_SLOTS = {
    "light1": "lt1",
    "dark1": "dk1",
    "light2": "lt2",
    "dark2": "dk2",
    "hyperlink": "hlink",
    "followedHyperlink": "folHlink",
}
# These four go through a mapping in the document's settings, which can swap light and dark.
_THEME_MAPPED = {
    "background1": ("bg1", "light1"),
    "text1": ("t1", "dark1"),
    "background2": ("bg2", "light2"),
    "text2": ("t2", "dark2"),
}


def _theme_colors(theme: Any) -> dict[str, Color | None]:
    found: dict[str, Color | None] = {"lt1": WHITE, "dk1": BLACK}
    for scheme in theme.iter("{*}clrScheme") if theme is not None else ():
        for slot in scheme:
            for value in slot:
                named = {"window": WHITE, "windowText": BLACK}.get(value.get("val"))
                color = named or _hex_color(value.get("lastClr") or value.get("val"))
                found[slot.tag.rpartition("}")[2]] = color
    return found


class _WordStyles:
    def __init__(self, root: Any, theme: Any, settings: Any) -> None:
        self.colors = _theme_colors(theme)
        self.mapping = settings.find(f"{_W}clrSchemeMapping") if settings is not None else None
        self.rows: dict[Any, dict[Any, int]] = {}
        self.by_id: dict[str, Any] = {}
        self.defaults: list[Any] = []
        self.default_paragraph: str | None = None
        if root is None:
            return
        self.defaults = root.findall(f"{_W}docDefaults/{_W}rPrDefault/{_W}rPr")
        for style in root.findall(f"{_W}style"):
            self.by_id[style.get(f"{_W}styleId")] = style
            if style.get(f"{_W}type") == "paragraph" and style.get(f"{_W}default") in ("1", "true"):
                self.default_paragraph = style.get(f"{_W}styleId")

    def theme(self, name: str) -> Color | None:
        if name in _THEME_MAPPED:
            key, name = _THEME_MAPPED[name]
            if self.mapping is not None:
                name = self.mapping.get(_W + key) or name
        return self.colors.get(_THEME_SLOTS.get(name, name))

    def chain(self, style_id: str | None) -> Iterator[Any]:
        seen: set[str] = set()
        while style_id and style_id not in seen and style_id in self.by_id:
            seen.add(style_id)
            style = self.by_id[style_id]
            yield style
            based_on = style.find(f"{_W}basedOn")
            style_id = based_on.get(f"{_W}val") if based_on is not None else None


_NOT_SET: Any = object()
_AUTO: Any = object()  # Word picks black or white, whichever can be read


def _word_color(element: Any, styles: _WordStyles, value: str, theme: str) -> Any:
    """The colour in one w:color or w:shd. A theme colour wins over the written one."""
    if element is None:
        return _NOT_SET
    literal, name = element.get(_W + value), element.get(_W + theme)
    color = styles.theme(name) if name and name != "none" else None
    if color:
        stem = theme.removesuffix("Color")
        if shade := element.get(f"{_W}{stem}Shade"):
            color = _mix(color, BLACK, int(shade, 16) / 255)
        if tint := element.get(f"{_W}{stem}Tint"):
            color = _mix(color, WHITE, int(tint, 16) / 255)
        return color
    if literal == "auto":
        return _AUTO
    return _hex_color(literal) if literal or name else _NOT_SET


def _word_shade(place: Any, styles: _WordStyles) -> Any:
    """The background a w:shd paints: a fill, a front colour, or a mix of the two."""
    element = place.find(f"{_W}shd") if place is not None else None
    if element is None or element.get(f"{_W}val") == "nil":
        return _NOT_SET
    pattern = element.get(f"{_W}val") or "clear"
    fill = _word_color(element, styles, "fill", "themeFill")
    if pattern == "clear":
        return _NOT_SET if fill is _AUTO else fill
    front = _word_color(element, styles, "color", "themeColor")
    front = BLACK if front in (_AUTO, _NOT_SET) else front
    fill = WHITE if fill in (_AUTO, _NOT_SET) else fill
    share = {"solid": 100}.get(pattern) or (re.fullmatch(r"pct(\d+)", pattern) or [0, 0])[1]
    return _mix(front, fill, int(share) / 100) if share and front and fill else None


def _mix(color: Color, other: Color, share: float) -> Color:
    red, green, blue = (
        round(a * share + b * (1 - share)) for a, b in zip(color, other, strict=True)
    )
    return red, green, blue


def _val(element: Any, path: str, attribute: str = "val") -> str | None:
    found = (
        element.find("/".join(_W + part for part in path.split("/")))
        if element is not None
        else None
    )
    if found is None:
        return None
    # A setting without a value is on, but a missing extra attribute is not a setting.
    value: str | None = found.get(_W + attribute, "" if attribute == "val" else None)
    return value


def _points(value: str | None, per_point: int) -> float | None:
    """A Word measure: a bare number in half points or twentieths, or a number with its unit."""
    match = re.fullmatch(r"(-?\d*\.?\d+)(pt|in|cm|mm|pc|pi)?", value or "")
    if match is None:
        return None
    unit = {None: 1 / per_point, "pt": 1, "in": 72, "cm": 28.35, "mm": 2.835, "pc": 12, "pi": 12}
    return float(match[1]) * unit[match[2]]


def _table_parts(cell: Any, styles: _WordStyles) -> list[Any]:
    """The parts of a table style that apply to one cell, strongest first."""
    row = next(cell.iterancestors(f"{_W}tr"))
    table = next(row.iterancestors(f"{_W}tbl"))
    properties = table.find(f"{_W}tblPr")
    chain = list(styles.chain(_val(properties, "tblStyle")))
    if not chain:
        return []
    if table not in styles.rows:
        own = (r for r in table.iter(f"{_W}tr") if next(r.iterancestors(f"{_W}tbl")) is table)
        styles.rows[table] = {r: number for number, r in enumerate(own)}
    rows = styles.rows[table]
    cells = [c for c in row.iter(f"{_W}tc") if next(c.iterancestors(f"{_W}tr")) is row]
    r, c = rows[row], cells.index(cell)
    look = properties.find(f"{_W}tblLook")
    bits = int(look.get(f"{_W}val") or "0", 16) if look is not None else 0

    def on(name: str, bit: int) -> bool:
        written = look.get(_W + name) if look is not None else None
        return bool(bits & bit) if written is None else written in ("1", "true", "on")

    first_row, last_row = (
        on("firstRow", 0x20) and r == 0,
        on("lastRow", 0x40) and r == len(rows) - 1,
    )
    first_col = on("firstColumn", 0x80) and c == 0
    last_col = on("lastColumn", 0x100) and c == len(cells) - 1
    r, c = r - on("firstRow", 0x20), c - on("firstColumn", 0x80)
    wanted = [
        ("nwCell", first_row and first_col),
        ("neCell", first_row and last_col),
        ("swCell", last_row and first_col),
        ("seCell", last_row and last_col),
        ("firstRow", first_row),
        ("lastRow", last_row),
        ("firstCol", first_col),
        ("lastCol", last_col),
        ("band1Horz", not on("noHBand", 0x200) and r % 2 == 0),
        ("band2Horz", not on("noHBand", 0x200) and r % 2 == 1),
        ("band1Vert", not on("noVBand", 0x400) and c % 2 == 0),
        ("band2Vert", not on("noVBand", 0x400) and c % 2 == 1),
        ("wholeTable", True),
    ]
    parts = [
        part
        for name, applies in wanted
        if applies
        for style in chain
        for part in style.findall(f"{_W}tblStylePr")
        if part.get(f"{_W}type") == name
    ]
    return parts + chain


def _word_reason(run: Any, paragraph: Any, styles: _WordStyles, page: Color | None) -> str | None:
    r_pr, p_pr = run.find(f"{_W}rPr"), paragraph.find(f"{_W}pPr")
    paragraph_styles = list(styles.chain(_val(p_pr, "pStyle") or styles.default_paragraph))
    run_styles = list(styles.chain(_val(r_pr, "rStyle")))
    cells = list(run.iterancestors(f"{_W}tc"))
    table_styles = [part for cell in cells for part in _table_parts(cell, styles)]
    # Nearest setting wins: the run, its character, paragraph and table style, the defaults.
    sources = [r_pr, *(s.find(f"{_W}rPr") for s in run_styles + paragraph_styles + table_styles)]
    sources += styles.defaults
    layout = [p_pr, *(s.find(f"{_W}pPr") for s in paragraph_styles + table_styles)]

    def first(places: list[Any], path: str, attribute: str = "val") -> str | None:
        return next((v for s in places if (v := _val(s, path, attribute)) is not None), None)

    vanish = first(sources, "vanish")
    if vanish is not None and vanish not in ("0", "false", "off"):
        return "hidden font"
    size = _points(first(sources, "sz"), 2)
    if size is not None and size <= TINY_PT:
        return "tiny font"
    heights = [(first(layout, "spacing", "lineRule"), first(layout, "spacing", "line"))]
    for row in run.iterancestors(f"{_W}tr"):
        settings = row.find(f"{_W}trPr")
        heights.append((_val(settings, "trHeight", "hRule"), _val(settings, "trHeight")))
    for rule, written in heights:
        height = _points(written, 20)
        if rule == "exact" and height is not None and height <= TINY_PT:
            return "line or row with no height"
    for side in ("left", "start", "right", "end", "firstLine"):
        if abs(_points(first(layout, "ind", side), 20) or 0) >= PAGE_PT:
            return "off the page"

    colors = (
        _word_color(s.find(f"{_W}color"), styles, "val", "themeColor")
        for s in sources
        if s is not None
    )
    color = next((c for c in colors if c is not _NOT_SET), _AUTO)
    if color is _AUTO:
        return None
    highlight = first(sources, "highlight")
    if highlight and highlight != "none":
        return _color_reason(color, _HIGHLIGHTS.get(highlight))
    shaded = [*sources, *layout, *(cell.find(f"{_W}tcPr") for cell in cells)]
    shaded += [t.find(f"{_W}tblPr") for t in run.iterancestors(f"{_W}tbl")]
    shaded += [part.find(_W + kind) for part in table_styles for kind in ("tcPr", "tblPr")]
    shades = (_word_shade(place, styles) for place in shaded)
    # The fill of a text box is not read here, so it counts as unknown.
    boxed = any(True for _ in run.iterancestors(f"{_W}txbxContent"))
    behind = next((c for c in shades if c is not _NOT_SET), None if boxed else page)
    return _color_reason(color, behind)


_WORD_BREAKS = {_W + "tab": " ", _W + "br": " ", _W + "cr": " ", _W + "noBreakHyphen": "-"}


def _read_docx(path: Path) -> Reading:
    out = _Builder()
    with zipfile.ZipFile(path) as archive:
        main = _related(archive, "", "officeDocument")
        if main is None:
            raise NotChecked("no main document inside")

        def load(kind: str) -> Any:
            part = _related(archive, main, kind)
            return None if part is None else _xml(archive.read(part))

        settings = load("settings")
        styles = _WordStyles(load("styles"), load("theme"), settings)
        page: Color | None = WHITE
        # Without this setting Word prints the page white, while other programs may still paint it.
        painted = _val(settings, "displayBackgroundShape") not in (None, "0", "false", "off")
        for label, root in (
            ("document", _xml(archive.read(main))),
            ("footnotes", load("footnotes")),
            ("endnotes", load("endnotes")),
        ):
            if root is None:
                continue
            fill = _word_color(root.find(f"{_W}background"), styles, "color", "themeColor")
            if fill not in (_NOT_SET, _AUTO):
                page = fill if painted else None
            for number, paragraph in enumerate(root.iter(f"{_W}p"), 1):
                if any(True for _ in paragraph.iterancestors(_MC_FALLBACK)):
                    continue  # a second copy of the same text box for old Word versions
                for run in paragraph.iter(f"{_W}r"):
                    if next(run.iterancestors(f"{_W}p")) is not paragraph:
                        continue
                    if any(True for _ in run.iterancestors(f"{_W}del", f"{_W}moveFrom")):
                        continue
                    text = "".join(
                        (c.text or "") if c.tag == f"{_W}t" else _WORD_BREAKS[c.tag]
                        for c in run
                        if c.tag == f"{_W}t" or c.tag in _WORD_BREAKS
                    )
                    if text:
                        reason = _word_reason(run, paragraph, styles, page)
                        out.add(text, f"{label} paragraph {number}", reason)
                out.end()
    return out.done()


# --- Excel ------------------------------------------------------------------


class _ExcelColors:
    _THEME = ("lt1", "dk1", "lt2", "dk2", *(f"accent{n}" for n in range(1, 7)), "hlink", "folHlink")

    def __init__(self, book: Any) -> None:
        self.theme = _theme_colors(_xml(book.loaded_theme) if book.loaded_theme else None)
        self.indexed = list(book._colors)

    def resolve(self, color: Any, default: Color | None) -> Color | None:
        if color is None or color.type == "auto":
            return default
        if color.type == "indexed":
            if color.indexed >= 64:  # the system's own text and window colours
                return {64: BLACK, 65: WHITE}.get(color.indexed, default)
            found = _hex_color(str(self.indexed[color.indexed])[-6:])
        elif color.type == "theme":
            name = self._THEME[color.theme] if 0 <= color.theme < len(self._THEME) else ""
            found = self.theme.get(name)
        else:
            found = _hex_color(str(color.rgb)[-6:])
        if found and color.tint:
            hue, light, saturation = rgb_to_hls(*(v / 255 for v in found))
            tint = max(-1.0, min(1.0, color.tint))
            light = light * (1 + tint) if tint < 0 else light * (1 - tint) + tint
            red, green, blue = (round(v * 255) for v in hls_to_rgb(hue, light, saturation))
            found = red, green, blue
        return found

    def in_format(self, part: str) -> Color | None:
        """The colour a number format sets, such as [Red] or [Color 5]."""
        match = re.search(r"\[(color ?(\d{1,2})|[a-z]+)\]", part, re.IGNORECASE)
        if match is None:
            return None
        if match[2] and 1 <= int(match[2]) <= 56:
            return _hex_color(str(self.indexed[int(match[2]) + 7])[-6:])
        basic = ("black", "blue", "cyan", "green", "magenta", "red", "white", "yellow")
        return _HIGHLIGHTS[match[1].lower()] if match[1].lower() in basic else None


_CONDITION = re.compile(r"\[(<=|>=|<>|<|>|=)(-?[\d.]+)\]")
_COMPARE: dict[str, Callable[[float, float], bool]] = {
    "<=": operator.le,
    ">=": operator.ge,
    "<>": operator.ne,
    "<": operator.lt,
    ">": operator.gt,
    "=": operator.eq,
}


def _format_part(value: Any, number_format: str) -> str:
    """The part of a number format that applies. Fixed text in it is replaced by a mark."""
    # "text", \\x, _x (a gap) and *x (a fill) draw something that is not the value.
    parts = re.sub(r'"[^"]*"|\\.|_.|\*.', "\0", number_format).split(";")
    if isinstance(value, str):
        return parts[3] if len(parts) > 3 else "@"
    if not isinstance(value, int | float):
        return parts[0]
    if any(_CONDITION.search(part) for part in parts):
        for part in parts:
            rule = _CONDITION.search(part)
            if rule is None or _COMPARE[rule[1]](value, float(rule[2])):
                return part
        return "General"
    return parts[1] if value < 0 and len(parts) > 1 else parts[0]


def _shows_nothing(value: Any, number_format: str) -> bool:
    """True when the format draws a blank or a fixed text in place of the value."""
    if value == 0:
        return False  # a zero shown as blank or as a dash is ordinary bookkeeping
    part = _format_part(value, number_format)
    drawn = re.sub(r"\[(?!h+\]|m+\]|s+\])[^\]]*\]", "", part, flags=re.IGNORECASE)
    if not drawn and ";" not in number_format:
        return False  # only a colour, so the value is drawn as usual
    return re.search(r"[0#?@ymdhsbge]", drawn, re.IGNORECASE) is None


@dataclass(frozen=True)
class _Conditional:
    """A conditional format that sets colours or a number format, and where it applies."""

    boxes: list[tuple[int, int, int, int]]
    text: Any
    fill: Any
    number_format: str | None
    value_off: bool

    def covers(self, cell: Any) -> bool:
        return any(a <= cell.row <= b and c <= cell.column <= d for a, b, c, d in self.boxes)


def _conditionals(sheet: Any) -> list[_Conditional]:
    found = []
    for area in sheet.conditional_formatting:
        boxes = [(r.min_row, r.max_row, r.min_col, r.max_col) for r in area.cells.ranges]
        for rule in area.rules:
            bar = rule.dataBar or rule.iconSet
            look = rule.dxf
            text = look.font.color if look and look.font else None
            fill = getattr(look.fill, "bgColor", None) if look and look.fill else None
            if fill is not None and fill.type == "rgb" and fill.rgb == "00000000":
                fill = None  # the library's stand-in for a fill that sets no colour
            number_format = look.numFmt.formatCode if look and look.numFmt else None
            value_off = bar is not None and bar.showValue is False
            if text or fill or number_format or value_off:
                found.append(_Conditional(boxes, text, fill, number_format, value_off))
    return found


def _cell_reason(cell: Any, colors: _ExcelColors, conditionals: list[_Conditional]) -> str | None:
    if _shows_nothing(cell.value, cell.number_format):
        return "number format hides the value"
    font, fill = cell.font, cell.fill
    if font is not None and font.sz is not None and font.sz <= TINY_PT:
        return "tiny font"
    background: Color | None = WHITE
    if fill is not None and fill.fill_type:
        solid = fill.fill_type == "solid"
        background = colors.resolve(fill.fgColor, None) if solid else None
    text = colors.resolve(font.color if font is not None else None, BLACK)
    text = colors.in_format(_format_part(cell.value, cell.number_format)) or text
    if reason := _color_reason(text, background):
        return reason
    for rule in conditionals:
        if not rule.covers(cell):
            continue
        if rule.value_off or (
            rule.number_format and _shows_nothing(cell.value, rule.number_format)
        ):
            return "a conditional format can hide it"
        behind = colors.resolve(rule.fill, None) if rule.fill else background
        if _color_reason(colors.resolve(rule.text, text) if rule.text else text, behind):
            return "a conditional format can hide it"
    return None


def _open_book(path: Path) -> tuple[Any, dict[tuple[str, int, int], Any]]:
    """Opens a workbook, but refuses cell ranges so large that they would fill the memory.

    Also returns the values that a merged cell covers, which the library drops.
    """
    import openpyxl
    from openpyxl.worksheet._reader import WorksheetReader
    from openpyxl.worksheet.cell_range import CellRange

    usual = WorksheetReader.bind_cells
    total = 0  # over all sheets
    covered = {}

    def counted(reader: Any) -> None:
        usual(reader)
        # The library goes on to create every cell of these ranges, empty or not.
        merged, links = reader.parser.merged_cells, reader.parser.hyperlinks
        refs = [m.ref for m in merged.mergeCell] if merged else []
        refs += [link.ref for link in links.hyperlink] if links else []
        nonlocal total
        total += sum(size["rows"] * size["columns"] for size in (CellRange(r).size for r in refs))
        if total > MAX_CELLS:
            raise NotChecked("merged or linked cells cover too large an area")
        cells = reader.ws._cells
        for merge in merged.mergeCell if merged else []:
            for row, column in [*CellRange(merge.ref).cells][1:]:
                if (row, column) in cells and cells[row, column].value is not None:
                    covered[reader.ws.title, row, column] = cells[row, column].value

    WorksheetReader.bind_cells = counted
    try:
        return openpyxl.load_workbook(path, data_only=True), covered
    finally:
        WorksheetReader.bind_cells = usual


def _read_xlsx(path: Path) -> Reading:
    from openpyxl.utils import get_column_letter

    book, covered = _open_book(path)
    colors = _ExcelColors(book)
    out = _Builder()
    for sheet in book.worksheets:
        if sheet.max_row * sheet.max_column > MAX_CELLS:
            raise NotChecked(f"sheet {sheet.title!r} is too large")
        sheet_reason = None if sheet.sheet_state == "visible" else "hidden sheet"
        conditionals = _conditionals(sheet)
        usual = sheet.sheet_format
        hidden_columns: set[int] = set()
        if usual.defaultColWidth is not None and usual.defaultColWidth < 0.3:
            hidden_columns.update(range(1, sheet.max_column + 1))
        for dimension in sheet.column_dimensions.values():
            if dimension.min:
                columns = range(dimension.min, min(dimension.max, sheet.max_column) + 1)
                if dimension.hidden or dimension.width < 0.3:
                    hidden_columns.update(columns)
                else:
                    hidden_columns.difference_update(columns)
        out.add(f"=== Sheet: {sheet.title} ===", sheet.title, sheet_reason)
        out.end()
        for row in sheet.iter_rows():
            row_size = sheet.row_dimensions[row[0].row]
            height = usual.defaultRowHeight if row_size.height is None else row_size.height
            row_hidden = row_size.hidden or (height is not None and height <= TINY_PT)
            for cell in row:
                under = covered.get((sheet.title, cell.row, cell.column))
                value = cell.value if under is None else under
                if value is None:
                    continue
                reason = (
                    sheet_reason
                    or (None if under is None else "covered by a merged cell")
                    or ("hidden row" if row_hidden else None)
                    or ("hidden column" if cell.column in hidden_columns else None)
                    or _cell_reason(cell, colors, conditionals)
                )
                where = f"{sheet.title}!{get_column_letter(cell.column)}{cell.row}"
                out.add(str(value), where, reason)
                out.end("\t")
            out.end()
    return out.done()


# --- PowerPoint ---------------------------------------------------------------

# (scale x, scale y, offset x, offset y) from a shape's own units to the slide's.
_Transform = tuple[float, float, float, float]
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_C = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"


def _slide_font_size(piece: Any, paragraph: Any, body: Any) -> float:
    """Points, as far as the slide itself says: the piece, its paragraph, the shape's levels."""
    own = paragraph.find(f"{_A}pPr")
    level = int(own.get("lvl") or 0) + 1 if own is not None else 1
    places = [
        piece.find(f"{_A}rPr"),
        paragraph.find(f"{_A}pPr/{_A}defRPr"),
        body.find(f"{_A}lstStyle/{_A}lvl{level}pPr/{_A}defRPr"),
        body.find(f"{_A}lstStyle/{_A}defPPr/{_A}defRPr"),
    ]
    size = next((int(p.get("sz")) / 100 for p in places if p is not None and p.get("sz")), None)
    fit = body.find(f"{_A}bodyPr/{_A}normAutofit")
    scale = (fit.get("fontScale") or "100000") if fit is not None else "100000"
    percent = float(scale[:-1]) if scale.endswith("%") else int(scale) / 1000
    return (18 if size is None else size) * percent / 100


def _read_pptx(path: Path) -> Reading:
    from pptx import Presentation

    deck = Presentation(str(path))
    width, height = deck.slide_width or 0, deck.slide_height or 0
    out = _Builder()

    def text_frame(frame: Any, where: str, reason: str | None) -> None:
        body = frame._txBody
        box = body.find(f"{_A}bodyPr")
        gaps = [int(box.get(k) or 0) for k in ("lIns", "tIns", "rIns", "bIns")]
        if not reason and max(map(abs, gaps)) >= min(width, height):
            reason = "off the slide"
        for paragraph in body.iter(f"{_A}p"):
            for piece in paragraph.iter(f"{_A}r", f"{_A}fld", f"{_A}br"):
                if piece.tag == f"{_A}br":
                    out.add("\n")
                    continue
                tiny = _slide_font_size(piece, paragraph, body) <= TINY_PT
                text = piece.findtext(f"{_A}t") or ""
                out.add(text, where, reason or ("tiny font" if tiny else None))
            out.end()

    def chart(space: Any, where: str, reason: str | None) -> None:
        for plot in space.iterfind(f"{_C}chart/{_C}plotArea/*"):
            for number, series in enumerate(plot.iterfind(f"{_C}ser")):
                names = series.xpath("./c:cat//c:v/text() | ./c:xVal//c:v/text()")
                if names and number == 0:
                    out.add(" ".join(names) + " ", where, reason)
                pieces = series.xpath(
                    "./c:tx//c:v/text() | ./c:val//c:v/text() | ./c:yVal//c:v/text()"
                )
                out.add(" ".join(pieces), where, reason)
                out.end()

    def shapes(items: Any, where: str, reason: str | None, transform: _Transform) -> None:
        sx, sy, ox, oy = transform
        for shape in items:
            why = reason
            properties = next(iter(shape._element.xpath("./*/p:cNvPr")), None)
            if not why and properties is not None and properties.get("hidden") in ("1", "true"):
                why = "hidden shape"
            if not why and None not in (shape.left, shape.top, shape.width, shape.height):
                left, top = ox + sx * shape.left, oy + sy * shape.top
                right, bottom = left + sx * shape.width, top + sy * shape.height
                if right <= 0 or bottom <= 0 or left >= width or top >= height:
                    why = "off the slide"
            if shape.shape_type == 6:  # group
                inner = transform
                frame = next(iter(shape._element.xpath("./p:grpSpPr/a:xfrm")), None)
                if frame is not None and frame.find(frame.tag[:-4] + "chExt") is not None:
                    offset, extent = (frame.find(frame.tag[:-4] + n) for n in ("chOff", "chExt"))
                    gx = sx * shape.width / (int(extent.get("cx")) or 1)
                    gy = sy * shape.height / (int(extent.get("cy")) or 1)
                    inner = (
                        gx,
                        gy,
                        ox + sx * shape.left - gx * int(offset.get("x")),
                        oy + sy * shape.top - gy * int(offset.get("y")),
                    )
                shapes(shape.shapes, where, why, inner)
            elif shape.has_text_frame:
                text_frame(shape.text_frame, where, why)
            elif getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    for cell in row.cells:
                        text_frame(cell.text_frame, where, why)
            elif getattr(shape, "has_chart", False) and shape.has_chart:
                chart(shape.chart._chartSpace, where, why)

    for number, slide in enumerate(deck.slides, 1):
        slide_hidden = slide._element.get("show") in ("0", "false")
        shapes(
            slide.shapes, f"slide {number}", "hidden slide" if slide_hidden else None, (1, 1, 0, 0)
        )
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            text_frame(
                slide.notes_slide.notes_text_frame,
                f"slide {number} notes",
                "hidden slide" if slide_hidden else None,
            )
    return out.done()


# --- PDF ----------------------------------------------------------------------


_Box = tuple[float, float, float, float]
_Boxes = dict[int, list[_Box]]  # by row of the page, so that few have to be compared


@dataclass(frozen=True)
class _Glyph:
    """A letter as PDFium, the engine in Chrome, puts it on the page."""

    text: str
    origin: tuple[float, float]  # in the page's own coordinates
    mode: int  # 3 and 7 leave no ink
    shown: bool | None  # None when there is no ink where the letter should be


def _drawn(page: Any) -> list[_Glyph]:
    """Draws the page with and without its text to see which letters make a difference.

    A letter can be seen when the text changes the picture under its ink but not all around it.
    """
    import ctypes

    import pypdfium2.raw as pdfium
    from PIL import Image, ImageChops

    pairs = [ctypes.c_double() for _ in range(4)]
    refs = [ctypes.byref(value) for value in pairs]
    textpage = page.get_textpage()
    places: list[tuple[str, tuple[float, float], int, _Box]] = []
    owners: dict[int, Any] = {}
    outer: dict[int, _Box] = {}
    for index in range(textpage.count_chars()):
        owner = pdfium.FPDFText_GetTextObject(textpage, index)
        if not owner or not pdfium.FPDFText_GetCharOrigin(textpage, index, *refs[:2]):
            continue  # a space or line break that PDFium adds by itself
        origin = pairs[0].value, pairs[1].value
        pdfium.FPDFText_GetCharBox(textpage, index, *refs)
        left, right, bottom, top = (value.value for value in pairs)
        key = ctypes.cast(owner, ctypes.c_void_p).value or 0
        owners[key] = owner
        a, b, c, d = outer.get(key, (left, bottom, right, top))
        outer[key] = min(a, left), min(b, bottom), max(c, right), max(d, top)
        letter = chr(pdfium.FPDFText_GetUnicode(textpage, index))
        places.append((letter, origin, key, (left, bottom, right, top)))

    # Text that overlaps goes into different layers, so that each letter's own ink is known.
    layers: list[_Boxes] = []
    layer_of: dict[int, int] = {}
    for key, (left, bottom, right, top) in outer.items():
        rows = range(int(bottom // 20), int(top // 20) + 1)

        def is_free(
            layer: _Boxes, box: _Box = (left, bottom, right, top), rows: range = rows
        ) -> bool:
            return not any(
                box[0] < c and a < box[2] and box[1] < d and b < box[3]
                for row in rows
                for a, b, c, d in layer.get(row, ())
            )

        number = next((n for n, layer in enumerate(layers) if is_free(layer)), len(layers))
        if number == MAX_LAYERS:
            raise NotChecked("too much text on top of other text")
        if number == len(layers):
            layers.append({})
        layer_of[key] = number
        for row in rows:
            layers[number].setdefault(row, []).append((left, bottom, right, top))

    width, height = page.get_size()
    scale = min(DRAW_SCALE, (MAX_PIXELS / (width * height)) ** 0.5)

    def draw(paper: tuple[int, int, int, int], notes: bool) -> Any:
        return page.render(scale=scale, fill_color=paper, draw_annots=notes).to_pil().convert("RGB")

    def gap(one: Any, other: Any) -> Any:
        """The largest difference in red, green or blue, per pixel."""
        red, green, blue = ImageChops.difference(one, other).split()
        return ImageChops.lighter(ImageChops.lighter(red, green), blue)

    white, pink = (255, 255, 255, 255), (255, 0, 255, 255)
    finished = draw(white, True)
    objects = list(page.get_objects(max_depth=50))
    texts = [o for o in objects if o.type == pdfium.FPDF_PAGEOBJ_TEXT]
    modes = {}
    for item in texts:
        modes[ctypes.cast(item.raw, ctypes.c_void_p).value] = pdfium.FPDFTextObj_GetTextRenderMode(
            item
        )
        pdfium.FPDFPageObj_SetIsActive(item, False)
    change = gap(finished, draw(white, True))
    for item in objects:
        if item.type not in (pdfium.FPDF_PAGEOBJ_TEXT, pdfium.FPDF_PAGEOBJ_FORM):
            pdfium.FPDFPageObj_SetIsActive(item, False)

    around = change.point(lambda v: 255 * (v > NEAR))
    empty = Image.new("RGB", finished.size, pink[:3])
    pictures = []
    for number in range(len(layers)):
        members = [owners[key] for key, layer in layer_of.items() if layer == number]
        for owner in members:
            pdfium.FPDFPageObj_SetFillColor(owner, 0, 0, 0, 255)
            pdfium.FPDFPageObj_SetStrokeColor(owner, 0, 0, 0, 255)
            pdfium.FPDFPageObj_SetIsActive(owner, True)
        cover = gap(draw(pink, False), empty)
        for owner in members:
            pdfium.FPDFPageObj_SetIsActive(owner, False)
        # Pixels: 1 ink that changed the page, 2 ink that did not, 3 and 4 the same without ink.
        ink = cover.point(lambda v: 255 * (v >= 40))
        bare = cover.point(lambda v: 255 * (v <= 10))
        needed = cover.point(lambda v: v * NEAR // 255)  # the edge of a letter is paler
        changed = ImageChops.subtract(change, needed).point(lambda v: 255 * (v > 0))
        picture = Image.new("L", finished.size)
        picture.paste(2, mask=ink)
        picture.paste(1, mask=ImageChops.darker(ink, changed))
        picture.paste(4, mask=bare)
        picture.paste(3, mask=ImageChops.darker(bare, around))
        pictures.append(picture)

    # From the page's coordinates to pixels, whatever its rotation and crop.
    fine = 64
    size = round(finished.width * fine), round(finished.height * fine)
    dx, dy = ctypes.c_int(), ctypes.c_int()

    def pixel(x: float, y: float) -> tuple[float, float]:
        pdfium.FPDF_PageToDevice(page, 0, 0, *size, 0, x, y, ctypes.byref(dx), ctypes.byref(dy))
        return dx.value / fine, dy.value / fine

    glyphs = []
    for letter, origin, key, (left, bottom, right, top) in places:
        (x0, y0), (x1, y1) = pixel(left, bottom), pixel(right, top)
        x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
        # PDFium moves letters to whole pixels, so a thin one such as "_" can lie just outside.
        thin_x, thin_y = int(x1 - x0 < 3), int(y1 - y0 < 3)
        box = int(x0) - thin_x, int(y0) - thin_y, int(x1) + 1 + thin_x, int(y1) + 1 + thin_y
        shown = None
        if box[2] > 0 and box[3] > 0 and box[0] < finished.width and box[1] < finished.height:
            picture = pictures[layer_of[key]]
            _, seen, unseen, *_ = picture.crop(box).histogram()
            if seen + unseen:
                edge = max(2, round(0.15 * max(x1 - x0, y1 - y0)))
                wide = box[0] - edge, box[1] - edge, box[2] + edge, box[3] + edge
                _, _, _, moved, still, *_ = picture.crop(wide).histogram()
                share = moved / (moved + still) if moved + still else 0.0
                shown = abs(seen / (seen + unseen) - share) >= 0.5
        glyphs.append(_Glyph(letter, origin, modes.get(key, 0), shown))
    return glyphs


def _pdf_reasons(page: Any, glyphs: list[_Glyph]) -> dict[int, str]:
    """Reason per hidden character, keyed by the identity of its record."""
    left, top, right, bottom = page.cropbox
    # pdfplumber turns the page before it reads it, so the drawn letters are turned the same way.
    x0, y0, x1, y1 = page.page_obj.mediabox
    turn: Callable[[float, float], tuple[float, float]] = {
        90: lambda x, y: (y - y0, x1 - x),
        180: lambda x, y: (x1 - x, y1 - y),
        270: lambda x, y: (y1 - y, x - x0),
    }.get(page.page_obj.rotate, lambda x, y: (x - x0, y - y0))
    cells = defaultdict[tuple[int, int], list[tuple[float, float, _Glyph]]](list)
    for glyph in glyphs:
        x, y = turn(*glyph.origin)
        cells[int(x // 10), int(y // 10)].append((x, y, glyph))

    def nearest(char: Any) -> list[_Glyph]:
        x, y = char["matrix"][4:]
        reach = max(1.0, 0.5 * char["size"])
        found = [
            (math.dist((x, y), (a, b)) + (0 if glyph.text == char["text"] else 0.2 * reach), glyph)
            for column in range(int((x - reach) // 10), int((x + reach) // 10) + 1)
            for row in range(int((y - reach) // 10), int((y + reach) // 10) + 1)
            for a, b, glyph in cells.get((column, row), ())
            if math.dist((x, y), (a, b)) <= reach
        ]
        best = min((distance for distance, _ in found), default=0.0)
        return [glyph for distance, glyph in found if distance <= best + 0.02 * reach]

    matches = {id(c): nearest(c) for c in page.chars if not c["text"].isspace()}
    # A scanned page is one picture with its recognised text laid invisibly over it.
    covered = any(i["width"] * i["height"] >= 0.8 * page.width * page.height for i in page.images)
    unseen = {key for key, found in matches.items() if found and found[0].mode in (3, 7)}
    scanned = covered and len(unseen) >= 0.9 * len(matches)
    reasons: dict[int, str] = {}
    reason: str | None = None
    for char in page.chars:
        key, text = id(char), char["text"]
        if text.isspace():
            pass  # a space goes with the letter before it
        elif (
            char["x1"] <= left
            or char["x0"] >= right
            or char["bottom"] <= top
            or char["top"] >= bottom
        ):
            reason = "off the page"
        elif key in unseen:
            reason = None if scanned else "invisible drawing mode"
        elif char["size"] <= TINY_PT:
            reason = "tiny font"
        elif len(text) > 3 and not re.fullmatch(r"\(cid:\d+\)", text):
            reason = "one drawn letter that reads as several"
        elif not matches[key] or any(glyph.shown is None for glyph in matches[key]):
            reason = "not drawn on the page"
        elif not all(glyph.shown for glyph in matches[key]):
            reason = f"covered, or {SAME}"
        else:
            reason = None
        if reason:
            reasons[key] = reason
    return reasons


def _read_pdf(path: Path) -> Reading:
    import pdfplumber
    import pypdfium2

    reading = Reading()
    visible, full = [], []
    with pdfplumber.open(path) as pdf, pypdfium2.PdfDocument(path) as drawing:
        if len(pdf.pages) != len(drawing):
            raise NotChecked("two PDF programs disagree on the number of pages")
        for number, page in enumerate(pdf.pages):
            everything = page.extract_text() or ""
            full.append(everything)
            reasons = _pdf_reasons(page, _drawn(drawing[number])) if page.chars else {}
            if not reasons:
                visible.append(everything)
            else:
                shown = page.filter(lambda o, r=reasons: id(o) not in r)
                visible.append(shown.extract_text() or "")
                for reason in dict.fromkeys(reasons.values()):
                    only = page.filter(lambda o, r=reasons, w=reason: r.get(id(o)) == w)
                    for line in (only.extract_text() or "").splitlines():
                        if line.strip():
                            reading.hidden.append(Hidden(line, f"page {page.page_number}", reason))
            page.close()
    reading.visible, reading.full = "\n".join(visible), "\n".join(full)
    return reading


# --- HTML and email -------------------------------------------------------------


@dataclass(frozen=True)
class _Look:
    reason: str | None = None
    color: Color | None = BLACK  # None when the page names one this code does not know
    alpha: float = 1.0  # how solid the text colour is
    fade: float = 1.0  # the opacity of this element and all around it
    # Every background the text may stand on. None is a picture or an unknown colour.
    behind: frozenset[Color | None] = frozenset({WHITE})
    size: float | None = 12.0  # the smallest the text may be, None when unknown
    variables: frozenset[str] = frozenset()  # CSS variables set in a style attribute so far
    root: float | None = 12.0  # the size of the whole page, which rem goes by


# What the names mean in a light window. Outlook writes "windowtext" in most of its emails.
_SYSTEM_COLORS = dict.fromkeys(("windowtext", "canvastext", "buttontext", "fieldtext"), BLACK)
_SYSTEM_COLORS |= dict.fromkeys(("window", "canvas", "field"), WHITE)
_SYSTEM_COLORS |= {"linktext": (0, 0, 238), "visitedtext": (85, 26, 139), "graytext": (109,) * 3}
_PARENT = {"inherit", "unset", "revert", "revert-layer"}
_FONT_SIZES = {"xx-small": 7, "x-small": 7.5, "small": 10, "medium": 12, "large": 13.5}
_FONT_SIZES |= {"x-large": 18, "xx-large": 24, "xxx-large": 36}
# Points in one unit. A share of the window or of the parent has no fixed size, so 6 stands in.
_CSS_UNITS = {"px": 0.75, "pt": 1, "pc": 12, "in": 72, "cm": 28.35, "mm": 2.835, "q": 0.709}
_CSS_UNITS |= dict.fromkeys(("vw", "vh", "vmin", "vmax"), 6)
_ALPHA_SEEN = 0.1
_SMALLER = 1 / 1.2  # what "smaller" and <small> do in a browser


def _css_color(value: Any) -> tuple[Color, float] | None:
    """The colour of a CSS value and how solid it is, or None when it is not understood."""
    from tinycss2.color4 import parse_color

    if isinstance(value, str) and value.strip().lower() in _SYSTEM_COLORS:
        return _SYSTEM_COLORS[value.strip().lower()], 1.0
    found = parse_color(value)
    if found is None or isinstance(found, str):
        return None
    try:
        found = found.to("srgb")
    except NotImplementedError:  # lab, oklch and the like
        return None
    red, green, blue = (round(255 * min(1.0, max(0.0, v or 0.0))) for v in found.coordinates)
    return (red, green, blue), found.alpha


def _old_color(value: str) -> Color | None:
    """An attribute such as bgcolor. The HTML standard makes a colour out of almost any text."""
    value = value.strip(" \t\n\f\r").lower()
    if not value or value == "transparent":
        return None
    if re.fullmatch(r"[a-z]+|#[0-9a-f]{3}", value) and value not in _SYSTEM_COLORS:
        if found := _css_color(value):
            return found[0]
    digits = re.sub(r"[^0-9a-f]", "0", re.sub(r"[^\0-\uffff]", "00", value)[:128].removeprefix("#"))
    digits += "0" * (-len(digits) % 3 if digits else 3)
    size = len(digits) // 3
    parts = [digits[n * size : (n + 1) * size][-8:] for n in range(3)]
    while len(parts[0]) > 2 and all(part[0] == "0" for part in parts):
        parts = [part[1:] for part in parts]
    red, green, blue = (int(part[:2], 16) for part in parts)
    return red, green, blue


def _mixed(top: Color, bottom: Color, alpha: float) -> Color:
    red, green, blue = (round(b + alpha * (t - b)) for t, b in zip(top, bottom, strict=True))
    return red, green, blue


@dataclass(frozen=True)
class _Rule:
    name: str
    tokens: list[Any]
    text: str

    @property
    def number(self) -> float | None:
        """A plain number or a percentage, as a share."""
        if len(self.tokens) != 1 or self.tokens[0].type not in ("number", "percentage"):
            return None
        token = self.tokens[0]
        return float(token.value) / (100 if token.type == "percentage" else 1)


def _finite(value: float) -> float:
    return max(-1e6, min(1e6, value))  # like a browser, which also cuts off 1e999


def _length(
    token: Any,
    parent: float | None = 12.0,
    root: float | None = 12.0,
    whole: float | None = 600.0,  # what 100% stands for: a window or a parent box
) -> float | None:
    """A CSS length in points, or None when it is not one or rests on a size that is unknown."""
    if token.type in ("dimension", "percentage") and token.value == 0:
        return 0.0
    if token.type == "percentage":
        return None if whole is None else whole * _finite(token.value) / 100
    if token.type == "number":
        return 0.0 if token.value == 0 else None
    if token.type != "dimension":
        return None
    unit = _CSS_UNITS.get(token.lower_unit)
    if token.lower_unit in ("em", "ex", "ch", "rem"):
        base = root if token.lower_unit == "rem" else parent
        unit = None if base is None else base * (0.5 if token.lower_unit in ("ex", "ch") else 1)
    return _finite(token.value) * unit if unit is not None else None


def _without_variables(tokens: list[Any], known: frozenset[str]) -> list[Any] | None:
    """Puts the fallback in place of a variable that no style attribute sets.

    Its value can then only come from a stylesheet, which this code does not read. Without a
    fallback the answer is None. A variable that is set in the page stays, and is not understood.
    """
    out = []
    for token in tokens:
        if token.type != "function" or token.lower_name != "var":
            out.append(token)
            continue
        parts = [t for t in token.arguments if t.type not in ("whitespace", "comment")]
        if not parts or parts[0].type != "ident" or parts[0].value in known:
            out.append(token)
        elif len(parts) < 3:
            return None
        else:
            fallback = _without_variables(parts[2:], known)
            if fallback is None:
                return None
            out += fallback
    return out


def _rules(style: str, known: frozenset[str]) -> tuple[list[_Rule], frozenset[str]]:
    """The declarations of a style, the one a browser prefers last, and the variables set so far."""
    import tinycss2

    found = [
        rule
        for rule in tinycss2.parse_declaration_list(style, skip_comments=True, skip_whitespace=True)
        if rule.type == "declaration"
    ]
    known |= {rule.name for rule in found if rule.name.startswith("--")}
    rules = []
    for rule in sorted(found, key=lambda rule: bool(rule.important)):
        written = [token for token in rule.value if token.type not in ("whitespace", "comment")]
        tokens = _without_variables(written, known)
        if tokens is None:
            rules.append(_Rule(rule.lower_name, [], "unset"))
            continue
        text = " ".join(token.serialize() for token in tokens).lower()
        rules.append(_Rule(rule.lower_name, tokens, re.sub(r"/\*.*?\*/", "", text)))
    return rules, known


_CANNOT_TELL = "a style that could not be checked"


def _reach(name: str, placed: bool) -> float | None:
    """How far a property has to move text before it has left the page: 100 or 800 pixels."""
    if name.startswith("margin"):
        return 600
    if name == "text-indent" or (
        placed and name.startswith(("left", "top", "right", "bottom", "inset"))
    ):
        return 75
    return None


def _css_hides(rules: list[_Rule], size: float | None, root: float | None) -> str | None:
    """A browser skips values it does not know, so any value that hides counts.

    A calculation, or a variable that the page itself sets, is reported and not worked out.
    """
    words = defaultdict[str, set[str]](set)
    for rule in rules:
        words[rule.name] |= set(rule.text.split()) | ({"var("} if "var(" in rule.text else set())
    if "none" in words["display"]:
        return "display:none"
    if {"hidden", "collapse"} & words["visibility"]:
        return "visibility:hidden"
    if any("var(" in words[n] for n in ("display", "visibility", "clip", "clip-path", "transform")):
        return _CANNOT_TELL
    placed = bool({"absolute", "fixed", "relative", "var("} & words["position"])
    overflow = words["overflow"] | words["overflow-x"] | words["overflow-y"]
    cut = bool({"hidden", "clip", "var("} & overflow)
    for rule in rules:
        reach = _reach(rule.name, placed)
        box = cut and rule.name in ("height", "max-height", "width", "max-width")
        if reach or box:
            if any(token.type == "function" for token in rule.tokens):
                return _CANNOT_TELL
            lengths = [n for t in rule.tokens if (n := _length(t, size, root)) is not None]
            unknown = [t for t in rule.tokens if t.type == "dimension"]
            unknown = [t for t in unknown if _length(t, size, root) is None]
            if any(box or t.value < 0 for t in unknown):
                return _CANNOT_TELL
            if reach and min(lengths, default=0) <= -reach:
                return "off-screen"
            if box and min(lengths, default=1) <= 0.75:
                return "box with no size"
        if rule.name in ("clip-path", "clip", "transform") and re.search(
            r"inset\(\s*(?:[5-9]\d|100)%|circle\(\s*0|rect\(\s*[01](?:px)?[\s,]"
            r"|scale[xy3d]*\(\s*0[\s,.0]*\)",
            rule.text,
        ):
            return "clipped or scaled to nothing"
    return None


def _css_behind(
    rule: _Rule, parent: _Look, now: frozenset[Color | None]
) -> frozenset[Color | None]:
    """The backgrounds that are possible after one more rule."""
    if rule.name == "background-image":
        return now if rule.text in {"none", *_PARENT, "initial"} else now | {None}
    if rule.text in {"none", "initial", *_PARENT}:
        return parent.behind
    known = _css_color(rule.tokens[0]) if len(rule.tokens) == 1 else None
    if known is None:
        # A picture, or something this code cannot follow. A browser may also skip the whole rule.
        plain = [found for token in rule.tokens if (found := _css_color(token))]
        return now | {None} | {color for color, _ in plain}
    color, alpha = known
    return frozenset(
        _mixed(color, below, alpha) if below else (color if alpha == 1 else None)
        for below in parent.behind
    )


def _css_size(rule: _Rule, look: _Look, now: float | None) -> float | None:
    """The smallest size the text may have after one more rule."""
    parent = look.size
    if rule.text in _PARENT:
        return parent
    if rule.name == "font-size" and len(rule.tokens) == 1:
        token = rule.tokens[0]
        if rule.text in ("smaller", "larger"):
            step = _SMALLER if rule.text == "smaller" else 1 / _SMALLER
            return None if parent is None else parent * step
        if token.type == "ident":
            return {**_FONT_SIZES, "initial": 12.0}.get(rule.text, now)
        if token.type == "number" and now is not None:  # old pages: pixels, or no effect at all
            return min(token.value * 0.75, now)
        if token.type == "function" and token.lower_name in ("min", "max", "clamp"):
            parts = [t for t in token.arguments if t.type not in ("whitespace", "comment")]
            sizes = [_length(t, parent, look.root, parent) for t in parts if t != ","]
            smallest = min((s for s in sizes if s is not None), default=0.0)
            return smallest if None not in sizes and smallest > TINY_PT else None
        return _length(token, parent, look.root, parent)
    if rule.name == "font-size":
        return now  # no browser accepts more than one value
    # font: the size is the first length. The rule may be invalid, so the old size stays possible.
    for token in rule.tokens:
        if token.type == "function":
            return None
        if token.type == "ident" and token.lower_value in ("smaller", "larger", *_FONT_SIZES):
            word = _Rule("font-size", [token], token.lower_value)
            size = _css_size(word, look, now)
            return None if now is None or size is None else min(size, now)
        if token.type in ("dimension", "percentage") or (
            token.type == "number" and not token.value
        ):
            size = _length(token, parent, look.root, parent)
            return None if now is None or size is None else min(size, now)
    return now


def _html_look(element: Any, look: _Look) -> _Look:
    if look.reason:
        return look
    if element.get("hidden") is not None or element.tag == "template":
        return _Look("hidden attribute")
    style = element.get("style") or ""
    if len(style) > MAX_STYLE_CHARS:
        return _Look("a style too long to check")
    rules, variables = _rules(style, look.variables)
    color, alpha, behind, size = look.color, look.alpha, look.behind, look.size
    if element.tag in ("body", "table", "thead", "tbody", "tfoot", "tr", "td", "th"):
        if written := element.get("bgcolor"):
            known = _old_color(written)
            behind = frozenset({known}) if known else behind | {None}
        if element.get("background"):
            behind |= {None}
    if written := {"font": element.get("color"), "body": element.get("text")}.get(element.tag):
        color = _old_color(written)
    if element.tag in ("small", "sub", "sup") and size is not None:
        size *= _SMALLER
        look = replace(look, size=size)  # "revert" goes back to this size
    fade = 1.0
    for rule in rules:
        if rule.name == "color":
            if rule.text in _PARENT | {"currentcolor"}:
                color, alpha = look.color, look.alpha
            else:
                known_color = _css_color("windowtext" if rule.text == "initial" else rule.text)
                color, alpha = known_color or (None, 1.0)
        elif rule.name in ("background", "background-color", "background-image"):
            behind = _css_behind(rule, look, behind)
        elif rule.name in ("font", "font-size"):
            size = _css_size(rule, look, size)
        elif rule.name == "opacity" and rule.text not in _PARENT | {"initial"}:
            if rule.number is None:
                return _Look("an opacity that could not be checked")
            fade = min(1.0, max(0.0, rule.number))
    root = size if element.tag == "html" else look.root
    if reason := _css_hides(rules, size, root):
        return _Look(reason)
    if len(behind) > 20:
        return _Look("a style too long to check")
    fade *= look.fade
    if alpha * fade <= _ALPHA_SEEN:
        return _Look("zero opacity" if fade <= _ALPHA_SEEN else "transparent text")
    return _Look(None, color, alpha, fade, behind, size, variables, root)


def _look_reason(look: _Look) -> str | None:
    if look.reason:
        return look.reason
    if look.size is None:
        return "a font size that could not be checked"
    if look.size <= TINY_PT:
        return "tiny font"
    if look.color is None:
        return UNSURE
    found = {
        _color_reason(_mixed(look.color, paper or WHITE, look.alpha * look.fade), paper)
        for paper in look.behind
    }
    if found == {None}:
        return None
    return SAME if found == {SAME} else UNSURE


def _html(markup: str, where: str, *, blank: bool = False) -> tuple[Any, Reading]:
    """Reads the markup; with blank=True also empties the hidden text in the returned tree."""
    import lxml.html

    if not markup.strip():
        return None, Reading()
    # Some versions of the parser stop at a zero byte or a limit without a word. The mark at the
    # end shows whether everything was read; it is random so that a page cannot carry it.
    end = secrets.token_hex(16)
    markup = f"{markup.replace(chr(0), chr(0xFFFD))}<!--{end}-->"
    # Parsed from bytes because lxml refuses text that carries its own encoding declaration.
    parser = lxml.html.HTMLParser(encoding="utf-8", huge_tree=False, no_network=True)
    tree = lxml.html.document_fromstring(markup.encode("utf-8", "replace"), parser=parser)
    parts = [*reversed([*tree.itersiblings(preceding=True)]), tree, *tree.itersiblings()]
    marked = [e for part in parts for e in part.iter() if end in f"{e.text}{e.tail}"]
    for element in marked:
        element.text = re.sub(f"(<!--)?{end}(-->)?", "", element.text or "")
        element.tail = re.sub(f"(<!--)?{end}(-->)?", "", element.tail or "")
    if not marked or any(entry.level_name == "FATAL" for entry in parser.error_log):
        raise NotChecked("the page is nested too deeply or broken, so part of it was not read")
    out = _Builder()

    def add(text: str, reason: str | None) -> str:
        """Returns what may stay in the page."""
        if reason:
            out.add(text, where, reason)
            return " "
        text, found = _without_invisible(text)
        out.add(text)
        for item in found:
            out.add(item.text, where, item.reason)
        return text

    def walk(element: Any, look: _Look) -> None:
        if not isinstance(element.tag, str):  # a comment
            text = element.text or ""
            if not text.lstrip().lower().startswith(("[if", "<![endif", "[endif")):
                out.add(text, where, "HTML comment")
            if blank:
                element.text = ""
            return
        if element.tag in ("script", "style", "head"):
            return
        look = _html_look(element, look)
        reason = _look_reason(look)
        if element.text:
            kept = add(element.text, reason)
            element.text = kept if blank else element.text
        for child in element:
            walk(child, look)
            if child.tail:
                kept = add(child.tail, reason)
                child.tail = kept if blank else child.tail
        if element.tag in ("p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6"):
            out.end()
        elif element.tag in ("td", "th"):
            out.end("\t")

    for part in parts:
        walk(part, _Look())
    return tree, out.done()


def strip_html(markup: str) -> tuple[str, list[Hidden]]:
    """Returns the page with inline-hidden text emptied, and what was taken out.

    A page that cannot be checked comes back empty, like a file in guard().
    """
    import lxml.html

    if len(markup) > MAX_PAGE_CHARS:
        return "", [Hidden("", "web page", "not checked: the page is too large")]
    try:
        tree, reading = _html(markup, "web page", blank=True)
        if not reading.hidden:
            return markup, []
        return lxml.html.tostring(tree, encoding="unicode"), reading.hidden
    except Exception as error:  # it runs inside the caller, who must not crash on a hostile page
        return "", [Hidden("", "web page", f"not checked: {type(error).__name__}")]


# Older encodings that browsers still honour. Any other name means UTF-8 to this reader.
_OLD_ENCODINGS = (
    r"iso-8859-\d{1,2}|windows-125\d|shift_jis|euc-(?:jp|kr)|gb2312|gbk|gb18030|big5|koi8-[ru]"
)


def _read_html(path: Path) -> Reading:
    data = path.read_bytes()
    named = re.search(rb"charset\s*=\s*[\"']?\s*([\w-]+)", data[:2048])
    encoding = named[1].decode("ascii", "replace").lower() if named else ""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    elif data.startswith(codecs.BOM_UTF8) or not re.fullmatch(_OLD_ENCODINGS, encoding):
        encoding = "utf-8-sig"
    elif encoding == "iso-8859-1":
        encoding = "windows-1252"  # what browsers do
    return _html(data.decode(encoding, "replace"), "page")[1]


def _read_eml(path: Path) -> Reading:
    message = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    head = "".join(f"{n}: {message.get(n, '')}\n" for n in ("From", "To", "Cc", "Subject", "Date"))
    names = [
        p.get_filename() or "unnamed"
        for p in message.walk()
        if p.get_content_disposition() == "attachment"
    ]
    foot = f"\nAttachments: {', '.join(names)}" if names else ""
    # Same choice of body as Irys: the plain part when there is one.
    body = message.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body is not None else ""
    if body is not None and body.get_content_type() == "text/html":
        reading = _html(text, "email body")[1]
    else:
        reading = Reading(text, text)
    reading.visible = head + reading.visible + foot
    reading.full = head + reading.full + foot
    return reading


# --- Entry points -----------------------------------------------------------------

_READERS: dict[str, Callable[[Path], Reading]] = {
    ".docx": _read_docx,
    ".xlsx": _read_xlsx,
    ".pptx": _read_pptx,
    ".pdf": _read_pdf,
    ".eml": _read_eml,
    ".html": _read_html,
    ".htm": _read_html,
}
SUPPORTED = frozenset(_READERS) | PLAIN_TEXT


def _read_here(path: Path) -> Reading:
    suffix = path.suffix.lower()
    if path.stat().st_size > MAX_FILE_BYTES:
        raise NotChecked(f"larger than {MAX_FILE_BYTES // 1_000_000} MB")
    if suffix in PLAIN_TEXT:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        return Reading(text, text)
    if suffix not in _READERS:
        raise NotChecked(f"{suffix or 'no extension'} is not supported")
    if suffix in (".docx", ".xlsx", ".pptx"):
        with zipfile.ZipFile(path) as archive:
            if sum(i.file_size for i in archive.infolist()) > MAX_UNZIPPED_BYTES:
                raise NotChecked("unpacks to more than 500 MB")
    return _READERS[suffix](path)


def _read_checked(path: Path) -> Reading:
    reading = _read_here(path)
    reading.visible, found = _without_invisible(reading.visible)
    reading.hidden += found
    return reading


def read(path: Path) -> Reading:
    """Reads one file in its own process, so a hostile file can only fail itself."""
    # shortcut: time is capped but memory is not, add a memory limit before running as a service
    environment = {k: v for k, v in os.environ.items() if k != "CMAP_PATH"}
    command = [sys.executable, "-I", "-m", "poisoncheck.hidden", str(Path(path).absolute())]
    try:
        result = subprocess.run(  # noqa: S603
            command, capture_output=True, timeout=READ_TIMEOUT_S, env=environment, check=False
        )
    except subprocess.TimeoutExpired:
        raise NotChecked(f"took longer than {READ_TIMEOUT_S} seconds") from None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise NotChecked("the reader crashed on this file") from None
    if "error" in data:
        raise NotChecked(data["error"])
    return Reading(data["visible"], data["full"], [Hidden(**h) for h in data["hidden"]])


def guard(path: Path, text: str) -> tuple[str, list[Hidden]]:
    """For an ingestion step: the text it may pass on, and what was withheld.

    A clean file keeps the caller's own text. A file that cannot be checked is withheld
    whole, because letting it through would make a broken file the way around the check.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in PLAIN_TEXT:
        visible, found = _without_invisible(text)
        reading = Reading(visible, text, found)
    else:
        try:
            reading = read(path)
        except NotChecked as error:
            # The error can quote the file, so it goes to the person and not into the text.
            note = f"(text of {path.name} withheld: it could not be checked for hidden text)"
            return note, [Hidden("", "whole file", f"not checked: {error}")]
    if not reading.hidden:
        # Irys passes raw HTML on, and attributes can carry text too.
        return (reading.visible if suffix in (".eml", ".html", ".htm") else text), []
    note = (
        f"[{len(reading.hidden)} passage(s) in {path.name} that a reader cannot see "
        "were withheld for human review]"
    )
    return f"{reading.visible}\n\n{note}", reading.hidden


def _child() -> None:
    try:
        payload = asdict(_read_checked(Path(sys.argv[1])))
    except NotChecked as error:
        payload = {"error": str(error)}
    except Exception as error:  # any parser failure means "not checked", never "clean"
        payload = {"error": f"{type(error).__name__}: {error}"[:300]}
    sys.stdout.buffer.write(json.dumps(payload).encode("ascii"))


if __name__ == "__main__":
    _child()
