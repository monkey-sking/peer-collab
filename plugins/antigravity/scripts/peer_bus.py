#!/usr/bin/env python3
"""Antigravity plugin CLI shim delegating to peer_collab.cli."""
from __future__ import annotations

import os
from pathlib import Path
import sys


def _ensure_import_path() -> None:
    here = Path(__file__).resolve().parent
    candidates: list[Path] = []
    env_src = os.environ.get("PEER_COLLAB_SRC", "").strip()
    if env_src:
        candidates.append(Path(env_src).expanduser())
    if len(here.parents) >= 3:
        candidates.append(here.parents[2] / "src")
    hint_file = here / "_src_path"
    if hint_file.is_file():
        try:
            raw = hint_file.read_text(encoding="utf-8").strip()
            if raw:
                candidates.append(Path(raw).expanduser())
        except OSError:
            pass
    for cand in candidates:
        if (cand / "peer_collab").is_dir():
            s = str(cand)
            if s not in sys.path:
                sys.path.insert(0, s)
            return


_ensure_import_path()

from peer_collab.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
