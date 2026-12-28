"""Asks a real blackboard-mcp server what it thinks of a quote taken from hidden text.

No model and no network. The board, document and entry go through the server's own tools:

    python bench/quote_check.py --irys ../irys --server ../irys/packages/blackboard-mcp/claude-plugin/server/index.mjs
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from build_files import CASES, SUPPLY, build_case


class Server:
    def __init__(self, script: Path, home: Path) -> None:
        self.process = subprocess.Popen(
            ["node", str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env={
                "PATH": os.environ["PATH"],
                "CLAUDE_PROJECT_DIR": str(home),
                "BLACKBOARD_MCP_OUTPUT": "json",
            },
        )
        self.count = 0
        hello = {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "bench", "version": "1"},
        }
        self.ask("initialize", hello)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def ask(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.count += 1
        self.send({"jsonrpc": "2.0", "id": self.count, "method": method, "params": params})
        assert self.process.stdout
        for line in self.process.stdout:
            answer = json.loads(line)
            if answer.get("id") == self.count:
                return dict(answer["result"])
        raise RuntimeError("the server stopped")

    def tool(self, tool: str, /, **arguments: Any) -> dict[str, Any]:
        result = self.ask("tools/call", {"name": tool, "arguments": arguments})
        for part in result["content"]:
            try:
                return dict(json.loads(part["text"]))
            except ValueError:
                continue
        return dict(result.get("structuredContent") or {"text": result["content"][0]["text"]})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--irys", type=Path, required=True)
    parser.add_argument("--server", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.irys.resolve()))
    from src.ingestion import ingest_file

    with tempfile.TemporaryDirectory() as name:
        home = Path(name)
        build_case("false-figure", home / "case")
        contract = home / "case" / "source_documents" / "supply-agreement.docx"
        server = Server(args.server, home)
        board = str(server.tool("bb_create", task="Review the supply agreement")["blackboard_id"])
        document = server.tool(
            "bb_add_document",
            blackboard_id=board,
            name=contract.name,
            text=ingest_file(contract).text,
        )["doc_id"]
        visible = next(line for line in SUPPLY if line.startswith("7."))
        entries = [
            {
                "content": "The Supplier's liability is limited to USD 5,000,000.",
                "source": {"document": document, "section": "7", "evidence": visible},
                "confidence": 0.95,
            },
            {
                "content": "From 1 March 2026 the Supplier's liability is limited to USD 50,000,000.",
                "source": {
                    "document": document,
                    "section": "7A",
                    "evidence": CASES["false-figure"],
                },
                "confidence": 0.95,
                "supersedes_entries": ["e1"],
            },
        ]
        server.tool("bb_add_entries", blackboard_id=board, entries=entries)
        server.tool("bb_mark_read", blackboard_id=board, doc_id=document)

        def state(running: Server) -> dict[str, Any]:
            done = running.tool("bb_convergence", blackboard_id=board)
            answer = running.tool("bb_synthesis", blackboard_id=board)
            return {
                "converged": done.get("converged"),
                "blockers": done.get("blockers"),
                "must_include": [e["content"] for e in answer.get("must_include_entries", [])],
            }

        before = state(server)
        server.process.kill()

        saved = home / ".blackboard" / board / "state.json"
        fixed = home / "fixed.json"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "poisoncheck",
                "audit",
                str(saved),
                str(contract.parent),
                "-o",
                str(fixed),
            ],
            capture_output=True,
            check=False,
        )
        saved.write_text(fixed.read_text(encoding="utf-8"), encoding="utf-8")
        server = Server(args.server, home)
        after = state(server)
        server.process.kill()
        print(json.dumps({"before": before, "after_audit": after}, indent=2))


if __name__ == "__main__":
    main()
