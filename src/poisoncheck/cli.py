from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from .board import audit
from .hidden import SUPPORTED, NotChecked, Reading, read

CLEAN, FOUND, INCOMPLETE = 0, 1, 2


def _safe(text: str, limit: int = 160) -> str:
    """Hidden text is hostile input: keep its control characters away from the terminal."""
    text = "".join(c if c.isprintable() else " " for c in text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _files(folder: Path) -> tuple[list[Path], dict[Path, str]]:
    """Every file below the folder, and the folders that could not be opened."""
    if folder.is_file():
        return [folder], {}
    files: list[Path] = []
    closed: dict[Path, str] = {}

    def note(error: OSError) -> None:
        closed[Path(error.filename)] = f"folder not opened ({type(error).__name__})"

    for parent, folders, names in folder.walk(on_error=note):
        files += [p for n in names if (p := parent / n).is_file() or p.is_symlink()]
        links = [p for n in folders if (p := parent / n).is_symlink()]
        closed |= dict.fromkeys(links, "linked folder, not followed")
    return sorted(files), closed


def _read_folder(
    folder: Path, leave_out: set[Path]
) -> tuple[dict[str, Reading], dict[str, str], list[str]]:
    files, closed = _files(folder)
    files = [p for p in files if p.resolve() not in leave_out]
    base = folder.parent if folder.is_file() else folder
    name = {p: p.relative_to(base).as_posix() for p in [*files, *closed]}
    wanted = [p for p in files if p.suffix.lower() in SUPPORTED]

    def attempt(path: Path) -> Reading | str:
        try:
            return read(path)
        except NotChecked as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(zip(wanted, pool.map(attempt, wanted), strict=True))
    readings = {name[p]: r for p, r in results.items() if isinstance(r, Reading)}
    failed = {name[p]: r for p, r in results.items() if isinstance(r, str)}
    failed |= {name[p]: why for p, why in closed.items()}
    return readings, failed, [name[p] for p in files if p not in results]


def _is_board(name: str, reading: Reading) -> bool:
    """A blackboard repeats what Irys read, so it must not vouch for that text."""
    if not name.lower().endswith(".json"):
        return False
    try:
        entries = json.loads(reading.full)["entries"]
        return bool(entries) and all("id" in e and "content" in e for e in entries)
    except (ValueError, KeyError, TypeError):
        return False


def _print_documents(
    readings: dict[str, Reading], failed: dict[str, str], skipped: list[str]
) -> None:
    for name, reading in readings.items():
        if not reading.hidden:
            continue
        print(f"\n{_safe(name)}: {len(reading.hidden)} hidden passage(s)")
        for item in reading.hidden[:10]:
            print(f"  [{item.reason}] {_safe(item.where)}: {_safe(item.text)}")
        if len(reading.hidden) > 10:
            print(f"  ... and {len(reading.hidden) - 10} more, use --json to see all")
    for name, why in failed.items():
        print(f"\n{_safe(name)}: NOT CHECKED ({_safe(why)})")
    flagged = sum(bool(r.hidden) for r in readings.values())
    print(
        f"\n{len(readings)} checked, {flagged} with hidden text, "
        f"{len(failed)} not checked, {len(skipped)} skipped (file type not read by Irys)"
    )


def main(argv: list[str] | None = None) -> int:
    try:
        return _run(argv)
    except Exception as error:  # Python would exit with 1, which here means "hidden text found"
        print(f"Stopped: {type(error).__name__}: {_safe(str(error))}", file=sys.stderr)
        return INCOMPLETE


def _run(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(
        prog="poisoncheck",
        description="Finds document text that a person cannot see but an AI reads.",
        epilog="Exit code: 0 nothing hidden, 1 hidden text found, 2 something was not checked.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("scan", help="list hidden text in a file or folder")
    scan.add_argument("documents", type=Path)
    check = commands.add_parser(
        "audit", help="quarantine blackboard entries that rest on hidden text"
    )
    check.add_argument(
        "board", type=Path, help="blackboard JSON from the Irys swarm or blackboard-mcp"
    )
    check.add_argument("documents", type=Path, help="the folder of source documents")
    check.add_argument("-o", "--output", type=Path, help="default: <board>.audited.json")
    for command in (scan, check):
        command.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)

    if not args.documents.exists():
        parser.error(f"{args.documents} does not exist")
    board, leave_out = None, set[Path]()
    if args.command == "audit":
        output = args.output or args.board.with_suffix(".audited.json")
        if output.resolve() == args.board.resolve():
            parser.error("the output would overwrite the original board")
        if output.exists() and not output.name.endswith(".audited.json"):
            parser.error(f"{output} already exists, choose a new name for the output")
        if not output.parent.is_dir():
            parser.error(f"the folder {output.parent} does not exist")
        leave_out = {args.board.resolve(), output.resolve()}
        try:
            board = json.loads(args.board.read_text(encoding="utf-8"))
            if not all("id" in entry for entry in board["entries"]):
                raise KeyError("id")
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(f"{args.board} is not a readable blackboard file ({type(error).__name__})")

    readings, failed, skipped = _read_folder(args.documents, leave_out)
    report: dict[str, object] = {
        "hidden": {n: [asdict(h) for h in r.hidden] for n, r in readings.items() if r.hidden},
        "checked": list(readings),
        "not_checked": failed,
        "skipped": skipped,
    }
    if board is not None:
        boards = [name for name, reading in readings.items() if _is_board(name, reading)]
        sources = {name: r for name, r in readings.items() if name not in boards}
        # What another board hides still counts as hidden, but nothing in it counts as visible.
        sources |= {
            name: Reading(
                "", "\n".join(h.text for h in readings[name].hidden), readings[name].hidden
            )
            for name in boards
            if readings[name].hidden
        }
        result = audit(board, sources, failed)
        # Encoded before the file is opened, so a failure cannot empty an earlier result.
        text = json.dumps(result.board, indent=2, ensure_ascii=False)
        output.write_bytes(text.encode("utf-8", "backslashreplace"))
        report |= {
            "quarantined": [asdict(f) for f in result.quarantined],
            "undone": result.undone,
            "unmatched": result.unmatched,
            "review": result.review,
            "other_boards": boards,
            "output": str(output),
        }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_documents(readings, failed, skipped)
        if board is not None:
            print(
                f"\n{len(result.quarantined)} of {len(result.board['entries'])} entries quarantined"
            )
            for finding in result.quarantined:
                print(
                    f"  {_safe(finding.entry_id)} ({_safe(finding.document)}): {_safe(finding.why)}"
                )
            for line in result.undone:
                print(f"  {_safe(line)}")
            if result.unmatched:
                print(
                    f"  {len(result.unmatched)} entries cite a file that is not in this folder, "
                    "so they were not compared with it"
                )
            if result.review:
                print(
                    f"  Check by hand, linked to a quarantined entry: "
                    f"{_safe(', '.join(result.review))}"
                )
            if boards:
                print(f"  {len(boards)} other blackboard file(s) here were not used as sources")
            print(f"Saved to {output}. The original board was not changed.")

    if failed or not readings:
        if not readings:
            print("Nothing was checked.", file=sys.stderr)
        return INCOMPLETE
    return FOUND if report["hidden"] else CLEAN
