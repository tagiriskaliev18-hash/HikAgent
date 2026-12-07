"""Portable entrypoint that adds repo root and optional local deps/ to sys.path."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for candidate in (ROOT, ROOT / "deps"):
    s = str(candidate)
    if candidate.exists() and s not in sys.path:
        sys.path.insert(0, s)

from hikagent.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
