"""Copies the measured results into demo/data.js, so the page works from a double click."""

import json
from pathlib import Path

here = Path(__file__).parent
data = {
    name: json.loads((here / f"{name}.json").read_text("utf-8"))
    for name in ("results", "quote_check")
}
target = here.parent / "demo" / "data.js"
target.write_text(f"window.POISONCHECK = {json.dumps(data, ensure_ascii=False)};\n", "utf-8")
