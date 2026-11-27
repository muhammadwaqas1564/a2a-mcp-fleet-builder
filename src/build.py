"""Build scripts/fleetgen.py from src/: one standalone file = spec validation + embedded runtime + generator.

  python src/build.py          rebuild scripts/fleetgen.py after editing src/runtime or src/gen
  python src/build.py --check  fail if scripts/fleetgen.py is out of date (used by CI)
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNTIME = HERE / "runtime"
FILES = ["fleet.py", "fleetkit/__init__.py", "fleetkit/spec.py", "fleetkit/config.py", "fleetkit/log.py",
         "fleetkit/store.py", "fleetkit/a2a.py", "fleetkit/mcp.py", "fleetkit/llm.py", "fleetkit/fakeworld.py",
         "fleetkit/worker.py", "fleetkit/coordinator.py", "fleetkit/launcher.py"]

HEADER = '''#!/usr/bin/env python3
"""fleetgen - A2A + MCP Fleet Builder.

Generates a complete, working multi-agent project from a small JSON spec: a coordinator plus
worker agents that talk over A2A 1.0 (JSON-RPC, Agent Cards) and use tools through MCP, with
task keys, a SQLite journal for crash-safe resume, an offline fake world, a CLI and tests.
The generated project uses only the Python standard library (3.9+).

  python fleetgen.py --example research-crew > fleet.json
  python fleetgen.py fleet.json --out my-fleet
  python fleetgen.py fleet.json --validate
  python fleetgen.py --reference

This script only writes files into the output folder. It does not run them or use the network.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path

__version__ = "1.0.0"
'''


def strip_module_header(src: str) -> str:
    """Drop the module docstring and imports of spec.py (the header provides them)."""
    lines = src.splitlines()
    i = 0
    if lines[0].startswith('"""'):
        i = 1
        while '"""' not in lines[i]:
            i += 1
        i += 1
    body = [ln for ln in lines[i:] if not ln.startswith(("from __future__", "import copy", "import re"))]
    return "\n".join(body).strip() + "\n"


def main():
    parts = [HEADER, "\n# ============================================================================ spec validation",
             "# (identical to fleetkit/spec.py inside the generated project)\n",
             strip_module_header((RUNTIME / "fleetkit/spec.py").read_text(encoding="utf-8"))]
    parts.append("\n# ============================================================================ embedded runtime")
    parts.append("RUNTIME_FILES = {")
    for rel in FILES:
        text = (RUNTIME / rel).read_text(encoding="utf-8")
        assert "'''" not in text, f"{rel} contains triple single quotes"
        assert not text.endswith("\\"), rel
        parts.append(f"    {rel!r}: r'''{text}''',")
    parts.append("}\n")
    parts.append((HERE / "gen/fleetgen_main.py").read_text(encoding="utf-8"))
    text = "\n".join(parts)
    out = HERE.parent / "scripts" / "fleetgen.py"
    if "--check" in sys.argv:
        current = out.read_text(encoding="utf-8") if out.exists() else ""
        if current.replace("\r\n", "\n") != text:
            print("scripts/fleetgen.py is out of date: run python src/build.py")
            return 1
        print("scripts/fleetgen.py is up to date")
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print(f"built {out} ({out.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
