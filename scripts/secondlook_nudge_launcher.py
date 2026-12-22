"""Shared AGY PreInvocation / Codex PostToolUse nudge launcher for SecondLook."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys


def main() -> int:
    if os.environ.get("SECONDLOOK_COMPANION") == "1" or os.environ.get("MUTUAL_WAKE_ACTIVE") == "1":
        return 0
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        return 0
    target = Path(local_app_data) / "SecondLook" / "app-v2" / "core" / "nudge_hook.py"
    if not target.is_file():
        return 0
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(target), *sys.argv[1:]],
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
            check=False,
        )
        return int(proc.returncode)
    except OSError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
