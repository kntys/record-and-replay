"""Record & Replay engine (GUI-independent, standard library only).

This module records a "session": periodic screenshots plus user comments,
written into a vendor-neutral folder with a JSON manifest.

    <root>/<YYYYMMDD-HHMMSS>_<slug>/
        manifest.json      -- the source of truth
        recorder.log       -- human-readable log of events and errors
        screenshots/       -- kept images (identical consecutive frames dropped)
        comments/          -- one text file per saved comment

The engine never imports tkinter or any OS-specific module. Screen capture,
front-app detection and the clock are injected, so the engine can be driven
by any front end or by tests.

Transactions: every operation that changes the manifest builds the new state
in memory and then atomically replaces manifest.json. If that write fails, the
in-memory state is rolled back to exactly what it was before the call, files
created by the call are removed, and RecorderError is raised. The same call
can then be retried safely.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

__all__ = [
    "Recorder",
    "RecorderError",
    "apply_redaction",
    "list_screenshots",
    "slugify",
    "make_session_id",
    "format_timestamp",
    "DEFAULT_ROOT",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SCHEMA = "recordreplay.manifest"
SCHEMA_VERSION = "1.0"
APP_NAME = "recordreplay"
APP_DISPLAY_NAME = "Record & Replay"
APP_VERSION = "1.0.0"
TIMEZONE_NAME = "Asia/Tokyo"
JST = timezone(timedelta(hours=9))

DEFAULT_ROOT = "~/record-sessions"

DEFAULT_SETTINGS: dict[str, Any] = {
    "interval_sec": 2.0,
    "dedupe_identical": True,
    "image_format": "png",
    "max_long_edge_px": 2560,
    "display": None,
}

PAUSE_REASONS = ("user", "comment", "secure_input", "denylist_app")
AUTO_PAUSE_REASONS = ("secure_input", "denylist_app")
STEP_FIELDS = ("operation", "inputs", "target_file", "expected_result", "check_method")
DEBRIEF_FIELDS = ("goal", "files", "hidden_settings", "how_verified", "removed_images_reason")
NO_REASON_TEXT = "理由の記入なし"

SESSION_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}_[A-Za-z0-9-]+$")

# Recorder states
IDLE = "idle"
RECORDING = "recording"
PAUSED = "paused"
COMMENT_OPEN = "comment_open"
FINISHED = "finished"

# Results of a capture attempt (returned by tick() / start())
CAPTURED = "captured"   # a new image was kept and a screenshot event written
SKIPPED = "skipped"     # identical to the previous kept image; dropped
FAILED = "failed"       # capture_fn failed; nothing recorded, see recorder.log
INACTIVE = "inactive"   # not recording; nothing attempted
_READY = "ready"        # internal: image grabbed, not yet committed


class RecorderError(Exception):
    """Invalid operation or unrecoverable error (message is in Japanese)."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def now_jst() -> datetime:
    return datetime.now(JST)


def _to_jst(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.astimezone(JST)


def format_timestamp(dt: datetime) -> str:
    """ISO 8601 with milliseconds in JST, e.g. 2026-11-21T14:30:05.120+09:00."""
    return _to_jst(dt).isoformat(timespec="milliseconds")


def slugify(title: Optional[str]) -> str:
    """Replace runs of characters outside [A-Za-z0-9-] with '-', trim '-'."""
    slug = re.sub(r"[^A-Za-z0-9-]+", "-", title or "").strip("-")
    return slug or "session"


def make_session_id(started: datetime, title: Optional[str]) -> str:
    return f"{_to_jst(started):%Y%m%d-%H%M%S}_{slugify(title)}"


def _write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        _remove_quiet(tmp)
        raise


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _remove_quiet(path: Path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def _append_log(log_path: Path, message: str, level: str = "INFO",
                when: Optional[datetime] = None) -> None:
    stamp = format_timestamp(when or now_jst())
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} [{level}] {message}\n")
    except OSError:
        # Logging must never break recording.
        pass


def _normalize_step(step: Optional[dict]) -> Optional[dict]:
    """Return the 5-field step object, or None if every field is empty."""
    if not step:
        return None
    out: dict[str, Optional[str]] = {}
    for key in STEP_FIELDS:
        value = step.get(key)
        if isinstance(value, str):
            value = value.strip()
        out[key] = value if value not in (None, "") else None
    if all(v is None for v in out.values()):
        return None
    return out


# Instance attributes that make up the recorder's mutable state. They are
# snapshotted before each transaction and restored if the commit fails.
_STATE_FIELDS = (
    "_state", "_next_seq", "_last_ts", "_last_hash", "_last_file",
    "_last_fingerprint", "_skipped_pending", "_kept", "_paused_total",
    "_pause_started", "_pause_reason", "_comment_serial", "_comments_saved",
    "_comments_cancelled", "_pending_comment", "_ended_at",
)


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------

class Recorder:
    """State machine: idle -> recording <-> paused -> (comment_open) ... -> finished.

    Parameters
    ----------
    root_dir:   folder under which session folders are created.
    capture_fn: capture_fn(path) -> bool. Must write an image to ``path``.
                Returning False, raising, or not creating the file is a failure.
    app_fn:     optional app_fn() -> str | None, name of the frontmost app.
                It is called right after capture_fn returns successfully, so a
                front end may return a name it determined inside capture_fn.
    now_fn:     optional now_fn() -> datetime (defaults to the current JST time).
    settings:   overrides for DEFAULT_SETTINGS.
    process_fn: optional process_fn(path) -> None, called on a grabbed image
                that is about to be kept, before it is filed (e.g. downscale).
                Raising is a capture failure. When a fingerprint_fn is given,
                this runs only for frames that were not skipped, so expensive
                processing is never spent on unchanged frames.
    fingerprint_fn:
                optional fingerprint_fn(path) -> hashable | None, a cheap
                change fingerprint of the grabbed image (before process_fn).
                When it returns a value equal to the last kept frame's, the
                frame is treated as unchanged and skipped without running
                process_fn. Returning None disables fingerprint dedupe for
                that grab (the exact-hash dedupe below still applies). This
                exists because raw screen captures are not byte-stable
                (display dithering), so exact-hash dedupe alone may never
                fire on a real machine.
    """

    def __init__(self, root_dir, capture_fn: Callable[[str], bool],
                 app_fn: Optional[Callable[[], Optional[str]]] = None,
                 now_fn: Optional[Callable[[], datetime]] = None,
                 settings: Optional[dict] = None,
                 process_fn: Optional[Callable[[str], None]] = None,
                 fingerprint_fn: Optional[Callable[[str], Any]] = None):
        self.root_dir = Path(os.path.expanduser(str(root_dir)))
        self._capture_fn = capture_fn
        self._app_fn = app_fn
        self._now_fn = now_fn or now_jst
        self._process_fn = process_fn
        self._fingerprint_fn = fingerprint_fn

        merged = dict(DEFAULT_SETTINGS)
        if settings:
            merged.update(settings)
        try:
            merged["interval_sec"] = float(merged["interval_sec"])
        except (TypeError, ValueError):
            raise RecorderError("interval_sec は数値で指定してください。")
        if merged["interval_sec"] <= 0:
            raise RecorderError("interval_sec は 0 より大きい値にしてください。")
        fmt = str(merged["image_format"] or "").lower()
        if not re.fullmatch(r"[a-z0-9]+", fmt):
            raise RecorderError("image_format が不正です。")
        merged["image_format"] = fmt
        merged["dedupe_identical"] = bool(merged["dedupe_identical"])
        merged["max_long_edge_px"] = int(merged["max_long_edge_px"])
        self.settings = merged

        self.session_id: Optional[str] = None
        self.session_dir: Optional[Path] = None
        self.manifest: Optional[dict] = None
        self._started_at: Optional[datetime] = None
        self._aborted = False
        self._consecutive_failures = 0

        self._state = IDLE
        self._ended_at: Optional[datetime] = None
        self._next_seq = 1
        self._last_ts: Optional[datetime] = None
        self._last_hash: Optional[str] = None
        self._last_fingerprint: Any = None
        self._last_file: Optional[str] = None
        self._skipped_pending = 0
        self._kept = 0
        self._paused_total = 0.0
        self._pause_started: Optional[datetime] = None
        self._pause_reason: Optional[str] = None
        self._comment_serial = 0
        self._comments_saved = 0
        self._comments_cancelled = 0
        self._pending_comment: Optional[dict] = None

    # -- read-only properties ------------------------------------------------

    @property
    def state(self) -> str:
        return self._state

    @property
    def aborted(self) -> bool:
        return self._aborted

    @property
    def kept_count(self) -> int:
        return self._kept

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def pause_reason(self) -> Optional[str]:
        """Reason of the current pause (None when not paused).

        While a comment is open after a pause, this keeps the reason of the
        pause that is in effect ("comment" if the comment caused it).
        """
        return self._pause_reason

    @property
    def last_screenshot_path(self) -> Optional[Path]:
        if self.session_dir is None or self._last_file is None:
            return None
        return self.session_dir / self._last_file

    @property
    def started_at(self) -> Optional[datetime]:
        return self._started_at

    @property
    def ended_at(self) -> Optional[datetime]:
        return self._ended_at

    @property
    def paused_seconds(self) -> float:
        total = self._paused_total
        if self._pause_started is not None and self._state != FINISHED:
            total += max(0.0, (self._now() - self._pause_started).total_seconds())
        return total

    def elapsed_seconds(self) -> float:
        if self._started_at is None:
            return 0.0
        end = self._ended_at or self._now()
        return max(0.0, (end - self._started_at).total_seconds())

    def now(self) -> datetime:
        """Current time from the injected clock (JST)."""
        return self._now()

    def log(self, message: str, level: str = "INFO") -> None:
        """Append a line to the session's recorder.log (no-op before start)."""
        if self.session_dir is not None:
            _append_log(self.session_dir / "recorder.log", message, level, self._now())

    # -- internals -------------------------------------------------------------

    def _now(self) -> datetime:
        return _to_jst(self._now_fn())

    def _stamp(self, at: Optional[datetime] = None) -> datetime:
        """Given/current time, raised to the last event time so timestamps never go back."""
        ts = _to_jst(at) if at is not None else self._now()
        if self._last_ts is not None and ts < self._last_ts:
            ts = self._last_ts
        return ts

    @property
    def _shots_dir(self) -> Path:
        assert self.session_dir is not None
        return self.session_dir / "screenshots"

    @property
    def _comments_dir(self) -> Path:
        assert self.session_dir is not None
        return self.session_dir / "comments"

    @property
    def _tmp_capture(self) -> Path:
        # NOTE: the temp name must NOT start with a dot — sips (and
        # screencapture) treat a leading-dot file as invalid and skip it,
        # which surfaced as "sips で画像の寸法を読めませんでした".
        return self._shots_dir / f"tmp_capture.{self.settings['image_format']}"

    def _snapshot(self):
        m = self.manifest
        manifest_copy = None
        if m is not None:
            # Event dicts are never mutated after insertion, so copying the
            # top-level dict and the lists is enough for a full rollback.
            manifest_copy = dict(m)
            manifest_copy["events"] = list(m.get("events", []))
            manifest_copy["redactions"] = list(m.get("redactions", []))
        return manifest_copy, {name: getattr(self, name) for name in _STATE_FIELDS}

    def _restore(self, snapshot) -> None:
        manifest_copy, fields = snapshot
        self.manifest = manifest_copy
        for name, value in fields.items():
            setattr(self, name, value)

    def _write_manifest(self) -> None:
        assert self.session_dir is not None and self.manifest is not None
        try:
            _write_json_atomic(self.session_dir / "manifest.json", self.manifest)
        except OSError as exc:
            self.log(f"manifest.json の書き込みに失敗: {exc}", "ERROR")
            raise RecorderError(f"記録（manifest.json）を書き込めませんでした: {exc}") from exc

    @contextmanager
    def _transaction(self):
        """Mutate state inside the block; commit = atomic manifest write.

        On any failure the previous state is restored, paths appended to the
        yielded list are deleted, and the error is raised as RecorderError.
        """
        snapshot = self._snapshot()
        created: list[Path] = []
        try:
            yield created
            self._write_manifest()
        except BaseException as exc:
            self._restore(snapshot)
            for path in created:
                _remove_quiet(path)
            if isinstance(exc, OSError):
                self.log(f"記録の更新に失敗: {exc}", "ERROR")
                raise RecorderError(f"記録を更新できませんでした: {exc}") from exc
            raise

    def _append_event(self, etype: str, ts: datetime, **fields) -> dict:
        assert self.manifest is not None
        event = {"seq": self._next_seq, "type": etype, "timestamp": format_timestamp(ts)}
        event.update(fields)
        self._next_seq += 1
        self.manifest["events"].append(event)
        if self._last_ts is None or ts > self._last_ts:
            self._last_ts = ts
        return event

    def _insert_reserved_event(self, event: dict, ts: datetime) -> None:
        """Insert an event whose seq was reserved earlier (comments)."""
        assert self.manifest is not None
        events = self.manifest["events"]
        if any(e.get("seq") == event["seq"] for e in events):
            raise RecorderError(f"seq {event['seq']} はすでに記録されています。")
        events.append(event)
        events.sort(key=lambda e: e["seq"])
        if self._last_ts is None or ts > self._last_ts:
            self._last_ts = ts

    def _query_app(self) -> Optional[str]:
        if self._app_fn is None:
            return None
        try:
            name = self._app_fn()
        except Exception as exc:  # optional field: never fail the capture
            self.log(f"最前面アプリ名の取得に失敗: {exc}", "WARNING")
            return None
        if isinstance(name, str) and name.strip():
            return name.strip()
        return None

    def _grab(self, *, dedupe: bool) -> tuple[str, Optional[dict]]:
        """Capture into the temp file. Returns (_READY|SKIPPED|FAILED, grab info).

        Nothing is written to the manifest here. Order of work per grab:
        capture -> fingerprint (cheap change check; a match skips the frame
        before any expensive processing) -> process_fn (only for kept frames)
        -> exact hash (legacy dedupe backstop and integrity reference).
        """
        tmp = self._tmp_capture
        _remove_quiet(tmp)

        reason = None
        try:
            ok = self._capture_fn(str(tmp))
            if ok is False:
                reason = "capture_fn が失敗を返しました"
            elif not tmp.is_file() or tmp.stat().st_size == 0:
                reason = "画像ファイルが作成されませんでした"
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"

        fingerprint = None
        if reason is None and self._fingerprint_fn is not None:
            try:
                fingerprint = self._fingerprint_fn(str(tmp))
            except Exception:
                fingerprint = None  # best effort: never fail a grab over it

        if (reason is None and dedupe and self.settings["dedupe_identical"]
                and fingerprint is not None and self._last_fingerprint is not None
                and fingerprint == self._last_fingerprint):
            self._consecutive_failures = 0
            _remove_quiet(tmp)
            self._skipped_pending += 1
            return SKIPPED, None

        if reason is None and self._process_fn is not None:
            try:
                self._process_fn(str(tmp))
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"

        digest = None
        if reason is None:
            try:
                digest = _sha256(tmp)
            except OSError as exc:
                reason = f"撮影画像を読めませんでした: {exc}"

        if reason is not None:
            self._consecutive_failures += 1
            self.log(f"撮影失敗（連続 {self._consecutive_failures} 回）: {reason}", "ERROR")
            _remove_quiet(tmp)
            return FAILED, None

        self._consecutive_failures = 0
        if dedupe and self.settings["dedupe_identical"] and digest == self._last_hash:
            _remove_quiet(tmp)
            self._skipped_pending += 1
            return SKIPPED, None
        return _READY, {"tmp": tmp, "digest": digest, "fingerprint": fingerprint,
                        "app": self._query_app()}

    def _add_screenshot(self, ts: datetime, grab: dict, created: list,
                        anchor_for_seq: Optional[int] = None) -> dict:
        """Inside a transaction: move the grabbed image in place and add the event."""
        number = self._kept + 1
        name = f"{number:06d}_{ts:%H%M%S}.{self.settings['image_format']}"
        final = self._shots_dir / name
        created.append(grab["tmp"])
        created.append(final)
        os.replace(grab["tmp"], final)
        self._kept = number
        self._last_hash = grab["digest"]
        if grab.get("fingerprint") is not None:
            self._last_fingerprint = grab["fingerprint"]
        self._last_file = f"screenshots/{name}"

        fields: dict[str, Any] = {"file": self._last_file}
        if grab.get("app"):
            fields["app"] = grab["app"]
        if self._skipped_pending > 0:
            fields["skipped_identical"] = self._skipped_pending
            self._skipped_pending = 0
        if anchor_for_seq is not None:
            fields["anchor_for_seq"] = anchor_for_seq
        return self._append_event("screenshot", ts, **fields)

    def _do_pause(self, ts: datetime, reason: str) -> None:
        self._append_event("pause", ts, reason=reason)
        self._pause_started = ts
        self._pause_reason = reason
        self._state = PAUSED

    def _do_resume(self, ts: datetime, reason: str) -> None:
        self._append_event("resume", ts, reason=reason)
        if self._pause_started is not None:
            self._paused_total += max(0.0, (ts - self._pause_started).total_seconds())
        self._pause_started = None
        self._pause_reason = None
        self._state = RECORDING

    @staticmethod
    def _check_reason(reason: str) -> None:
        if reason not in PAUSE_REASONS:
            raise RecorderError(
                f"一時停止・再開の理由が不正です: {reason!r}（使えるのは {', '.join(PAUSE_REASONS)}）")

    # -- public API ------------------------------------------------------------

    def start(self, title: Optional[str] = None) -> str:
        """Create the session folder, write the manifest, take the first capture.

        ``title`` is stored in the manifest as ``case_name``.
        Returns the result of the first capture (CAPTURED or FAILED), so the
        caller can check screen-recording permission right away.
        """
        if self._state != IDLE:
            raise RecorderError("このレコーダーはすでに開始されています。新しいセッションは新しく開始してください。")

        title = title.strip() if isinstance(title, str) else None
        title = title or None
        ts = self._stamp()

        try:
            self.root_dir.mkdir(parents=True, exist_ok=True)
            base = make_session_id(ts, title)
            session_id, n = base, 2
            while (self.root_dir / session_id).exists():
                session_id = f"{base}-{n}"
                n += 1
            session_dir = self.root_dir / session_id
            session_dir.mkdir()
            (session_dir / "screenshots").mkdir()
            (session_dir / "comments").mkdir()
        except OSError as exc:
            raise RecorderError(f"セッションフォルダを作成できませんでした: {exc}") from exc

        assert SESSION_ID_RE.match(session_id), session_id

        settings_out: dict[str, Any] = {
            "interval_sec": self.settings["interval_sec"],
            "dedupe_identical": self.settings["dedupe_identical"],
            "image_format": self.settings["image_format"],
            "max_long_edge_px": self.settings["max_long_edge_px"],
        }
        if self.settings.get("display") is not None:
            settings_out["display"] = self.settings["display"]

        self.session_id = session_id
        self.session_dir = session_dir
        self._started_at = ts
        self.manifest = {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "session_id": session_id,
            "case_name": title,
            "status": "incomplete",
            "started_at": format_timestamp(ts),
            "ended_at": None,
            "timezone": TIMEZONE_NAME,
            "recorder": {
                "app": APP_NAME,
                "version": APP_VERSION,
                "host": socket.gethostname(),
            },
            "settings": settings_out,
            "events": [],
            "redactions": [],
        }
        try:
            self._write_manifest()
        except RecorderError:
            self.session_id = self.session_dir = self.manifest = self._started_at = None
            raise
        self._state = RECORDING
        self.log(f"{APP_DISPLAY_NAME} セッション開始: {session_id}（case_name: {title!r}）")

        status, grab = self._grab(dedupe=True)
        if status != _READY:
            return status
        with self._transaction() as created:
            self._add_screenshot(ts, grab, created)
        return CAPTURED

    def tick(self) -> str:
        """Take one periodic capture if recording. Returns CAPTURED/SKIPPED/FAILED/INACTIVE.

        After FAILED, ``consecutive_failures`` tells how many failed in a row.
        Raises RecorderError if the manifest could not be updated (nothing is
        recorded in that case and the image is discarded).
        """
        if self._state != RECORDING:
            return INACTIVE
        ts = self._stamp()
        status, grab = self._grab(dedupe=True)
        if status != _READY:
            return status
        with self._transaction() as created:
            self._add_screenshot(ts, grab, created)
        return CAPTURED

    def pause(self, reason: str = "user") -> None:
        self._check_reason(reason)
        if self._state == PAUSED:
            raise RecorderError("すでに一時停止中です。")
        if self._state != RECORDING:
            raise RecorderError("録画中ではないため一時停止できません。")
        with self._transaction():
            self._do_pause(self._stamp(), reason)
        self.log(f"一時停止（理由: {reason}）")

    def resume(self, reason: str = "user") -> None:
        self._check_reason(reason)
        if self._state == RECORDING:
            raise RecorderError("すでに録画中です。")
        if self._state != PAUSED:
            raise RecorderError("一時停止中ではないため再開できません。")
        with self._transaction():
            self._do_resume(self._stamp(), reason)
        self.log(f"再開（理由: {reason}）")

    # -- comments --------------------------------------------------------------

    def begin_comment(self) -> int:
        """Fix t0, take the anchor image, auto-pause, and reserve the comment seq.

        Order (all at the same t0):
          1. anchor screenshot (never deduplicated), anchor_for_seq = comment seq
          2. pause (reason "comment") if we were recording
          3. reserve the comment seq (the event is written on save/cancel)
        If the anchor cannot be captured (one retry), RecorderError is raised
        and nothing at all is recorded. Returns the reserved comment seq.
        """
        if self._state == COMMENT_OPEN:
            raise RecorderError("すでにコメント入力中です。")
        if self._state not in (RECORDING, PAUSED):
            raise RecorderError("コメントは録画中または一時停止中にだけ追加できます。")

        was_recording = self._state == RECORDING
        t0 = self._stamp()

        status, grab = self._grab(dedupe=False)
        if status != _READY:
            self.log("アンカー画像の撮影に失敗したため、1回だけ再試行します。", "WARNING")
            status, grab = self._grab(dedupe=False)
        if status != _READY or grab is None:
            self.log("!!!!! 警告: アンカー画像を撮影できなかったため、コメントを開始しませんでした。"
                     "何も記録していません。 !!!!!", "WARNING")
            raise RecorderError("画面を撮影できなかったため、コメントを開始できませんでした。\n"
                                "画面収録の許可やディスクの空き容量を確認してください。")

        with self._transaction() as created:
            anchor_seq = self._next_seq
            comment_seq = anchor_seq + (2 if was_recording else 1)
            self._add_screenshot(t0, grab, created, anchor_for_seq=comment_seq)
            if was_recording:
                self._do_pause(t0, "comment")
            reserved = self._next_seq
            self._next_seq += 1
            assert reserved == comment_seq
            self._comment_serial += 1
            self._pending_comment = {
                "seq": comment_seq,
                "t0": t0,
                "anchor_seq": anchor_seq,
                "serial": self._comment_serial,
                "was_recording": was_recording,
            }
            self._state = COMMENT_OPEN
        if was_recording:
            self.log("一時停止（理由: comment）")
        self.log(f"コメント開始（seq {comment_seq}、アンカー seq {anchor_seq}）")
        return comment_seq

    def _require_comment(self) -> dict:
        if self._state != COMMENT_OPEN or self._pending_comment is None:
            raise RecorderError("入力中のコメントがありません。")
        return self._pending_comment

    def _close_comment(self, pending: dict, when: datetime) -> None:
        """Inside a transaction: leave comment_open, resuming if we paused for it."""
        self._pending_comment = None
        self._state = PAUSED
        if pending["was_recording"]:
            self._do_resume(when, "comment")

    def save_comment(self, text: str, step: Optional[dict] = None) -> dict:
        pending = self._require_comment()
        if text is None or not str(text).strip():
            raise RecorderError("コメント本文が空です。記録しない場合は「取消」を使ってください。")
        text = str(text)

        t0: datetime = pending["t0"]
        saved = self._stamp()
        fname = f"c{pending['serial']:04d}_{t0:%H%M%S}.txt"

        event: dict[str, Any] = {
            "seq": pending["seq"],
            "type": "comment",
            "timestamp": format_timestamp(t0),
            "saved_at": format_timestamp(saved),
            "text": text,
            "file": f"comments/{fname}",
        }
        if pending["anchor_seq"] is not None:
            event["anchor_seq"] = pending["anchor_seq"]
        step_obj = _normalize_step(step)
        if step_obj is not None:
            event["step"] = step_obj

        with self._transaction() as created:
            path = self._comments_dir / fname
            created.append(path)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
                if not text.endswith("\n"):
                    fh.write("\n")
            self._insert_reserved_event(event, t0)
            self._comments_saved += 1
            self._close_comment(pending, saved)
        self.log(f"コメント保存（seq {pending['seq']}、{fname}）")
        if pending["was_recording"]:
            self.log("再開（理由: comment）")
        return event

    def cancel_comment(self) -> dict:
        pending = self._require_comment()
        t0: datetime = pending["t0"]
        when = self._stamp()
        event: dict[str, Any] = {
            "seq": pending["seq"],
            "type": "comment",
            "timestamp": format_timestamp(t0),
            "cancelled": True,
        }
        if pending["anchor_seq"] is not None:
            event["anchor_seq"] = pending["anchor_seq"]
        with self._transaction():
            self._insert_reserved_event(event, t0)
            self._comments_cancelled += 1
            self._close_comment(pending, when)
        self.log(f"コメント取消（seq {pending['seq']}）")
        if pending["was_recording"]:
            self.log("再開（理由: comment）")
        return event

    # -- stop / abort / debrief -----------------------------------------------

    def stop(self, debrief: Optional[dict] = None, at: Optional[datetime] = None) -> Path:
        """Finish the session at ``at`` (default: now). Returns the session folder.

        ended_at and the paused-time settlement use ``at``. If writing fails,
        nothing changes and stop() can simply be called again.
        """
        if self._state == COMMENT_OPEN:
            raise RecorderError("コメント入力中は終了できません。先に保存または取消してください。")
        if self._state == FINISHED:
            raise RecorderError("このセッションはすでに終了しています。")
        if self._state not in (RECORDING, PAUSED):
            raise RecorderError("録画を開始していないため終了できません。")
        assert self.manifest is not None and self.session_dir is not None

        ended = self._stamp(at)
        with self._transaction():
            if self._state == PAUSED and self._pause_started is not None:
                self._paused_total += max(0.0, (ended - self._pause_started).total_seconds())
            self._pause_started = None
            self._pause_reason = None
            self._ended_at = ended
            if self._last_ts is None or ended > self._last_ts:
                self._last_ts = ended
            self.manifest["status"] = "complete"
            self.manifest["ended_at"] = format_timestamp(ended)
            self.manifest["stats"] = {
                "screenshots": self._kept,
                "comments": self._comments_saved,
                "cancelled_comments": self._comments_cancelled,
                "redacted": len(self.manifest.get("redactions", [])),
                "paused_sec": round(self._paused_total, 1),
            }
            if debrief is not None:
                self.manifest["debrief"] = dict(debrief)
            self._state = FINISHED

        _remove_quiet(self._tmp_capture)
        if self._skipped_pending:
            self.log(f"終了時点で未記録の同一画像スキップ: {self._skipped_pending} 枚")
        self.log(f"セッション終了: 画像 {self._kept} 枚、コメント {self._comments_saved} 件、"
                 f"取消 {self._comments_cancelled} 件、一時停止 {round(self._paused_total, 1)} 秒")
        return self.session_dir

    def set_debrief(self, debrief: dict) -> None:
        """Write the debrief answers into a finished session's manifest.

        Reads the manifest from disk first so that changes made after stop()
        (e.g. redactions) are preserved.
        """
        if self._state != FINISHED or self._aborted:
            raise RecorderError("正常に終了したセッションにだけ振り返りを書き込めます。")
        assert self.session_dir is not None
        current = _load_manifest(self.session_dir)
        current["debrief"] = dict(debrief)
        try:
            _write_json_atomic(self.session_dir / "manifest.json", current)
        except OSError as exc:
            self.log(f"振り返りの書き込みに失敗: {exc}", "ERROR")
            raise RecorderError(f"振り返りを書き込めませんでした: {exc}") from exc
        self.manifest = current
        self.log("振り返りを記録しました。")

    def abort(self, reason: str) -> None:
        """Give up the session without completing it.

        The manifest on disk is left as is (status "incomplete", ended_at null);
        nothing is written except recorder.log, so this works even when the
        manifest can no longer be written.
        """
        if self._state == IDLE:
            raise RecorderError("録画を開始していないため中止できません。")
        if self._state == FINISHED:
            raise RecorderError("このセッションはすでに終了しています。")
        self._state = FINISHED
        self._aborted = True
        self._pending_comment = None
        self._pause_started = None
        self._pause_reason = None
        self._ended_at = self._now()  # display only; not written to the manifest
        _remove_quiet(self._tmp_capture)
        self.log(f"録画を中止しました（manifest は incomplete のまま）: {reason}", "ERROR")


# ---------------------------------------------------------------------------
# Post-session operations
# ---------------------------------------------------------------------------

def _load_manifest(session_dir: Path) -> dict:
    mpath = Path(session_dir) / "manifest.json"
    if not mpath.is_file():
        raise RecorderError(f"manifest.json が見つかりません: {mpath}")
    try:
        with open(mpath, encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, ValueError) as exc:
        raise RecorderError(f"manifest.json を読めませんでした: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise RecorderError(f"このフォルダは {APP_DISPLAY_NAME} のセッションではありません。")
    return manifest


def list_screenshots(session_dir) -> list[dict]:
    """Screenshot events whose image is still present and not redacted."""
    session_dir = Path(os.path.expanduser(str(session_dir)))
    manifest = _load_manifest(session_dir)
    redacted = {r.get("seq") for r in manifest.get("redactions", [])}
    out = []
    for event in manifest.get("events", []):
        if event.get("type") != "screenshot" or event.get("seq") in redacted:
            continue
        if (session_dir / event.get("file", "")).is_file():
            out.append(event)
    return out


def _delete_redacted_image(session_dir: Path, image: Path, rel: str, now: datetime) -> None:
    """Second phase of a redaction. Failure does not undo the recorded redaction."""
    log = session_dir / "recorder.log"
    if not image.exists():
        _append_log(log, f"除外対象の画像はすでにありません（記録のみ）: {rel}", "INFO", now)
        return
    try:
        image.unlink()
    except OSError as exc:
        _append_log(log, f"除外は記録済みですが画像を削除できませんでした: {rel}: {exc}"
                         "（手動で削除してください）", "WARNING", now)


def apply_redaction(session_dir, seq: int, reason: Optional[str],
                    now_fn: Optional[Callable[[], datetime]] = None) -> dict:
    """Exclude one screenshot of a finished session.

    Two phases: (1) record the redaction in manifest.json (atomic replace),
    (2) delete the image. Once phase 1 succeeds the redaction is complete even
    if phase 2 fails or the image is already gone. Calling again for a seq that
    is already recorded succeeds and only retries the deletion.
    """
    session_dir = Path(os.path.expanduser(str(session_dir)))
    manifest = _load_manifest(session_dir)
    if manifest.get("status") != "complete":
        raise RecorderError("終了していないセッションには除外を適用できません。")

    event = next((e for e in manifest.get("events", [])
                  if e.get("seq") == seq and e.get("type") == "screenshot"), None)
    if event is None or not event.get("file"):
        raise RecorderError(f"seq {seq} の画像イベントが見つかりません。")
    rel = event["file"]
    image = (session_dir / rel).resolve()
    if session_dir.resolve() not in image.parents:
        raise RecorderError("画像のパスがセッションフォルダの外を指しています。")

    now = _to_jst((now_fn or now_jst)())
    redactions = list(manifest.get("redactions") or [])
    existing = next((r for r in redactions if r.get("seq") == seq), None)
    if existing is not None:
        _delete_redacted_image(session_dir, image, rel, now)
        return existing

    reason_text = reason.strip() if isinstance(reason, str) else ""
    redaction = {
        "file": rel,
        "seq": seq,
        "redacted_at": format_timestamp(now),
        "reason": reason_text or None,
    }
    updated = dict(manifest)
    updated["redactions"] = redactions + [redaction]
    stats = dict(updated.get("stats") or {})
    stats["redacted"] = len(updated["redactions"])
    updated["stats"] = stats

    debrief = updated.get("debrief")
    if isinstance(debrief, dict):
        current = debrief.get("removed_images_reason") or ""
        name = Path(rel).name
        already = name in current or (reason_text and reason_text in current)
        if not already:
            line = f"{name}: {reason_text or NO_REASON_TEXT}"
            new_debrief = dict(debrief)
            new_debrief["removed_images_reason"] = f"{current}\n{line}" if current.strip() else line
            updated["debrief"] = new_debrief

    try:
        _write_json_atomic(session_dir / "manifest.json", updated)
    except OSError as exc:
        raise RecorderError(f"除外を記録できませんでした（画像は削除していません）: {exc}") from exc

    _append_log(session_dir / "recorder.log",
                f"画像を除外: seq {seq} {rel}（理由: {reason_text or NO_REASON_TEXT}）", "INFO", now)
    _delete_redacted_image(session_dir, image, rel, now)
    return redaction
