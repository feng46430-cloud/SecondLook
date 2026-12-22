#!/usr/bin/env python3
"""Optional, idempotent hook installer for SecondLook (AGY PreInvocation + Codex PostToolUse).

Never mounts a blocking Stop hook and never modifies unrelated hook entries.
For Codex, trusts only SecondLook's own PostToolUse entry via native `hooks/list`.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

HOME = Path.home()
LAUNCHER_SRC = Path(__file__).resolve().parent / "secondlook_nudge_launcher.py"
LAUNCHER_DST = HOME / ".gemini" / "config" / "hooks" / "secondlook_nudge_launcher.py"
AGY_HOOKS_JSON = HOME / ".gemini" / "config" / "hooks.json"
MATCHER = "Bash|shell|shell_command|exec_command|apply_patch|write_file|edit_file"
AGY_HOOK_ID = "secondlook-nudge"


def _quote(p: Path) -> str:
    s = str(p).replace("\\", "/")
    return f'"{s}"' if " " in s else s


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as tf:
        tmp = Path(tf.name)
        tf.write(data)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _discover_codex_profiles() -> list[Path]:
    found: list[Path] = []
    for entry in HOME.glob(".codex*"):
        if not entry.is_dir():
            continue
        if entry.name == ".codex" or (entry / "config.toml").is_file() or (entry / "auth.json").is_file():
            found.append(entry)
    found.sort(key=lambda p: (0 if p.name == ".codex" else 1, p.name.casefold()))
    return found


def _find_codex_exe() -> Path | None:
    winapps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
    if winapps.is_dir():
        for c in sorted(winapps.glob("OpenAI.Codex_*/app/resources/codex.exe"), reverse=True):
            if c.is_file():
                return c
    local_bin = Path(os.environ.get("LOCALAPPDATA", str(HOME / "AppData" / "Local"))) / "OpenAI" / "Codex" / "bin"
    if local_bin.is_dir():
        cands = sorted((p for p in local_bin.glob("*/codex.exe") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
        if cands:
            return cands[0]
    found = shutil.which("codex")
    if found and found.lower().endswith(".exe") and Path(found).is_file():
        return Path(found)
    return None


def _list_codex_hooks(codex_exe: Path, profile: Path, cwd: Path, timeout: float = 12.0) -> list[dict]:
    safe = {
        "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC",
        "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
        "HOMEDRIVE", "HOMEPATH", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "PROGRAMDATA", "SYSTEMDRIVE", "NUMBER_OF_PROCESSORS", "OS",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in safe}
    env["CODEX_HOME"] = str(profile)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            [str(codex_exe), "app-server"], cwd=str(cwd), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except OSError:
        return []
    q: queue.Queue = queue.Queue()

    def _reader() -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            with contextlib.suppress(ValueError, UnicodeDecodeError):
                q.put(json.loads(line))

    threading.Thread(target=_reader, daemon=True).start()

    def _send(method: str, params: dict, mid: int | None = None) -> dict | None:
        if proc.stdin is None:
            return None
        msg: dict = {"method": method, "params": params}
        if mid is not None:
            msg["id"] = mid
        proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()
        if mid is None:
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                resp = q.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                return None
            if resp.get("id") == mid:
                return resp
        return None

    try:
        if _send("initialize", {"clientInfo": {"name": "secondlook-hooks", "version": "1.0"}, "capabilities": {"experimentalApi": True}}, 1) is None:
            return []
        _send("initialized", {})
        resp = _send("hooks/list", {"cwds": [str(cwd)]}, 2)
        if not isinstance(resp, dict) or "error" in resp:
            return []
        data = (resp.get("result") or {}).get("data") or []
        return [h for h in (data[0].get("hooks") if data and isinstance(data[0], dict) else []) if isinstance(h, dict)]
    except OSError:
        return []
    finally:
        with contextlib.suppress(OSError):
            if proc.stdin:
                proc.stdin.close()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()


def _upsert_trust(text: str, key: str, trusted_hash: str) -> str:
    key_lit = f"'{key}'" if "'" not in key and "\n" not in key else json.dumps(key, ensure_ascii=False)
    key_dq = json.dumps(key, ensure_ascii=False)
    pat = re.compile(rf"(?m)^\[hooks\.state\.(?:{re.escape(key_lit)}|{re.escape(key_dq)})\]\s*$")
    line = f"trusted_hash = {json.dumps(trusted_hash, ensure_ascii=False)}"
    m = pat.search(text)
    if not m:
        block = f"[hooks.state.{key_lit}]\n{line}\n"
        sep = "" if not text else ("\n" if text.endswith("\n\n") or text.endswith("\n") else "\n\n")
        if text.endswith("\n") and not text.endswith("\n\n"):
            sep = "\n"
        updated = text + sep + block
    else:
        start = m.end()
        nxt = re.search(r"(?m)^\[", text[start:])
        end = start + nxt.start() if nxt else len(text)
        body = text[start:end]
        th_pat = re.compile(r"(?m)^trusted_hash\s*=.*$")
        if th_pat.search(body):
            new_body = th_pat.sub(lambda _: line, body, count=1)
        else:
            new_body = f"\n{line}\n{body.lstrip(chr(13) + chr(10))}"
        updated = text[:start] + new_body + text[end:]
    tomllib.loads(updated)
    return updated


def _is_secondlook_hook(group: dict) -> bool:
    for h in group.get("hooks") or []:
        if isinstance(h, dict) and "secondlook_nudge_launcher.py" in str(h.get("command") or ""):
            return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Install/uninstall optional SecondLook shoulder-tap hooks.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--install", action="store_true")
    mode.add_argument("--uninstall", action="store_true")
    args = ap.parse_args()

    py = Path(sys.executable)
    codex_cmd = f"{_quote(py)} -I -B -X utf8 {_quote(LAUNCHER_DST)} --hook codex --event post_tool"
    agy_cmd = f"{_quote(py)} -I -B -X utf8 {_quote(LAUNCHER_DST)} --hook agy --event pre_invocation"
    profiles = _discover_codex_profiles()

    if args.dry_run:
        print(json.dumps({
            "mode": "dry-run",
            "launcher_dst": str(LAUNCHER_DST),
            "agy_hooks_json": str(AGY_HOOKS_JSON),
            "agy_command": agy_cmd,
            "codex_profiles": [p.name for p in profiles],
            "codex_command": codex_cmd,
            "stop_hook": False,
        }, ensure_ascii=False, indent=2))
        return 0

    if args.install:
        _atomic_write(LAUNCHER_DST, LAUNCHER_SRC.read_bytes())
        if AGY_HOOKS_JSON.parent.is_dir():
            doc = json.loads(AGY_HOOKS_JSON.read_text(encoding="utf-8-sig")) if AGY_HOOKS_JSON.is_file() else {}
            hooks = doc.setdefault("hooks", {})
            pre = [g for g in (hooks.get("PreInvocation") or []) if not (isinstance(g, dict) and g.get("id") == AGY_HOOK_ID)]
            pre.append({"id": AGY_HOOK_ID, "enabled": True, "command": agy_cmd, "timeout": 10})
            hooks["PreInvocation"] = pre
            _atomic_write(AGY_HOOKS_JSON, (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

        codex_exe = _find_codex_exe()
        for prof in profiles:
            hp = prof / "hooks.json"
            doc = json.loads(hp.read_text(encoding="utf-8-sig")) if hp.is_file() else {}
            hooks = doc.setdefault("hooks", {})
            post = [g for g in (hooks.get("PostToolUse") or []) if not (isinstance(g, dict) and _is_secondlook_hook(g))]
            post.append({"matcher": MATCHER, "hooks": [{"type": "command", "command": codex_cmd, "timeout": 10}]})
            hooks["PostToolUse"] = post
            _atomic_write(hp, (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            cfg = prof / "config.toml"
            if codex_exe and cfg.is_file():
                resolved_hp = hp.resolve()
                for row in _list_codex_hooks(codex_exe, prof, HOME):
                    if row.get("eventName") == "postToolUse" and row.get("command") == codex_cmd:
                        src = row.get("sourcePath")
                        if src and Path(str(src)).resolve() == resolved_hp:
                            key = str(row.get("key") or "")
                            chash = str(row.get("currentHash") or "")
                            if key and chash.startswith("sha256:"):
                                cur = cfg.read_text(encoding="utf-8-sig")
                                upd = _upsert_trust(cur, key, chash)
                                if upd != cur:
                                    _atomic_write(cfg, upd.encode("utf-8"))
        print("Installed SecondLook hooks (AGY PreInvocation + Codex PostToolUse).")
        return 0

    # Uninstall
    if AGY_HOOKS_JSON.is_file():
        doc = json.loads(AGY_HOOKS_JSON.read_text(encoding="utf-8-sig"))
        hooks = doc.get("hooks") or {}
        if "PreInvocation" in hooks:
            hooks["PreInvocation"] = [g for g in hooks["PreInvocation"] if not (isinstance(g, dict) and g.get("id") == AGY_HOOK_ID)]
            _atomic_write(AGY_HOOKS_JSON, (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    for prof in profiles:
        hp = prof / "hooks.json"
        if hp.is_file():
            doc = json.loads(hp.read_text(encoding="utf-8-sig"))
            hooks = doc.get("hooks") or {}
            if "PostToolUse" in hooks:
                hooks["PostToolUse"] = [g for g in hooks["PostToolUse"] if not (isinstance(g, dict) and _is_secondlook_hook(g))]
                _atomic_write(hp, (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    if LAUNCHER_DST.is_file():
        LAUNCHER_DST.unlink()
    print("Uninstalled SecondLook hooks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
