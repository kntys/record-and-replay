# エンジン dry-run（GUIなし・撮影スタブ）: start→撮影→重複除去→pause→コメント保存/取消→resume→録画中コメント→stop→redaction
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import engine  # noqa: E402

JST = timezone(timedelta(hours=9))
BASE = datetime(2026, 11, 21, 14, 30, 5, 120000, tzinfo=JST)


class Clock:
    def __init__(self):
        self.t = BASE

    def now(self):
        return self.t

    def advance(self, sec):
        self.t += timedelta(seconds=sec)


class CaptureStub:
    """書く内容を差し替えられる撮影スタブ。呼出回数も数える。"""

    def __init__(self):
        self.calls = 0
        self.content = b"frame-A"
        self.fail = False

    def __call__(self, path):
        self.calls += 1
        if self.fail:
            return False
        Path(path).write_bytes(self.content)
        return True


def main():
    root = Path(tempfile.mkdtemp(prefix="rr-dryrun-"))
    clock = Clock()
    cap = CaptureStub()
    rec = engine.Recorder(root, cap, app_fn=lambda: "Stub App", now_fn=clock.now)

    # 1. start（開始直後に1枚撮る。戻り値は初回撮影の結果文字列、フォルダは rec.session_dir）
    rec.start("テスト テーマ")
    session_dir = Path(rec.session_dir)
    assert session_dir.parent == root, session_dir
    assert (session_dir / "screenshots").is_dir()
    assert (session_dir / "comments").is_dir()
    assert (session_dir / "recorder.log").exists()

    def manifest():
        return json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))

    def events():
        return manifest()["events"]

    def last_screenshot():
        return [e for e in events() if e["type"] == "screenshot"][-1]

    # start 直後の撮影が無ければ tick で補う（実装差を吸収）
    if not any(e["type"] == "screenshot" for e in events()):
        rec.tick()
    first = last_screenshot()
    assert first["app"] == "Stub App", first
    calls_after_first = cap.calls

    # 2. 同一内容 → dedupe でイベントが増えない
    clock.advance(2)
    rec.tick()
    assert len([e for e in events() if e["type"] == "screenshot"]) == 1, events()

    # 3. 内容変更 → skipped_identical=1 を伴う screenshot
    cap.content = b"frame-B"
    clock.advance(2)
    rec.tick()
    second = last_screenshot()
    assert second.get("skipped_identical") == 1, second

    # 4. 手動 pause 中は tick で撮影しない
    clock.advance(5)
    rec.pause("user")
    calls_at_pause = cap.calls
    clock.advance(2)
    rec.tick()
    assert cap.calls == calls_at_pause, "paused 中に撮影した"

    # 5. 一時停止中コメント: アンカー→予約→保存（step 付き）
    cap.content = b"frame-C"
    clock.advance(60)
    reserved = rec.begin_comment()
    anchor = last_screenshot()
    assert anchor.get("anchor_for_seq") == reserved, (anchor, reserved)
    clock.advance(30)
    rec.save_comment(
        "理由のコメント",
        step={"operation": "操作X", "inputs": "", "target_file": None,
              "expected_result": "結果Y", "check_method": ""},
    )
    comments = [e for e in events() if e["type"] == "comment"]
    saved = comments[-1]
    assert saved["seq"] == reserved and saved["text"] == "理由のコメント", saved
    assert saved["anchor_seq"] == anchor["seq"], saved
    assert saved["timestamp"] == anchor["timestamp"], (saved, anchor)
    assert saved["saved_at"] > saved["timestamp"], saved
    assert saved["step"]["operation"] == "操作X" and saved["step"]["inputs"] is None, saved
    cfile = session_dir / saved["file"]
    assert cfile.read_text(encoding="utf-8") in ("理由のコメント", "理由のコメント\n")
    # 一時停止中だったので自動 resume は無い
    assert not any(e["type"] == "resume" for e in events()), events()

    # 6. 一時停止中コメントの取消
    cap.content = b"frame-D"
    clock.advance(10)
    reserved2 = rec.begin_comment()
    clock.advance(5)
    rec.cancel_comment()
    cancelled = [e for e in events() if e["type"] == "comment"][-1]
    assert cancelled["seq"] == reserved2 and cancelled.get("cancelled") is True, cancelled
    assert "text" not in cancelled, cancelled

    # 7. 手動 resume → 撮影再開
    clock.advance(3)
    rec.resume("user")
    cap.content = b"frame-E"
    clock.advance(2)
    rec.tick()
    assert last_screenshot()["file"] != second["file"]

    # 8. 録画中コメント: アンカー→pause(comment)→保存→resume(comment)
    cap.content = b"frame-F"
    clock.advance(20)
    reserved3 = rec.begin_comment()
    ev = events()
    anchor3 = [e for e in ev if e["type"] == "screenshot"][-1]
    pause3 = [e for e in ev if e["type"] == "pause"][-1]
    assert anchor3.get("anchor_for_seq") == reserved3, (anchor3, reserved3)
    assert pause3["reason"] == "comment" and pause3["timestamp"] == anchor3["timestamp"], pause3
    clock.advance(15)
    rec.save_comment("二つ目のコメント")
    ev = events()
    resume_last = [e for e in ev if e["type"] == "resume"][-1]
    assert resume_last["reason"] == "comment", resume_last

    # 9. stop（debrief 付き、at 指定）
    clock.advance(10)
    stop_at = clock.now()
    rec.stop(
        debrief={"goal": "目的X", "files": "file-a", "hidden_settings": "",
                 "how_verified": "目視", "removed_images_reason": ""},
        at=stop_at,
    )
    m = manifest()
    assert m["status"] == "complete", m["status"]
    assert m["ended_at"] == stop_at.isoformat(timespec="milliseconds"), m["ended_at"]
    assert m["schema"] == "recordreplay.manifest", m["schema"]
    assert m["case_name"] == "テスト テーマ", m.get("case_name")
    assert m["debrief"]["goal"] == "目的X"
    st = m["stats"]
    n_saved = len([e for e in events() if e["type"] == "comment" and not e.get("cancelled")])
    n_cancel = len([e for e in events() if e["type"] == "comment" and e.get("cancelled")])
    assert st["comments"] == n_saved and st["cancelled_comments"] == n_cancel, st
    assert st["paused_sec"] > 0, st

    # 10. redaction: 画像削除＋記録＋debrief 反映
    target = second
    target_path = session_dir / target["file"]
    assert target_path.exists()
    engine.apply_redaction(session_dir, target["seq"], "テスト除外")
    m2 = manifest()
    assert not target_path.exists(), "redaction で画像が消えていない"
    assert len(m2["redactions"]) == 1 and m2["redactions"][0]["seq"] == target["seq"], m2["redactions"]
    assert m2["stats"]["redacted"] == 1, m2["stats"]
    assert "テスト除外" in (m2["debrief"].get("removed_images_reason") or ""), m2["debrief"]

    print("DRY-RUN OK")
    print("session_dir:", session_dir)
    print("events:", len(events()), "screenshots:", st["screenshots"],
          "comments:", st["comments"], "cancelled:", st["cancelled_comments"],
          "paused_sec:", st["paused_sec"])
    print("manifest:", session_dir / "manifest.json")


if __name__ == "__main__":
    main()
