"""Build isolated state packets with the checkout's real hook, collector and engine."""
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

UI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(UI.parent / "core"))


def exercise(folder, platform, case):
    sid = f"fixture-{platform}-{case}"
    packets = []
    engine = core.CompanionEngine(lambda packet: packets.append(deepcopy(packet)), nudge_dir=folder)
    # The collector can trigger a new model call on turn change. Never invoke a model here.
    engine._spawn_observe = lambda *args, **kwargs: None
    slot = core.SessionSlot(session_id=sid, platform=platform)
    engine.slots[sid] = slot
    engine.session = {"id": sid, "platform": platform, "bound": True, "title": "Test"}
    record = folder / f"{sid}.jsonl"

    def start_turn(number):
        row = ({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>test {number}</USER_REQUEST>"}
               if platform == "AGY" else {"type": "turn_context", "payload": {"turn_id": f"t{number}"}})
        with record.open("a", encoding="utf-8") as fp:
            print(json.dumps(row), file=fp)
        slot.record_path = str(record)
        asyncio.run(engine.poll_tick())

    start_turn(1)
    tid = slot.tail.turn_id
    assert slot.tail.in_progress
    packets.clear()
    for _ in range(2 if case == "repeat" else 1):
        result = core.ParseResult("opinion", "o1", "risk", "需要复测。", "上次测试早于本次修改。")
        item = engine.store.apply(sid, tid, "observe", result, origin="main", audience="ai")
        engine.maybe_nudge(sid, tid, item, True, True, origin="main", platform=platform)
    before = deepcopy(engine.snapshot_state())
    hook = platform.lower()
    if case == "other_platform":
        hook = "codex" if hook == "agy" else "agy"
    data = ({"conversationId": sid, "invocationNum": 1} if hook == "agy"
            else {"session_id": sid, "turn_id": tid, "hook_event_name": "PostToolUse"})
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", core.nudge_hook.__file__, "--hook", hook, "--nudge-dir", str(folder)],
        input=json.dumps(data), text=True, encoding="utf-8", capture_output=True, check=True, timeout=8)
    output = json.loads(proc.stdout or "{}")
    injected = json.dumps(output, ensure_ascii=False).count(result.summary)
    asyncio.run(engine.poll_tick())
    sent = packets[:]
    packets.clear()
    if case == "normal":
        start_turn(2)
        assert slot.tail.turn_id != tid
    return dict(platform=platform, case=case, before=before, injected=injected, sent=sent,
                changed=packets, latest=engine.snapshot_state())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=UI / "tests") as tmp:
        os.environ["LOCALAPPDATA"] = tmp
        os.environ["SECONDLOOK_LOG_DIR"] = str(Path(tmp) / "logs")
        import companion as core

        print(json.dumps([exercise(Path(tmp), platform, case) for platform in ("AGY", "Codex")
                          for case in ("normal", "repeat", "other_platform")]))
