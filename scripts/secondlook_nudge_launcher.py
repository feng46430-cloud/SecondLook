"""Shared AGY PreInvocation / Codex PostToolUse nudge launcher for SecondLook (in-process)."""
import os
import sys


def main() -> int:
    if os.environ.get("SECONDLOOK_COMPANION") == "1" or os.environ.get("MUTUAL_WAKE_ACTIVE") == "1":
        return 0
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        return 0
    core_dir = os.path.join(local_app_data, "SecondLook", "app-v2", "core")
    target = os.path.join(core_dir, "nudge_hook.py")
    if not os.path.isfile(target):
        return 0
    sys.dont_write_bytecode = True
    if core_dir not in sys.path:
        sys.path.insert(0, core_dir)
    try:
        import nudge_hook  # type: ignore
        return int(nudge_hook.main() or 0)
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
