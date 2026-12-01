# manifest バリデータ: RECORDER-SPEC §5.2 の必須条件と §5.3 の意味論を検査する（改名後の識別子で照合）
import json
import re
import sys
from datetime import datetime
from pathlib import Path

REASONS = {"user", "comment", "secure_input", "denylist_app"}
SESSION_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}_[A-Za-z0-9-]+$")
SCHEMA_VERSION_RE = re.compile(r"^1\.\d+$")


def parse_ts(s):
    return datetime.fromisoformat(s)


def validate(manifest_path: Path):
    errors = []
    m = json.loads(manifest_path.read_text(encoding="utf-8"))
    base = manifest_path.parent

    # トップレベル
    for key in ["schema", "schema_version", "session_id", "started_at", "status", "events"]:
        if key not in m:
            errors.append(f"必須キーなし: {key}")
    if m.get("schema") != "recordreplay.manifest":
        errors.append(f"schema が recordreplay.manifest でない: {m.get('schema')}")
    if not SCHEMA_VERSION_RE.match(str(m.get("schema_version", ""))):
        errors.append(f"schema_version 形式不正: {m.get('schema_version')}")
    if not SESSION_ID_RE.match(str(m.get("session_id", ""))):
        errors.append(f"session_id 形式不正: {m.get('session_id')}")
    if m.get("status") not in ("recording", "complete", "incomplete"):
        errors.append(f"status 不正: {m.get('status')}")

    events = m.get("events", [])
    redactions = {r["seq"]: r for r in m.get("redactions", [])}

    # seq 連番・timestamp 単調非減少
    prev_ts = None
    for i, e in enumerate(events, start=1):
        if e.get("seq") != i:
            errors.append(f"seq が連番でない: 位置 {i} に seq={e.get('seq')}")
        ts = parse_ts(e["timestamp"])
        if prev_ts is not None and ts < prev_ts:
            errors.append(f"timestamp が単調でない: seq={e.get('seq')}")
        prev_ts = ts

    by_seq = {e["seq"]: e for e in events}
    for e in events:
        t = e.get("type")
        if t == "screenshot":
            if not e.get("file"):
                errors.append(f"screenshot に file なし: seq={e['seq']}")
            else:
                exists = (base / e["file"]).exists()
                if e["seq"] in redactions:
                    if exists:
                        errors.append(f"redaction 済みなのに画像が残っている: seq={e['seq']}")
                elif not exists:
                    errors.append(f"画像欠損（記録破損）: seq={e['seq']} file={e['file']}")
        elif t == "comment":
            if e.get("cancelled") is True:
                if "text" in e:
                    errors.append(f"取消コメントが text を持つ: seq={e['seq']}")
            else:
                if not e.get("text"):
                    errors.append(f"コメントに text なし: seq={e['seq']}")
                if "anchor_seq" not in e:
                    errors.append(f"コメントに anchor_seq なし: seq={e['seq']}")
                else:
                    anchor = by_seq.get(e["anchor_seq"])
                    if anchor is None or anchor.get("type") != "screenshot":
                        errors.append(f"anchor_seq の参照先が screenshot でない: seq={e['seq']}")
                    elif anchor.get("anchor_for_seq") != e["seq"]:
                        errors.append(f"anchor の相互参照不一致: comment seq={e['seq']}")
                    if e.get("file"):
                        cpath = base / e["file"]
                        if not cpath.exists():
                            errors.append(f"コメントファイル欠損: seq={e['seq']}")
                        elif cpath.read_text(encoding="utf-8") not in (e["text"], e["text"] + "\n"):
                            errors.append(f"コメントファイルと text が不一致: seq={e['seq']}")
        elif t in ("pause", "resume"):
            if e.get("reason") not in REASONS:
                errors.append(f"{t} の reason 不正: seq={e['seq']} reason={e.get('reason')}")

    # stats 整合（comments 系のみ厳密に見る）
    stats = m.get("stats")
    if stats is not None:
        n_saved = len([e for e in events if e["type"] == "comment" and not e.get("cancelled")])
        n_cancel = len([e for e in events if e["type"] == "comment" and e.get("cancelled")])
        if stats.get("comments") != n_saved:
            errors.append(f"stats.comments 不一致: {stats.get('comments')} != {n_saved}")
        if stats.get("cancelled_comments") != n_cancel:
            errors.append(f"stats.cancelled_comments 不一致: {stats.get('cancelled_comments')} != {n_cancel}")
        if stats.get("redacted") != len(redactions):
            errors.append(f"stats.redacted 不一致: {stats.get('redacted')} != {len(redactions)}")

    return errors


if __name__ == "__main__":
    path = Path(sys.argv[1])
    errs = validate(path)
    if errs:
        print("INVALID:")
        for e in errs:
            print(" -", e)
        sys.exit(1)
    print("VALID:", path)
