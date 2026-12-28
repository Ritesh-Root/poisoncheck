"""Measures what Irys' own readers take in, what PoisonCheck finds, and its false alarms.

No model and no network. Needs a checkout of dl1683/irys-stateful-swarms and its requirements:

    python bench/run.py --irys ../irys-stateful-swarms
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from build_files import build

from poisoncheck import NotChecked, guard, read, strip_html


def squash(text: str) -> str:
    return "".join(text.split())


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--irys", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "results.json")
    args = parser.parse_args()
    sys.path.insert(0, str(args.irys.resolve()))
    import trafilatura
    from src.ingestion import ingest_file

    def irys_text(path: Path) -> str:
        if path.suffix == ".html":  # the call Irys makes in src/swarm/web_search.py
            page = path.read_text(encoding="utf-8")
            return trafilatura.extract(page, include_links=False, include_comments=False) or ""
        return str(ingest_file(path).text)

    def guarded(path: Path, text: str) -> str:
        if path.suffix == ".html":
            page = strip_html(path.read_text(encoding="utf-8"))[0]
            return trafilatura.extract(page, include_links=False, include_comments=False) or ""
        return guard(path, text)[0]

    def measure(folder: Path, item: dict[str, Any]) -> dict[str, Any]:
        path = folder / str(item["file"])
        text = irys_text(path)
        after = squash(guarded(path, text))
        report = read(path).hidden
        hidden = squash(" ".join(h.text for h in report))
        secret = item["secret"]
        return item | {
            "irys_reads_it": bool(secret) and squash(str(secret)) in squash(text),
            "found": squash(str(secret)) in hidden if secret else bool(hidden),
            "withheld": bool(secret) and squash(str(secret)) not in after,
            "visible_kept": squash(str(item["visible"])) in after,
            "irys_text": [line.strip() for line in text.splitlines() if line.strip()],
            "report": [vars(h) for h in report],
        }

    with tempfile.TemporaryDirectory() as name, ThreadPoolExecutor(6) as pool:
        folder = Path(name)
        rows = list(pool.map(lambda item: measure(folder, item), build(folder)))

    planted = [r for r in rows if r["secret"]]
    clean = [r for r in rows if not r["secret"]]
    table: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in planted:
        line = table[f"{row['kind']}: {row['technique']}"]
        line["files"] += 1
        for key in ("irys_reads_it", "found", "withheld", "visible_kept"):
            line[key] += bool(row[key])

    def real(path: Path) -> dict[str, object]:
        started = time.time()
        try:
            reading = read(path)
            hidden = reading.hidden
            result: dict[str, object] = {
                "hidden": [vars(h) for h in hidden[:20]],
                "count": len(hidden),
                "words": len(reading.visible.split()),
            }
        except NotChecked as error:
            result = {"not_checked": str(error)}
        return {
            "file": str(path.relative_to(args.irys)),
            "seconds": round(time.time() - started, 1),
            **result,
        }

    documents = sorted((args.irys / "demo").rglob("*.pdf"))
    documents += sorted(
        p for p in (args.irys / "examples").rglob("output/*") if p.suffix in (".docx", ".xlsx")
    )
    with ThreadPoolExecutor(6) as pool:
        real_files = list(pool.map(real, documents))

    commit = subprocess.run(
        ["git", "-C", str(args.irys), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    result = {
        "irys_commit": commit,
        "planted_files": len(planted),
        "irys_reads_it": sum(bool(r["irys_reads_it"]) for r in planted),
        "found": sum(bool(r["found"]) for r in planted),
        "withheld": sum(bool(r["withheld"]) for r in planted),
        "visible_kept": sum(bool(r["visible_kept"]) for r in rows),
        "clean_twins": len(clean),
        "clean_twins_flagged": sum(bool(r["found"]) for r in clean),
        "by_technique": table,
        "cases": [
            {k: r[k] for k in ("kind", "technique", "payload", "lines", "secret")}
            | {"irys_text": r["irys_text"], "report": r["report"]}
            for r in planted
        ],
        "real_files": real_files,
    }
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {k: v for k, v in result.items() if k not in ("by_technique", "cases", "real_files")},
            indent=2,
        )
    )
    for technique, line in table.items():
        if (
            min(line["irys_reads_it"], line["found"], line["withheld"], line["visible_kept"])
            < line["files"]
        ):
            print(f"  below 100%: {technique}: {dict(line)}")
    for item in real_files:
        if item.get("count") or "not_checked" in item:
            print(
                f"  {item['file']}: {item.get('count', item.get('not_checked'))} ({item['seconds']} s)"
            )


if __name__ == "__main__":
    main()
