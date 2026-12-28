"""Find blackboard entries that rest on text a person cannot see."""

from __future__ import annotations

import copy
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .hidden import Reading

STATUS = "source_quarantined"  # the status Irys already uses for entries it stops trusting
TAG = "poisoncheck:hidden-text"
SHINGLE = 5  # words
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
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in text)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", _plain(text))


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
    found = []
    for name in names:
        file = name.rsplit("/", 1)[-1]
        stem = _key(file.rsplit(".", 1)[0])
        if _key(file) in cited or (len(stem) >= 4 and stem in cited):
            found.append(name)
    return found


class _Sources:
    """The parts of the documents an entry can be compared with."""

    def __init__(self, readings: dict[str, Reading]) -> None:
        self.tainted = {name: r for name, r in readings.items() if r.hidden}
        self.visible = {name: _flat(r.visible) for name, r in readings.items()}
        self.full = {name: _flat(r.full) for name, r in self.tainted.items()}
        seen = set[str]().union(*(_figures(r.visible) for r in readings.values()))
        self.figures = {name: _figures(r.full) - seen for name, r in self.tainted.items()}

    def problem(self, entry: dict[str, Any], document: str) -> Finding | None:
        evidence = str((entry.get("source") or {}).get("evidence") or "")
        content = str(entry.get("content") or "")
        for name in _cited(document, self.visible) or self.tainted:
            if name not in self.tainted:
                continue
            for label, text in (("quote", evidence), ("finding", content)):
                words = _words(text)
                size = min(SHINGLE, len(words))
                for start in range(len(words) - size + 1) if size > 1 or label == "quote" else ():
                    piece = f" {' '.join(words[start : start + size])} "
                    if (
                        size
                        and piece in self.full[name]
                        and not any(piece in v for v in self.visible.values())
                    ):
                        return Finding(
                            entry["id"], name, f"{label} contains hidden text: {piece.strip()!r}"
                        )
            for figure in sorted(_figures(f"{evidence}\n{content}") & self.figures[name]):
                return Finding(entry["id"], name, f"figure {figure} appears only in hidden text")
        return None

    def quote_is_visible(self, entry: dict[str, Any]) -> bool:
        words = _words(str((entry.get("source") or {}).get("evidence") or ""))
        return len(words) >= 3 and any(f" {' '.join(words)} " in v for v in self.visible.values())


def _links(entry: dict[str, Any], kind: str) -> list[str]:
    # The Python swarm writes "supports"; blackboard-mcp writes "supports_entries".
    return list(entry.get(f"{kind}_entries") or entry.get(kind) or [])


@dataclass(frozen=True)
class Audit:
    board: dict[str, Any]  # a corrected copy
    quarantined: list[Finding]
    undone: list[str]
    unmatched: list[str]  # entries that cite a file nobody supplied


def audit(
    board: dict[str, Any], readings: dict[str, Reading], not_checked: Iterable[str] = ()
) -> Audit:
    board = copy.deepcopy(board)
    entries: list[dict[str, Any]] = board["entries"]
    names = {d["id"]: d.get("name", d["id"]) for d in board.get("documents", []) if "id" in d}
    sources = _Sources(readings)
    unread = [*not_checked]
    found: dict[str, Finding] = {}
    unmatched = []

    for entry in entries:
        if entry.get("status") in (STATUS, "retracted"):
            continue
        cited = str((entry.get("source") or {}).get("document") or "")
        document = names.get(cited, cited)
        problem = sources.problem(entry, document)
        if problem is None and not sources.quote_is_visible(entry):
            for name in _cited(document, unread):
                problem = Finding(entry["id"], name, "the cited file could not be checked")
        if problem:
            found[entry["id"]] = problem
        elif document and not _cited(document, [*readings, *unread]):
            unmatched.append(entry["id"])

    changed = bool(found)
    while changed:
        changed = False
        for entry in entries:
            basis = [i for i in _links(entry, "supports") if i in found]
            if entry["id"] in found or not basis or sources.quote_is_visible(entry):
                continue
            found[entry["id"]] = Finding(
                entry["id"], found[basis[0]].document, f"rests on {basis[0]}"
            )
            changed = True

    for entry in entries:
        if entry["id"] in found:
            entry["status"] = STATUS
            entry["tags"] = [*(entry.get("tags") or []), TAG]

    return Audit(board, list(found.values()), _undo_effects(board, found), unmatched)


def _undo_effects(board: dict[str, Any], found: dict[str, Finding]) -> list[str]:
    """A quarantined entry may have closed a question or pushed out a sound entry."""
    undone = []
    for signal in board.get("signals", []):
        if signal.get("addressed_by") in found and signal.get("status") == "addressed":
            undone.append(
                f"signal {signal['id']} reopened, it was closed by {signal['addressed_by']}"
            )
            signal["status"], signal["addressed_by"] = "open", None
    for status, kind in (("superseded", "supersedes"), ("disputed", "contradicts")):
        by: dict[str, set[str]] = {}
        for entry in board["entries"]:
            for target in _links(entry, kind):
                by.setdefault(target, set()).add(entry["id"])
        for entry in board["entries"]:
            sources = by.get(entry["id"])
            if entry.get("status") == status and sources and sources <= found.keys():
                entry["status"] = "active"
                undone.append(f"entry {entry['id']} restored, it was {status} by {min(sources)}")
    return undone
