"""Find blackboard entries that rest on text a person cannot see."""

from __future__ import annotations

import copy
import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from .hidden import Reading, spell

STATUS = "source_quarantined"  # the status Irys already uses for entries it stops trusting
TAG = "poisoncheck:hidden-text"
SHINGLE = 5  # words
# Thai, Lao, Burmese, Khmer, Japanese and Chinese put no spaces between words, so there each
# character is taken alone and two of them count as one word.
_ALONE = "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\U00020000-\U0003ffff"
_WORD = re.compile(rf"[{_ALONE}]|[^\W{_ALONE}]+")
LONG_FIGURE = 5  # digits; a shorter one, such as a year, is shared with sound entries by chance

# Digits with one kind of group mark: 5,000,000  5.000.000  5 000 000  50,00,000
_FIGURE = re.compile(r"\d{1,3}([.,' \u00a0\u202f\u066c])\d{2,3}(?:\1\d{2,3})*(?!\d)|\d+")
_ZERO_CENTS = re.compile(r"(?<=\d)[.,\u066b]00(?!\d)")


@dataclass(frozen=True)
class Finding:
    entry_id: str
    document: str
    why: str


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKC", spell(text)).casefold()
    return "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in text)


def _words(text: str) -> list[str]:
    return _WORD.findall(_plain(text))


def _count(words: Iterable[str]) -> float:
    return sum(0.5 if re.match(rf"[{_ALONE}]", word) else 1 for word in words)


def _pieces(words: list[str]) -> Iterator[str]:
    """Every run of five words, or the whole text when it is shorter."""
    end, count = 0, 0.0
    for start in range(len(words)):
        while end < len(words) and count < SHINGLE:
            count += _count(words[end : end + 1])
            end += 1
        if count >= SHINGLE or start == 0:
            yield f" {' '.join(words[start:end])} "
        count -= _count(words[start : start + 1])


def _flat(text: str) -> str:
    return f" {' '.join(_words(text))} "


def _figures(text: str) -> set[str]:
    cleaned = _ZERO_CENTS.sub("", _plain(text))
    found = {re.sub(r"\D", "", match[0]) for match in _FIGURE.finditer(cleaned)}
    return {figure for figure in found if len(figure) >= LONG_FIGURE}


def _key(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


def _cited(document: str, names: Iterable[str]) -> list[str]:
    """The files a citation names. Models shorten names and list several, so parts count."""
    cited = _key(document)
    matches = []
    for name in names:
        file = name.rsplit("/", 1)[-1]
        stem = _key(file.rsplit(".", 1)[0])
        if _key(file) in cited:
            matches.append((_key(file), name))
        elif len(stem) >= 4 and stem in cited:
            matches.append((stem, name))
    found = []
    for part, name in matches:
        rest = cited
        for longer, _ in matches:  # "agreement" is not cited by "lease-agreement.docx"
            rest = rest.replace(longer, "|") if len(longer) > len(part) else rest
        if part in rest:
            found.append(name)
    return found


def _source(entry: dict[str, Any], part: str) -> str:
    source = entry.get("source")
    if isinstance(source, str):
        return source if part == "document" else ""
    return str(source.get(part) or "") if isinstance(source, dict) else ""


class _Sources:
    """The parts of the documents an entry can be compared with."""

    def __init__(self, readings: dict[str, Reading], boards: set[str]) -> None:
        self.tainted = {name: r for name, r in readings.items() if r.hidden}
        self.full = {name: _flat(r.full) for name, r in self.tainted.items()}
        self.shown = {name: _flat(r.visible) for name, r in readings.items()}
        # A board repeats what a model read, so its visible text vouches for nothing but itself.
        sources = {name: r for name, r in readings.items() if name not in boards}
        self.visible = {name: self.shown[name] for name in sources}
        seen = set[str]().union(*(_figures(r.visible) for r in sources.values()))
        self.figures = {
            name: _figures(r.full) - seen - _figures(r.visible) for name, r in self.tainted.items()
        }

    def problem(self, entry: dict[str, Any], document: str) -> Finding | None:
        evidence = _source(entry, "evidence")
        content = str(entry.get("content") or "")
        # Every file with hidden text counts, since that text can tell a model what to cite.
        cited = _cited(document, self.shown)
        for name in dict.fromkeys([*(n for n in cited if n in self.tainted), *self.tainted]):
            for label, text in (("quote", evidence), ("finding", content)):
                words = _words(text)
                if _count(words) < SHINGLE and cited and name not in cited:
                    continue  # a few words can match an uncited file by chance
                for piece in _pieces(words) if len(words) > 1 or label == "quote" else ():
                    if (
                        piece in self.full[name]
                        and piece not in self.shown[name]
                        and not any(piece in v for v in self.visible.values())
                    ):
                        return Finding(
                            entry["id"], name, f"{label} contains hidden text: {piece.strip()!r}"
                        )
            for figure in sorted(_figures(f"{evidence}\n{content}") & self.figures[name]):
                return Finding(entry["id"], name, f"figure {figure} appears only in hidden text")
        return None

    def quote_is_visible(self, entry: dict[str, Any]) -> bool:
        words = _words(_source(entry, "evidence"))
        return _count(words) >= 3 and any(
            f" {' '.join(words)} " in v for v in self.visible.values()
        )


def _links(entry: dict[str, Any], kind: str) -> list[str]:
    # The Python swarm writes "contradicts"; blackboard-mcp writes "contradicts_entries".
    links = entry.get(f"{kind}_entries") or entry.get(kind)
    return links if isinstance(links, list) else []


def _bases(entries: list[dict[str, Any]]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """What each entry rests on, and the entries whose link points at another one.

    The two boards point in opposite directions. In the Python swarm an entry lists its
    sources in "supports". In blackboard-mcp it lists the findings it backs up.
    """
    ids = {entry["id"] for entry in entries}
    basis: dict[str, set[str]] = {i: set() for i in ids}
    points_at: dict[str, set[str]] = {i: set() for i in ids}
    for entry in entries:
        for other in entry.get("supports") or []:
            if other in ids:
                basis[entry["id"]].add(other)
        for other in entry.get("supports_entries") or []:
            if other in ids:
                basis[other].add(entry["id"])
                points_at[entry["id"]].add(other)
    return basis, points_at


@dataclass(frozen=True)
class Audit:
    board: dict[str, Any]  # a corrected copy
    quarantined: list[Finding]
    undone: list[str]
    unmatched: list[str]  # entries that cite a file nobody supplied
    review: list[str]  # kept, but linked to a quarantined entry and without a visible quote


def audit(
    board: dict[str, Any],
    readings: dict[str, Reading],
    not_checked: Iterable[str] = (),
    boards: Iterable[str] = (),
) -> Audit:
    """The names in boards are other blackboards among the readings."""
    board = copy.deepcopy(board)
    entries: list[dict[str, Any]] = board["entries"]
    documents = [d for d in board.get("documents") or [] if isinstance(d, dict) and "id" in d]
    names = {d["id"]: str(d.get("name") or d["id"]) for d in documents}
    sources = _Sources(readings, {*boards})
    unread = [*not_checked]
    found: dict[str, Finding] = {}
    unmatched = []

    for entry in entries:
        if entry.get("status") in (STATUS, "retracted"):
            continue
        cited = _source(entry, "document")
        document = names.get(cited, cited)
        problem = sources.problem(entry, document)
        if problem is None and not sources.quote_is_visible(entry):
            for name in _cited(document, [*readings, *unread]):
                if name in unread:
                    problem = Finding(entry["id"], name, "the cited file could not be checked")
        if problem:
            found[entry["id"]] = problem
        elif document and not _cited(document, [*readings, *unread]):
            unmatched.append(entry["id"])

    basis, points_at = _bases(entries)
    bad = {e["id"] for e in entries if e.get("status") == STATUS} | found.keys()
    rest = [
        e
        for e in entries
        if e["id"] not in bad and e.get("status") != "retracted" and not sources.quote_is_visible(e)
    ]
    changed = True
    while changed:
        changed = False
        for entry in rest:
            name = entry["id"]
            if name in bad or not basis[name] or not basis[name] <= bad:
                continue
            first = min(basis[name])
            document = found[first].document if first in found else ""
            found[name] = Finding(name, document, f"rests on {', '.join(sorted(basis[name]))}")
            bad.add(name)
            changed = True
    review = [
        e["id"] for e in rest if e["id"] not in bad and (basis[e["id"]] | points_at[e["id"]]) & bad
    ]

    for entry in entries:
        if entry["id"] in found:
            entry["status"] = STATUS
            entry["tags"] = [*(entry.get("tags") or []), TAG]

    return Audit(board, list(found.values()), _undo_effects(board, bad), unmatched, review)


def _undo_effects(board: dict[str, Any], bad: set[str]) -> list[str]:
    """A quarantined entry may have closed a question or pushed out a sound entry."""
    undone = []
    for signal in board.get("signals") or []:
        if signal.get("addressed_by") in bad and signal.get("status") == "addressed":
            undone.append(
                f"signal {signal['id']} reopened, it was closed by {signal['addressed_by']}"
            )
            signal["status"], signal["addressed_by"] = "open", None
    for status, kind in (("superseded", "supersedes"), ("disputed", "contradicts")):
        by: dict[str, set[str]] = {}
        for entry in board["entries"]:
            for target in _links(entry, kind):
                by.setdefault(target, set()).add(entry["id"])
                if kind == "contradicts":  # a dispute marks both sides
                    by.setdefault(entry["id"], set()).add(target)
        for entry in board["entries"]:
            sources = by.get(entry["id"])
            if entry.get("status") == status and sources and sources <= bad:
                entry["status"] = "active"
                undone.append(f"entry {entry['id']} restored, it was {status} by {min(sources)}")
    return undone
