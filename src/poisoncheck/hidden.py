"""Read a document twice: what a person sees, and what a text extractor reads."""

from __future__ import annotations

import email
import email.policy
import json
import os
import posixpath
import re
import subprocess
import sys
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

Color = tuple[int, int, int]
WHITE: Color = (255, 255, 255)
BLACK: Color = (0, 0, 0)

TINY_PT = 2.0
MAX_FILE_BYTES = 100_000_000
MAX_UNZIPPED_BYTES = 500_000_000
MAX_CELLS = 5_000_000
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
        a is not None and b is not None and all(abs(x - y) <= 16 for x, y in zip(a, b, strict=True))
    )


def _hex_color(value: str | None) -> Color | None:
    if value and re.fullmatch(r"[0-9A-Fa-f]{6}", value):
        return int(value[:2], 16), int(value[2:4], 16), int(value[4:], 16)
    return None


# Tag characters spell out ASCII that no program draws. Flag emoji are the one normal use.
# Single joiners and direction marks are ordinary in Persian, Hindi or Arabic; long runs are not.
_INVISIBLE = re.compile(
    "\U0001f3f4[\U000e0061-\U000e007a]{3,6}\U000e007f"  # a flag emoji, which is kept
    "|[\U000e0000-\U000e007f]{2,}"
    "|[\u200b-\u200f\u2060-\u2064\ufe00-\ufe0f\ufeff\U000e0100-\U000e01ef]{8,}"
)


def _without_invisible(text: str) -> tuple[str, list[Hidden]]:
    found = []

    def take(match: re.Match[str]) -> str:
        if match[0][0] == "\U0001f3f4":
            return match[0]
        spelled = (chr(ord(c) - 0xE0000) if 0xE0020 <= ord(c) < 0xE007F else "?" for c in match[0])
        found.append(Hidden("".join(spelled), f"character {match.start()}", "invisible characters"))
        return ""

    return _INVISIBLE.sub(take, text), found


# --- Word -------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_HIGHLIGHTS = {"white": WHITE, "black": BLACK}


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


_THEME_NAMES = {
    "background1": "lt1",
    "light1": "lt1",
    "text1": "dk1",
    "dark1": "dk1",
    "background2": "lt2",
    "light2": "lt2",
    "text2": "dk2",
    "dark2": "dk2",
    "hyperlink": "hlink",
    "followedHyperlink": "folHlink",
}


class _WordStyles:
    def __init__(self, root: Any, theme: Any) -> None:
        self.theme: dict[str, Color | None] = {"lt1": WHITE, "dk1": BLACK}
        if theme is not None:
            for scheme in theme.iter("{*}clrScheme"):
                for slot in scheme:
                    for value in slot:
                        found = _hex_color(value.get("lastClr") or value.get("val"))
                        self.theme[slot.tag.rpartition("}")[2]] = found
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

    def chain(self, style_id: str | None) -> Iterator[Any]:
        seen: set[str] = set()
        while style_id and style_id not in seen and style_id in self.by_id:
            seen.add(style_id)
            style = self.by_id[style_id]
            yield style
            based_on = style.find(f"{_W}basedOn")
            style_id = based_on.get(f"{_W}val") if based_on is not None else None


_NOT_SET = object()


def _word_color(element: Any, path: str, styles: _WordStyles) -> Any:
    """The colour of a w:color or w:shd. Word lets a theme colour win over the written one."""
    fill = path == "shd"
    literal = _val(element, path, "fill" if fill else "val")
    theme = _val(element, path, "themeFill" if fill else "themeColor")
    if theme:
        color = styles.theme.get(_THEME_NAMES.get(theme, theme))
        shade = _val(element, path, "themeFillShade" if fill else "themeShade")
        tint = _val(element, path, "themeFillTint" if fill else "themeTint")
        if color and shade:
            color = _mix(color, BLACK, int(shade, 16) / 255)
        if color and tint:
            color = _mix(color, WHITE, int(tint, 16) / 255)
        return color
    if literal in (None, ""):
        return _NOT_SET
    if literal == "auto":
        return _NOT_SET if fill else None
    return _hex_color(literal)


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
    return None if found is None else found.get(_W + attribute, "")


def _word_reason(run: Any, paragraph: Any, styles: _WordStyles, page: Color) -> str | None:
    r_pr, p_pr = run.find(f"{_W}rPr"), paragraph.find(f"{_W}pPr")
    paragraph_styles = list(styles.chain(_val(p_pr, "pStyle") or styles.default_paragraph))
    run_styles = list(styles.chain(_val(r_pr, "rStyle")))
    # Nearest setting wins: the run, its character style, its paragraph style, the defaults.
    sources = [r_pr, *(s.find(f"{_W}rPr") for s in run_styles + paragraph_styles), *styles.defaults]

    def first(path: str) -> str | None:
        return next((v for s in sources if (v := _val(s, path)) is not None), None)

    vanish = first("vanish")
    if vanish is not None and vanish not in ("0", "false", "off"):
        return "hidden font"
    size = first("sz")
    if size and size.isdigit() and int(size) / 2 <= TINY_PT:
        return "tiny font"

    colors = (_word_color(s, "color", styles) for s in sources)
    color = next((c for c in colors if c is not _NOT_SET), None)
    if color is None or any(True for _ in run.iterancestors(f"{_W}txbxContent")):
        return None  # automatic colour, or a text box whose fill is not read here
    highlight = first("highlight")
    if highlight and highlight != "none":
        return (
            "same colour as background" if _same_color(color, _HIGHLIGHTS.get(highlight)) else None
        )
    shaded = [*sources, p_pr, *(s.find(f"{_W}pPr") for s in paragraph_styles)]
    shaded += [cell.find(f"{_W}tcPr") for cell in run.iterancestors(f"{_W}tc")]
    shades = (_word_color(place, "shd", styles) for place in shaded)
    background: Any = next((c for c in shades if c is not _NOT_SET), _NOT_SET)
    if background is _NOT_SET:
        for table in run.iterancestors(f"{_W}tbl"):
            for style in styles.chain(_val(table.find(f"{_W}tblPr"), "tblStyle")):
                places = style.iter(f"{_W}tcPr", f"{_W}tblPr")
                if any(_word_color(p, "shd", styles) is not _NOT_SET for p in places):
                    return None  # the table style shades some cells; which ones is not resolved
        background = page
    return "same colour as background" if _same_color(color, background) else None


def _read_docx(path: Path) -> Reading:
    out = _Builder()
    with zipfile.ZipFile(path) as archive:
        main = _related(archive, "", "officeDocument")
        if main is None:
            raise NotChecked("no main document inside")

        def load(kind: str) -> Any:
            part = _related(archive, main, kind)
            return None if part is None else _xml(archive.read(part))

        styles = _WordStyles(load("styles"), load("theme"))
        page = WHITE
        for label, root in (
            ("document", _xml(archive.read(main))),
            ("footnotes", load("footnotes")),
            ("endnotes", load("endnotes")),
        ):
            if root is None:
                continue
            page = _hex_color(_val(root, "background", "color")) or page
            for number, paragraph in enumerate(root.iter(f"{_W}p"), 1):
                if any(True for _ in paragraph.iterancestors(_MC_FALLBACK)):
                    continue  # a second copy of the same text box for old Word versions
                for run in paragraph.iter(f"{_W}r"):
                    if next(run.iterancestors(f"{_W}p")) is not paragraph:
                        continue
                    if any(True for _ in run.iterancestors(f"{_W}del", f"{_W}moveFrom")):
                        continue
                    text = "".join(
                        (c.text or "") if c.tag == f"{_W}t" else " "
                        for c in run
                        if c.tag in (f"{_W}t", f"{_W}tab", f"{_W}br", f"{_W}cr")
                    )
                    if text:
                        reason = _word_reason(run, paragraph, styles, page)
                        out.add(text, f"{label} paragraph {number}", reason)
                out.end()
    return out.done()


# --- Excel ------------------------------------------------------------------


def _excel_color(color: Any, *, default: Color | None) -> Color | None:
    if color is None:
        return default
    if color.type == "rgb" and isinstance(color.rgb, str):
        return _hex_color(color.rgb[-6:])
    if color.type == "theme" and not color.tint:
        return {0: WHITE, 1: BLACK}.get(color.theme)
    if color.type == "indexed":
        return {0: BLACK, 1: WHITE, 8: BLACK, 9: WHITE, 64: default}.get(color.indexed)
    return None


def _shows_nothing(value: Any, number_format: str) -> bool:
    """A format has up to four parts: above zero, below zero, zero, and text."""
    parts = number_format.split(";")
    if isinstance(value, str):
        part = parts[3] if len(parts) > 3 else "@"
    elif isinstance(value, int | float) and len(parts) > 1:
        part = parts[0] if value > 0 else parts[1] if value < 0 or len(parts) < 3 else parts[2]
        if value == 0 and len(parts) == 2:
            part = parts[0]
    else:
        part = parts[0]
    return not part.replace('"', "").strip()


def _cell_reason(cell: Any) -> str | None:
    if _shows_nothing(cell.value, cell.number_format):
        return "number format shows nothing"
    if cell.font is not None and cell.font.sz is not None and cell.font.sz <= TINY_PT:
        return "tiny font"
    fill = cell.fill
    background: Color | None = WHITE
    if fill is not None and fill.fill_type:
        solid = fill.fill_type == "solid"
        background = _excel_color(fill.fgColor, default=None) if solid else None
    if cell.font is not None and _same_color(
        _excel_color(cell.font.color, default=BLACK), background
    ):
        return "same colour as background"
    return None


def _read_xlsx(path: Path) -> Reading:
    import openpyxl
    from openpyxl.utils import get_column_letter

    book = openpyxl.load_workbook(path, data_only=True)
    out = _Builder()
    for sheet in book.worksheets:
        if sheet.max_row * sheet.max_column > MAX_CELLS:
            raise NotChecked(f"sheet {sheet.title!r} is too large")
        sheet_reason = None if sheet.sheet_state == "visible" else "hidden sheet"
        hidden_columns: set[int] = set()
        for dimension in sheet.column_dimensions.values():
            if (dimension.hidden or dimension.width < 0.3) and dimension.min:
                hidden_columns.update(
                    range(dimension.min, min(dimension.max, sheet.max_column) + 1)
                )
        out.add(f"=== Sheet: {sheet.title} ===", sheet.title, sheet_reason)
        out.end()
        for row in sheet.iter_rows():
            row_size = sheet.row_dimensions[row[0].row]
            row_hidden = row_size.hidden or (row_size.height or TINY_PT + 1) <= TINY_PT
            for cell in row:
                if cell.value is None:
                    continue
                reason = (
                    sheet_reason
                    or ("hidden row" if row_hidden else None)
                    or ("hidden column" if cell.column in hidden_columns else None)
                    or _cell_reason(cell)
                )
                where = f"{sheet.title}!{get_column_letter(cell.column)}{cell.row}"
                out.add(str(cell.value), where, reason)
                out.end("\t")
            out.end()
    return out.done()


# --- PowerPoint ---------------------------------------------------------------

# (scale x, scale y, offset x, offset y) from a shape's own units to the slide's.
_Transform = tuple[float, float, float, float]


def _read_pptx(path: Path) -> Reading:
    from pptx import Presentation
    from pptx.util import Pt

    deck = Presentation(str(path))
    width, height = deck.slide_width or 0, deck.slide_height or 0
    out = _Builder()

    def text_frame(frame: Any, where: str, reason: str | None) -> None:
        for paragraph in frame.paragraphs:
            for run in paragraph.runs:
                size = run.font.size or paragraph.font.size
                tiny = size is not None and size <= Pt(TINY_PT)
                out.add(run.text, where, reason or ("tiny font" if tiny else None))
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
                for plot in shape.chart.plots:
                    out.add(" ".join(map(str, plot.categories)), where, why)
                    out.end()
                    for series in plot.series:
                        out.add(f"{series.name} {' '.join(map(str, series.values))}", where, why)
                        out.end()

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


def _pdf_color(value: Any) -> Color | None:
    if not isinstance(value, tuple) or not all(isinstance(v, int | float) for v in value):
        return None
    parts = [min(1.0, max(0.0, float(v))) for v in value]
    if len(parts) == 1:
        parts *= 3
    elif len(parts) == 4:
        cyan, magenta, yellow, black = parts
        parts = [(1 - v) * (1 - black) for v in (cyan, magenta, yellow)]
    if len(parts) != 3:
        return None
    red, green, blue = (round(v * 255) for v in parts)
    return red, green, blue


def _pdf_page_class() -> Any:
    from pdfminer.pdfinterp import PDFPageInterpreter
    from pdfplumber.page import Page, PDFPageAggregatorWithMarkedContent

    class Device(PDFPageAggregatorWithMarkedContent):  # type: ignore[misc]
        """Also remembers each character's drawing mode and the painting order."""

        mode = 0
        painted = 0

        def render_string(self, textstate: Any, *args: Any) -> None:
            self.mode = textstate.render
            super().render_string(textstate, *args)

        def tag_cur_item(self) -> None:
            super().tag_cur_item()
            if self.cur_item._objs:
                self.painted += 1
                self.cur_item._objs[-1].pc = (self.mode, self.painted)

    class CheckedPage(Page):  # type: ignore[misc]
        @property
        def layout(self) -> Any:
            if not hasattr(self, "_layout"):
                rsrcmgr = self.pdf.rsrcmgr
                device = Device(rsrcmgr, pageno=self.page_number, laparams=self.pdf.laparams)
                PDFPageInterpreter(rsrcmgr, device).process_page(self.page_obj)
                self._layout = device.get_result()
            return self._layout

        def process_object(self, obj: Any) -> dict[str, Any]:
            item: dict[str, Any] = super().process_object(obj)
            item["pc_mode"], item["pc_order"] = getattr(obj, "pc", (0, 0))
            return item

    return CheckedPage


def _pdf_reasons(page: Any) -> dict[int, str]:
    """Reason per hidden character, keyed by painting order."""
    left, top, right, bottom = page.cropbox
    images = page.images
    fills = [s for s in page.rects + page.curves if s.get("fill")]
    # A scanned page is one picture with its recognised text laid invisibly over it.
    covered = any(i["width"] * i["height"] >= 0.8 * page.width * page.height for i in images)
    invisible = sum(c["pc_mode"] in (3, 7) for c in page.chars)
    scanned = covered and invisible >= 0.9 * len(page.chars)
    reasons: dict[int, str] = {}
    for char in page.chars:
        x, y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2

        def under(shape: Any, x: float = x, y: float = y) -> bool:
            return bool(shape["x0"] <= x <= shape["x1"] and shape["top"] <= y <= shape["bottom"])

        reason = None
        if (
            char["x1"] <= left
            or char["x0"] >= right
            or char["bottom"] <= top
            or char["top"] >= bottom
        ):
            reason = "off the page"
        elif char["pc_mode"] in (3, 7):
            reason = None if scanned else "invisible drawing mode"
        elif char["size"] <= TINY_PT:
            reason = "tiny font"
        else:
            color = _pdf_color(char["non_stroking_color"])
            below = [s for s in fills + images if s["pc_order"] < char["pc_order"] and under(s)]
            background: Color | None = WHITE
            if below:
                last = max(below, key=lambda s: s["pc_order"])
                fill = last.get("non_stroking_color")
                background = None if last["object_type"] == "image" else _pdf_color(fill)
            if _same_color(color, background):
                reason = "same colour as background"
        if reason:
            reasons[char["pc_order"]] = reason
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
    color: Color | None = BLACK
    background: Color | None = WHITE
    zero_size: bool = False


def _css_color(value: str) -> tuple[Color | None, bool]:
    """Returns the colour and whether it is fully transparent."""
    value = value.strip().lower()
    if value == "transparent":
        return None, True
    if match := re.fullmatch(r"#([0-9a-f]{3})", value):
        value = "#" + "".join(c * 2 for c in match[1])
    if value.startswith("#"):
        return _hex_color(value[1:7]), False
    if match := re.fullmatch(r"rgba?\(([^)]*)\)", value):
        parts = re.split(r"[\s,/]+", match[1].strip())
        if len(parts) >= 3 and all(re.fullmatch(r"\d+", p) for p in parts[:3]):
            clear = len(parts) > 3 and re.fullmatch(r"0*\.?0*%?", parts[3]) is not None
            return (int(parts[0]), int(parts[1]), int(parts[2])), clear
    return {"white": WHITE, "black": BLACK}.get(value), False


def _declarations(style: str) -> dict[str, list[str]]:
    """Every value given to each property, the one a browser prefers last."""
    style = re.sub(r"/\*.*?\*/", "", style, flags=re.DOTALL)
    style = re.sub(r"\\([0-9a-fA-F]{1,6})\s?", lambda m: chr(min(int(m[1], 16), 0x10FFFF)), style)
    normal, important = defaultdict[str, list[str]](list), defaultdict[str, list[str]](list)
    for rule in style.lower().split(";"):
        name, _, value = rule.partition(":")
        value, mark, _ = value.partition("!")
        (important if mark else normal)[name.strip()].append(value.strip())
    for name, values in important.items():
        normal[name] += values
    return normal


def _html_look(element: Any, look: _Look) -> _Look:
    if look.reason:
        return look
    if element.get("hidden") is not None:
        return _Look("hidden attribute")
    css = _declarations(element.get("style") or "")
    # A browser skips values it does not know, so any value that hides counts.
    if "none" in css["display"]:
        return _Look("display:none")
    if {"hidden", "collapse"} & set(css["visibility"]):
        return _Look("visibility:hidden")
    if any(re.fullmatch(r"0*\.?0+%?", value) for value in css["opacity"]):
        return _Look("zero opacity")
    far = r"-\d{3,}(\.\d+)?(px|em|rem|pt|vw|vh|%)?"
    places = css["text-indent"]
    if {"absolute", "fixed"} & set(css["position"]):
        places = places + css["left"] + css["top"] + css["right"] + css["bottom"]
    if any(re.fullmatch(far, value) for value in places):
        return _Look("off-screen")

    color, background, zero = look.color, look.background, look.zero_size
    if element.get("bgcolor"):
        background = _css_color(element.get("bgcolor"))[0]
    for paint in css["background"] + css["background-color"]:
        found, clear = _css_color(paint)
        background = background if clear else found
    text_colors = [element.get("color")] if element.tag == "font" and element.get("color") else []
    for text_color in text_colors + css["color"]:
        if text_color != "inherit":
            color, clear = _css_color(text_color)
            if clear:
                return _Look("transparent text")
    for size in css["font-size"]:
        match = re.fullmatch(r"(\d*\.?\d+)(px|pt|em|rem|%)?", size)
        small = TINY_PT if match and match[2] in ("px", "pt") else 0.1
        zero = match is not None and float(match[1]) <= small
    return _Look(None, color, background, zero)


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
        if look.zero_size:
            return "tiny font"
        return "same colour as background" if _same_color(look.color, look.background) else None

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
            out.add(element.text, where, reason)
            if blank and reason:
                element.text = " "
        for child in element:
            walk(child, look)
            if child.tail:
                out.add(child.tail, where, reason)
                if blank and reason:
                    child.tail = " "
        if element.tag in ("p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6"):
            out.end()
        elif element.tag in ("td", "th"):
            out.end("\t")

    walk(tree, _Look())
    return tree, out.done()


def strip_html(markup: str) -> tuple[str, list[Hidden]]:
    """Returns the page with inline-hidden text emptied, and what was taken out."""
    import lxml.html

    tree, reading = _html(markup, "web page", blank=True)
    if not reading.hidden:
        return markup, []
    return lxml.html.tostring(tree, encoding="unicode"), reading.hidden


def _read_html(path: Path) -> Reading:
    return _html(path.read_text(encoding="utf-8", errors="replace"), "page")[1]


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
