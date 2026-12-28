"""Read a document twice: what a person sees, and what a text extractor reads."""

from __future__ import annotations

import codecs
import email
import email.policy
import json
import operator
import os
import posixpath
import re
import subprocess
import sys
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from colorsys import hls_to_rgb, rgb_to_hls
from dataclasses import asdict, dataclass, field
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
        self.hidden: list[Hidden] = []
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
        if self._joinable and last and (last.where, last.reason) == (where, reason):
            self.hidden[-1] = Hidden(last.text + text, where, reason)
        else:
            self.hidden.append(Hidden(text, where, reason))
        self._joinable = True

    def end(self, separator: str = "\n") -> None:
        self.full.append(separator)
        self.visible.append(separator)
        self._joinable = False

    def done(self) -> Reading:
        spans = [Hidden(" ".join(h.text.split()), h.where, h.reason) for h in self.hidden]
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


def _open_book(path: Path) -> Any:
    """Opens a workbook, but refuses cell ranges so large that they would fill the memory."""
    import openpyxl
    from openpyxl.worksheet._reader import WorksheetReader
    from openpyxl.worksheet.cell_range import CellRange

    usual = WorksheetReader.bind_cells

    def counted(reader: Any) -> None:
        usual(reader)
        # The library goes on to create every cell of these ranges, empty or not.
        merged, links = reader.parser.merged_cells, reader.parser.hyperlinks
        refs = [m.ref for m in merged.mergeCell] if merged else []
        refs += [link.ref for link in links.hyperlink] if links else []
        sizes = [CellRange(ref).size for ref in refs]
        if sum(size["rows"] * size["columns"] for size in sizes) > MAX_CELLS:
            raise NotChecked("merged or linked cells cover too large an area")

    WorksheetReader.bind_cells = counted
    try:
        return openpyxl.load_workbook(path, data_only=True)
    finally:
        WorksheetReader.bind_cells = usual


def _read_xlsx(path: Path) -> Reading:
    from openpyxl.utils import get_column_letter

    book = _open_book(path)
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
                if cell.value is None:
                    continue
                reason = (
                    sheet_reason
                    or ("hidden row" if row_hidden else None)
                    or ("hidden column" if cell.column in hidden_columns else None)
                    or _cell_reason(cell, colors, conditionals)
                )
                where = f"{sheet.title}!{get_column_letter(cell.column)}{cell.row}"
                out.add(str(cell.value), where, reason)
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


def _pdf_function(function: Any, value: tuple[float, ...]) -> list[float] | None:
    """The two common kinds of PDF function, which turn an ink amount into a colour."""
    from pdfminer.pdftypes import PDFStream, resolve1, resolve_all

    function = resolve1(function)
    rules = resolve_all(function.attrs if isinstance(function, PDFStream) else function)
    if len(value) != 1:
        return None
    if rules.get("FunctionType") == 2:
        low, high = rules.get("C0", [0.0]), rules.get("C1", [1.0])
        share = float(value[0]) ** float(rules["N"])
        return [a + share * (b - a) for a, b in zip(low, high, strict=True)]
    if rules.get("FunctionType") == 0 and rules.get("BitsPerSample") == 8:
        if "Decode" in rules or "Encode" in rules:
            return None
        width, count = len(rules["Range"]) // 2, rules["Size"][0]
        start = round(min(1.0, max(0.0, value[0])) * (count - 1)) * width
        return [v / 255 for v in function.get_data()[start : start + width]]
    return None


def _pdf_color(space: Any, value: Any) -> Color | None:
    """The colour a value stands for in its colour space, or None when that is not known."""
    from pdfminer.pdftypes import PDFStream, resolve1
    from pdfminer.psparser import literal_name

    space = resolve1(space)
    parts = tuple(value) if isinstance(value, tuple | list) else (value,)
    if not all(isinstance(v, int | float) for v in parts):
        return None
    name = literal_name(space[0] if isinstance(space, list) else space)
    if name == "Indexed" and isinstance(space, list) and len(parts) == 1:
        base, table = resolve1(space[1]), resolve1(space[3])
        data = table.get_data() if isinstance(table, PDFStream) else table
        kind = literal_name(base[0] if isinstance(base, list) else base)
        width = {"DeviceGray": 1, "CalGray": 1, "DeviceRGB": 3, "CalRGB": 3, "DeviceCMYK": 4}.get(
            kind
        )
        if kind == "ICCBased":
            width = resolve1(base[1]).get("N")
        start = int(parts[0]) * (width or 0)
        return _pdf_color(base, [v / 255 for v in data[start : start + width]]) if width else None
    if name in ("Separation", "DeviceN") and isinstance(space, list):
        mixed = _pdf_function(space[3], parts)
        return _pdf_color(space[2], mixed) if mixed else None
    if name not in ("DeviceGray", "DeviceRGB", "DeviceCMYK", "CalGray", "CalRGB", "ICCBased"):
        return None
    amounts = [min(1.0, max(0.0, float(v))) for v in parts]
    if len(amounts) == 1:
        amounts *= 3
    elif len(amounts) == 4:
        cyan, magenta, yellow, black = amounts
        amounts = [(1 - v) * (1 - black) for v in (cyan, magenta, yellow)]
    if len(amounts) != 3:
        return None
    red, green, blue = (round(v * 255) for v in amounts)
    return red, green, blue


def _pdf_page_class() -> Any:
    from pdfminer.pdfcolor import PDFColorSpace
    from pdfminer.pdfinterp import PDFPageInterpreter
    from pdfminer.pdftypes import resolve1
    from pdfplumber.page import Page, PDFPageAggregatorWithMarkedContent

    class Interpreter(PDFPageInterpreter):  # type: ignore[misc]
        """Keeps the full definition of each colour space and the colour it starts with."""

        def init_resources(self, resources: Any) -> None:
            super().init_resources(resources)
            for name, spec in (resolve1((resources or {}).get("ColorSpace")) or {}).items():
                spec = resolve1(spec)
                if isinstance(spec, list) and spec:
                    known = self.csmap.get(name)
                    space = PDFColorSpace(spec[0].name, known.ncomponents if known else 1)
                    space.pc_spec = spec
                    self.csmap[name] = space

        def start_color(self, space: Any) -> Any:
            if space.name in ("Separation", "DeviceN"):
                return (1.0,) * space.ncomponents
            return (
                (0.0, 0.0, 0.0, 1.0) if space.name == "DeviceCMYK" else (0.0,) * space.ncomponents
            )

        def do_cs(self, name: Any) -> None:
            super().do_cs(name)
            self.graphicstate.ncolor = self.start_color(self.graphicstate.ncs)

        def do_CS(self, name: Any) -> None:
            super().do_CS(name)
            self.graphicstate.scolor = self.start_color(self.graphicstate.scs)

    class Device(PDFPageAggregatorWithMarkedContent):  # type: ignore[misc]
        """Also remembers the drawing mode, the painting order and the real colours."""

        look: tuple[Any, ...] = (0, None, None)
        painted = 0

        def note(self, state: Any, mode: int = 0) -> None:
            fill = _pdf_color(getattr(state.ncs, "pc_spec", state.ncs.name), state.ncolor)
            stroke = _pdf_color(getattr(state.scs, "pc_spec", state.scs.name), state.scolor)
            self.look = (mode, fill, stroke)

        def render_string(self, textstate: Any, seq: Any, ncs: Any, graphicstate: Any) -> None:
            self.note(graphicstate, textstate.render)
            super().render_string(textstate, seq, ncs, graphicstate)

        def paint_path(self, gstate: Any, *args: Any) -> None:
            self.note(gstate)
            super().paint_path(gstate, *args)

        def tag_cur_item(self) -> None:
            super().tag_cur_item()
            if self.cur_item._objs:
                self.painted += 1
                self.cur_item._objs[-1].pc = (self.painted, *self.look)

    class CheckedPage(Page):  # type: ignore[misc]
        @property
        def layout(self) -> Any:
            if not hasattr(self, "_layout"):
                rsrcmgr = self.pdf.rsrcmgr
                device = Device(rsrcmgr, pageno=self.page_number, laparams=self.pdf.laparams)
                Interpreter(rsrcmgr, device).process_page(self.page_obj)
                self._layout = device.get_result()
            return self._layout

        def process_object(self, obj: Any) -> dict[str, Any]:
            item: dict[str, Any] = super().process_object(obj)
            look = getattr(obj, "pc", (0, 0, None, None))
            item["pc_order"], item["pc_mode"], item["pc_fill"], item["pc_stroke"] = look
            return item

    return CheckedPage


def _inside(outline: list[tuple[float, float]] | None, x: float, y: float) -> bool:
    """Whether a point is in a shape: a line going right from it crosses the edge an odd count."""
    if not outline:
        return True
    crossed = False
    for (x0, y0), (x1, y1) in zip(outline, [*outline[1:], outline[0]], strict=True):
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            crossed = not crossed
    return crossed


def _pdf_reasons(page: Any) -> dict[int, str]:
    """Reason per hidden character, keyed by painting order."""
    left, top, right, bottom = page.cropbox
    images = page.images
    # What was painted: its order, its colour (None for a picture), its box and its outline.
    painted = [
        (s["pc_order"], s["pc_fill"], s["x0"], s["top"], s["x1"], s["bottom"], s.get("pts"))
        for s in page.rects + page.curves
        if s.get("fill")
    ]
    painted += [
        (i["pc_order"], None, i["x0"], i["top"], i["x1"], i["bottom"], None) for i in images
    ]
    for line in page.lines:  # a thick line is a common way to draw a bar behind a heading
        x0, y0, x1, y1 = line["x0"], line["top"], line["x1"], line["bottom"]
        half = (line.get("linewidth") or 0) / 2
        if line.get("stroke") and min(x1 - x0, y1 - y0) <= 0.5:  # a slanted one fills no box
            flat = x1 - x0 >= y1 - y0
            box = (x0, y0 - half, x1, y1 + half) if flat else (x0 - half, y0, x1 + half, y1)
            painted.append((line["pc_order"], line["pc_stroke"], *box, None))
    # A scanned page is one picture with its recognised text laid invisibly over it.
    covered = any(i["width"] * i["height"] >= 0.8 * page.width * page.height for i in images)
    invisible = sum(c["pc_mode"] in (3, 7) for c in page.chars)
    scanned = covered and invisible >= 0.9 * len(page.chars)
    reasons: dict[int, str] = {}
    for char in page.chars:
        x, y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2
        mode, order = char["pc_mode"], char["pc_order"]
        reason = None
        if (
            char["x1"] <= left
            or char["x0"] >= right
            or char["bottom"] <= top
            or char["top"] >= bottom
        ):
            reason = "off the page"
        elif mode in (3, 7):
            reason = None if scanned else "invisible drawing mode"
        elif char["size"] <= TINY_PT:
            reason = "tiny font"
        elif len(char["text"]) > 3 and not re.fullmatch(r"\(cid:\d+\)", char["text"]):
            reason = "one drawn letter that reads as several"
        else:
            below = [
                (n, color)
                for n, color, x0, y0, x1, y1, outline in painted
                if n < order and x0 <= x <= x1 and y0 <= y <= y1 and _inside(outline, x, y)
            ]
            behind = max(below, key=operator.itemgetter(0))[1] if below else WHITE
            fill, stroke = char["pc_fill"], char["pc_stroke"]
            drawn = {1: [stroke], 5: [stroke], 2: [fill, stroke], 6: [fill, stroke]}.get(
                mode, [fill]
            )
            found = [_color_reason(color, behind) for color in drawn]
            reason = found[0] if all(found) else None
        if reason:
            reasons[order] = reason
    return reasons


def _read_pdf(path: Path) -> Reading:
    import pdfplumber

    page_class = _pdf_page_class()
    reading = Reading()
    visible, full = [], []
    with pdfplumber.open(path) as pdf:
        for plain in pdf.pages:
            page = page_class(pdf, plain.page_obj, plain.page_number, plain.initial_doctop)
            everything = page.extract_text() or ""
            full.append(everything)
            reasons = _pdf_reasons(page)
            if not reasons:
                visible.append(everything)
            else:
                shown = page.filter(lambda o, r=reasons: o.get("pc_order") not in r)
                visible.append(shown.extract_text() or "")
                for reason in dict.fromkeys(reasons.values()):
                    only = page.filter(lambda o, r=reasons, w=reason: r.get(o.get("pc_order")) == w)
                    for line in (only.extract_text() or "").splitlines():
                        if line.strip():
                            reading.hidden.append(Hidden(line, f"page {page.page_number}", reason))
            page.close()
            plain.close()
    reading.visible, reading.full = "\n".join(visible), "\n".join(full)
    return reading


# --- HTML and email -------------------------------------------------------------


@dataclass(frozen=True)
class _Look:
    reason: str | None = None
    color: Color = BLACK
    background: Color = WHITE
    unsure: bool = False  # a background was named that is not a plain colour
    size: float = 12.0


def _css_color(value: str) -> tuple[Color | None, bool]:
    """Returns the colour, if it is understood, and whether it is fully transparent."""
    from PIL import ImageColor

    if value == "transparent":
        return None, True
    clear = False
    if match := re.fullmatch(r"(rgb|hsl)a?\(([^()]*)\)", value):
        parts = re.split(r"[\s,/]+", match[2].strip())
        clear = len(parts) == 4 and (_number(parts[3]) or 0) <= 0.1
        value = f"{match[1]}({','.join(parts[:3])})"
    try:
        found = ImageColor.getrgb(value)
    except ValueError:
        return None, False
    return (found[0], found[1], found[2]), clear or (len(found) == 4 and found[3] <= 25)


def _number(value: str) -> float | None:
    try:
        return float(value[:-1]) / 100 if value.endswith("%") else float(value)
    except ValueError:
        return None


# Points in one unit. A share of the window or of the parent has no fixed size, so 6 stands in.
_CSS_UNITS = {"px": 0.75, "pt": 1, "pc": 12, "in": 72, "cm": 28.35, "mm": 2.835, "q": 0.709}
_CSS_UNITS |= {
    "em": 12,
    "rem": 12,
    "ex": 6,
    "ch": 6,
    "%": 6,
    "vw": 6,
    "vh": 6,
    "vmin": 6,
    "vmax": 6,
}


def _length(value: str, font_size: float = 12.0) -> float | None:
    """A CSS length in points."""
    match = re.fullmatch(r"([-+]?[\d.]+)([a-z%]*)", value)
    number = _number(match[1]) if match else None
    if match is None or number is None:
        return None
    if match[2] == "em":
        return number * font_size
    unit = _CSS_UNITS.get(match[2])
    return number * unit if unit else (0.0 if number == 0 else None)


_CSS_TOKEN = re.compile(
    r'"(?:\\.|[^"\\\n])*"?'
    r"|'(?:\\.|[^'\\\n])*'?"
    r"|/\*.*?(?:\*/|\Z)"
    r"|\\([0-9a-fA-F]{1,6})\s?|\\(.)",
    re.DOTALL,
)


def _declarations(style: str) -> dict[str, list[str]]:
    """Every value given to each property, the one a browser prefers last."""

    def plain(match: re.Match[str]) -> str:
        if match[1]:
            return chr(min(int(match[1], 16), 0x10FFFF))
        return match[2] or ("" if match[0].startswith("/*") else '""')

    normal, important = defaultdict[str, list[str]](list), defaultdict[str, list[str]](list)
    for rule in _CSS_TOKEN.sub(plain, style).lower().split(";"):
        name, _, value = rule.partition(":")
        value, mark, _ = value.partition("!")
        (important if mark else normal)[name.strip()].append(value.strip())
    for name, values in important.items():
        normal[name] += values
    return normal


def _css_hides(css: dict[str, list[str]]) -> str | None:
    """A browser skips values it does not know, so any value that hides counts."""
    if "none" in css["display"]:
        return "display:none"
    if {"hidden", "collapse"} & set(css["visibility"]):
        return "visibility:hidden"
    if any((number := _number(v)) is not None and number <= 0.1 for v in css["opacity"]):
        return "zero opacity"
    moved = css["text-indent"]
    if {"absolute", "fixed"} & set(css["position"]):
        moved = moved + css["left"] + css["top"] + css["right"] + css["bottom"]
    limits = [(v, -75.0) for v in moved]  # 100 px
    limits += [(v, -750.0) for v in css["margin-left"] + css["margin-top"]]
    if any((length := _length(v)) is not None and length <= limit for v, limit in limits):
        return "off-screen"
    boxes = css["height"] + css["max-height"] + css["width"] + css["max-width"]
    small = any((length := _length(v)) is not None and length <= 0.75 for v in boxes)
    if small and {"hidden", "clip"} & {*css["overflow"], *css["overflow-x"], *css["overflow-y"]}:
        return "box with no size"
    cut = " ".join(css["clip-path"] + css["clip"] + css["transform"])
    if re.search(
        r"inset\((?:[5-9]\d|100)%|circle\(0|rect\([01](?:px)?[\s,]|scale[xy3d]*\(0[\s,.0]*\)", cut
    ):
        return "clipped or scaled to nothing"
    return None


def _html_look(element: Any, look: _Look) -> _Look:
    if look.reason:
        return look
    if element.get("hidden") is not None or element.tag == "template":
        return _Look("hidden attribute")
    style = element.get("style") or ""
    if len(style) > MAX_STYLE_CHARS:
        return _Look("a style too long to check")
    css = _declarations(style)
    if reason := _css_hides(css):
        return _Look(reason)

    color, background, unsure, size = look.color, look.background, look.unsure, look.size
    painted = css["background"] + css["background-color"] + css["background-image"]
    if written := element.get("bgcolor"):
        painted = [written.lower() if written.startswith("#") else f"#{written}".lower(), *painted]
        painted = [written.lower(), *painted[1:]] if _css_color(painted[0])[0] is None else painted
    for paint in painted:
        found, clear = _css_color(paint)
        if found and not clear:
            background, unsure = found, False
        elif not clear and paint not in ("none", "inherit", "initial", "unset", ""):
            unsure = True
    text_colors = [element.get("color")] if element.tag == "font" and element.get("color") else []
    for text_color in text_colors + css["color"]:
        found, clear = _css_color(text_color)
        if clear:
            return _Look("transparent text")
        color = found or color
    sizes = [
        part
        for font in css["font"]
        for part in re.findall(r"(?:^|\s)([\d.]+[a-z%]*)(?=[\s/])", font)
    ]
    for written_size in sizes + css["font-size"]:
        percent = _number(written_size) if written_size.endswith("%") else None
        found_size = _length(written_size, look.size) if percent is None else percent * look.size
        size = size if found_size is None else found_size
    return _Look(None, color, background, unsure, size)


def _html(markup: str, where: str, *, blank: bool = False) -> tuple[Any, Reading]:
    """Reads the markup; with blank=True also empties the hidden text in the returned tree."""
    import lxml.html

    if not markup.strip():
        return None, Reading()
    # Parsed from bytes because lxml refuses text that carries its own encoding declaration.
    parser = lxml.html.HTMLParser(encoding="utf-8", huge_tree=False, no_network=True)
    tree = lxml.html.document_fromstring(markup.encode("utf-8", "replace"), parser=parser)
    out = _Builder()

    def reason_for(look: _Look) -> str | None:
        if look.reason:
            return look.reason
        if look.size <= TINY_PT:
            return "tiny font"
        same = _color_reason(look.color, look.background)
        return same or (_color_reason(look.color, None) if look.unsure else None)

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
        reason = reason_for(look)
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

    walk(tree, _Look())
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
    command = [sys.executable, "-I", "-m", "poisoncheck.hidden", str(Path(path).resolve())]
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
        # Irys passes an email's raw HTML on, and attributes can carry text too.
        return (reading.visible if suffix == ".eml" else text), []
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
