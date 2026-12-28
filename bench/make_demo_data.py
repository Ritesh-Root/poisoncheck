"""Copies the measured results that the demo page shows into demo/source/data.json.

Then build the page with the Astryx CLI 0.7.17:
  astryx theme build demo/source/theme.ts --out demo/source/poisoncheck.css
  astryx experimental export demo/source/page.tsx --out demo/index.html
"""

import json
from pathlib import Path

here = Path(__file__).parent
results, check = (
    json.loads((here / f"{name}.json").read_text("utf-8")) for name in ("results", "quote_check")
)
board = check["blackboard_mcp"]
by_file: dict[str, dict[str, int]] = {}
for trick, line in results["by_technique"].items():
    row = by_file.setdefault(trick.split(": ")[0], {"files": 0, "read": 0, "found": 0})
    for key, source in (("files", "files"), ("read", "irys_reads_it"), ("found", "found")):
        row[key] += line[source]
data = {
    "planted": results["planted_files"],
    "techniques": len(results["by_technique"]),
    "irys_reads_it": results["irys_reads_it"],
    "found": results["found"],
    "clean": results["clean_twins"],
    "clean_flagged": results["clean_twins_flagged"],
    "real": {
        "files": len(results["real_files"]),
        "words": round(sum(f.get("words", 0) for f in results["real_files"]), -3),
        # A file that was not checked has no count, and must not look clean.
        "flagged": sum(f.get("count") != 0 for f in results["real_files"]),
    },
    "board": {
        "before": {k: board["before"][k] for k in ("converged", "must_include")},
        "after": {k: board["after_audit"][k] for k in ("converged", "must_include")},
        "is_same_with_quote_check": board["before"]
        == check["blackboard_mcp_with_pull_request_63"]["before"],
    },
    "by_file": [{"kind": kind, **row} for kind, row in by_file.items()],
    "cases": results["cases"],
}
text = json.dumps(data, ensure_ascii=False, indent=1)
(here.parent / "demo" / "source" / "data.json").write_text(text + "\n", "utf-8")
