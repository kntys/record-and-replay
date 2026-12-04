#!/usr/bin/env python3
"""Record & Replay — small always-on-top window (tkinter, standard library only).

Records what you do on screen while you demonstrate a task, plus comments you
add along the way. All data goes to ~/record-sessions/<session>/ (see engine.py).
macOS integration: screencapture / sips / osascript / open / Carbon (ctypes).
"""

from __future__ import annotations

import json
import os
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import zlib
from pathlib import Path
from tkinter import messagebox, simpledialog
from typing import NamedTuple, Optional

import engine
from engine import Recorder, RecorderError

APP_TITLE = engine.APP_DISPLAY_NAME
HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "recorder_state.json"

SCREENCAPTURE = "/usr/sbin/screencapture"
SIPS = "/usr/bin/sips"
OSASCRIPT = "/usr/bin/osascript"
OPEN = "/usr/bin/open"
CARBON = "/System/Library/Frameworks/Carbon.framework/Carbon"

DISPLAY_ID = 1                 # main display
CONTROL_DIR = Path(engine.DEFAULT_ROOT).expanduser() / ".control"
CONTROL_POLL_MS = 500          # .control/ の監視間隔（MCP サーバーからの制御）
HEARTBEAT_MIN_INTERVAL_SEC = 2.0   # heartbeat.json の最小書き込み間隔（状態変化時は即時）
HIDE_DELAY_SEC = 0.15
MAX_LONG_EDGE_PX = 2560
FAIL_WARN_THRESHOLD = 3
STATUS_REFRESH_MS = 500
UNIFORM_VARIANCE_MAX = 4.0     # luminance variance below this = "almost uniform"
THUMB_EDGE_PX = 240
APPKIT = "/System/Library/Frameworks/AppKit.framework/AppKit"
LIBOBJC = "/usr/lib/libobjc.A.dylib"
# Change fingerprint: the frame resampled by sips to FINGERPRINT_GRID pixels
# (native code does the averaging), each luminance quantized so that
# display-dithering noise (+-1..2 levels) does not register as a change while
# real edits (typing, dialogs, window moves) do. Compared against the last
# KEPT frame, so slow drift accumulates until it crosses a quantum.
FINGERPRINT_GRID = (16, 9)
FINGERPRINT_QUANTUM = 3

DEFAULT_DENYLIST = ["キーチェーンアクセス", "Keychain Access", "1Password", "Bitwarden", "LastPass"]

STEP_LABELS = [
    ("operation", "操作名"),
    ("inputs", "入力値"),
    ("target_file", "対象ファイル"),
    ("expected_result", "期待結果"),
    ("check_method", "確認方法"),
]
DEBRIEF_LABELS = [
    ("goal", "目的"),
    ("files", "使ったファイル"),
    ("hidden_settings", "画面に出ていない設定"),
    ("how_verified", "終わったことの確かめ方"),
    ("removed_images_reason", "除外した画像の理由"),
]
STATE_LABELS = {
    engine.IDLE: "待機中",
    engine.RECORDING: "● 録画中",
    engine.PAUSED: "Ⅱ 一時停止中",
    engine.COMMENT_OPEN: "✎ コメント入力中",
    engine.FINISHED: "■ 終了",
}
AUTO_PAUSE_LABELS = {
    "secure_input": "（パスワード入力中のため自動停止）",
    "denylist_app": "（除外アプリ表示中のため自動停止）",
}

IS_MAC = sys.platform == "darwin"
OWN_PID = os.getpid()

PERMISSION_MESSAGE = (
    "画面を正しく撮影できませんでした。録画は開始していません。\n\n"
    "システム設定 ＞ プライバシーとセキュリティ ＞ 画面収録 で、"
    "「Record & Replay」を許可してください。"
    "許可したあとは、このツールをいったん終了して起動し直してください。\n\n"
    "（作成途中の記録フォルダは「未完了」として残ります）"
)


# ---------------------------------------------------------------------------
# recorder_state.json
# ---------------------------------------------------------------------------

def load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(data: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")
    except OSError:
        pass


def write_json_atomic(path: Path, data: dict) -> None:
    """JSON を一時ファイル経由で原子的に書き出す（.control/ の受け渡し用）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# macOS helpers
# ---------------------------------------------------------------------------

class FrontApp(NamedTuple):
    name: str
    pid: int


def _run(args, timeout: float) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


_front_ctypes = None        # lazily built ctypes bridge, or False if unavailable
_front_ctypes_tried = False


def _load_front_ctypes():
    """ctypes bridge to NSWorkspace.frontmostApplication (in-process, ~0 ms).

    The osascript version of this query costs ~170-190 ms of process spawn
    per call and was being made up to twice per capture tick. Returns a
    namespace of bound senders, or None if the bridge cannot be built.
    """
    global _front_ctypes, _front_ctypes_tried
    if _front_ctypes_tried:
        return _front_ctypes or None
    _front_ctypes_tried = True
    if not IS_MAC:
        return None
    try:
        import ctypes
        ctypes.cdll.LoadLibrary(APPKIT)  # makes NSWorkspace available
        objc = ctypes.cdll.LoadLibrary(LIBOBJC)
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        send_id = ctypes.cast(objc.objc_msgSend, ctypes.CFUNCTYPE(
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p))
        send_str = ctypes.cast(objc.objc_msgSend, ctypes.CFUNCTYPE(
            ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p))
        send_int = ctypes.cast(objc.objc_msgSend, ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p))
        ws_class = objc.objc_getClass(b"NSWorkspace")
        if not ws_class:
            return None

        def sel(name: str):
            return objc.sel_registerName(name.encode())

        _front_ctypes = (send_id, send_str, send_int, ws_class, sel)
    except Exception:
        _front_ctypes = False
        return None
    return _front_ctypes


def _query_front_app_ctypes() -> Optional[FrontApp]:
    bridge = _load_front_ctypes()
    if bridge is None:
        return None
    send_id, send_str, send_int, ws_class, sel = bridge
    try:
        workspace = send_id(ws_class, sel("sharedWorkspace"))
        app = send_id(workspace, sel("frontmostApplication")) if workspace else None
        if not app:
            return None
        name_obj = send_id(app, sel("localizedName"))
        raw = send_str(name_obj, sel("UTF8String")) if name_obj else None
        name = raw.decode("utf-8", errors="replace") if raw else ""
        pid = send_int(app, sel("processIdentifier"))
        if pid <= 0:
            return None
        return FrontApp(name, pid)
    except Exception:
        return None


def _query_front_app_osascript() -> Optional[FrontApp]:
    script = ('tell application "System Events"\n'
              'set p to first application process whose frontmost is true\n'
              'return (name of p) & linefeed & (unix id of p)\n'
              'end tell')
    result = _run([OSASCRIPT, "-e", script], timeout=2)
    if result is None or result.returncode != 0:
        return None
    lines = result.stdout.strip().splitlines()
    if len(lines) < 2:
        return None
    try:
        return FrontApp(lines[0].strip(), int(lines[1].strip()))
    except ValueError:
        return None


def query_front_app() -> Optional[FrontApp]:
    """Name and pid of the frontmost application process (None if unknown).

    In-process via NSWorkspace; the osascript query is kept only as a
    fallback for when the ctypes bridge is unavailable.
    """
    front = _query_front_app_ctypes()
    if front is not None:
        return front
    return _query_front_app_osascript()


_secure_input_fn = None
_secure_input_loaded = False


def secure_input_enabled() -> Optional[bool]:
    """True/False from Carbon IsSecureEventInputEnabled, or None if unknown."""
    global _secure_input_fn, _secure_input_loaded
    if not IS_MAC:
        return None
    if not _secure_input_loaded:
        _secure_input_loaded = True
        try:
            import ctypes
            lib = ctypes.cdll.LoadLibrary(CARBON)
            fn = lib.IsSecureEventInputEnabled
            fn.argtypes = []
            fn.restype = ctypes.c_bool
            _secure_input_fn = fn
        except Exception:
            _secure_input_fn = None
    if _secure_input_fn is None:
        return None
    try:
        return bool(_secure_input_fn())
    except Exception:
        return None


def png_dimensions(path: str) -> Optional[tuple[int, int]]:
    """(width, height) of a PNG read in-process from its IHDR chunk.

    Replaces a `sips -g` process spawn (~15 ms) with a 24-byte file read.
    Returns None if the file is not a PNG or is truncated.
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
    except OSError:
        return None
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", head[16:24])
    if width <= 0 or height <= 0:
        return None
    return width, height


def sips_dimensions(path: str) -> Optional[tuple[int, int]]:
    """Kept name/signature; dimensions now come from png_dimensions()."""
    return png_dimensions(path)


def shrink_and_verify(path: str, max_edge: int = MAX_LONG_EDGE_PX) -> Optional[str]:
    """Downscale to max_edge (never upscale) and verify. Returns an error text or None.

    One sips spawn at most (the -Z resample); both dimension checks are
    in-process IHDR reads.
    """
    size = png_dimensions(path)
    if size is None:
        return "画像の寸法を読めませんでした"
    if max(size) <= max_edge:
        return None
    result = _run([SIPS, "-Z", str(max_edge), path], timeout=30)
    if result is None or result.returncode != 0:
        return "sips による縮小に失敗しました"
    size = png_dimensions(path)
    if size is None:
        return "縮小後の寸法を読めませんでした"
    if max(size) > max_edge:
        return f"縮小後も長辺が {max(size)}px あります（上限 {max_edge}px）"
    return None


def make_png_copy(src: str, dst: str, edge: int) -> bool:
    result = _run([SIPS, "-s", "format", "png", "-Z", str(edge), src, "--out", dst], timeout=20)
    return result is not None and result.returncode == 0 and os.path.isfile(dst)


def open_path(path) -> None:
    if not IS_MAC:
        return
    try:
        subprocess.Popen([OPEN, str(path)])
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Start-up image check (is the first image almost uniform, e.g. all black?)
# ---------------------------------------------------------------------------

CHECK_OK = "正常"
CHECK_SUSPICIOUS = "疑わしい"
CHECK_UNKNOWN = "不明"


def read_png_luminance(path: str) -> Optional[list[float]]:
    """Decode an 8-bit, non-interlaced PNG and return per-pixel luminance."""
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = depth = color = interlace = None
    palette = None
    idat = []
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, depth, color, _c, _f, interlace = struct.unpack(">IIBBBBB", body[:13])
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if width is None or depth != 8 or interlace != 0:
        return None
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if channels is None or (color == 3 and not palette):
        return None
    raw = zlib.decompress(b"".join(idat))
    bpp = channels
    stride = width * bpp
    prev = bytearray(stride)
    out: list[float] = []
    i = 0
    for _y in range(height):
        if i + 1 + stride > len(raw):
            return None
        ftype = raw[i]
        line = bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        for k in range(stride):
            a = line[k - bpp] if k >= bpp else 0
            b = prev[k]
            c = prev[k - bpp] if k >= bpp else 0
            if ftype == 0:
                break
            if ftype == 1:
                line[k] = (line[k] + a) & 0xFF
            elif ftype == 2:
                line[k] = (line[k] + b) & 0xFF
            elif ftype == 3:
                line[k] = (line[k] + ((a + b) >> 1)) & 0xFF
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[k] = (line[k] + pred) & 0xFF
            else:
                return None
        for x in range(width):
            px = line[x * bpp:(x + 1) * bpp]
            if color in (0, 4):
                lum = float(px[0])
            elif color == 3:
                idx = px[0] * 3
                if idx + 3 > len(palette):
                    return None
                r, g, b2 = palette[idx], palette[idx + 1], palette[idx + 2]
                lum = 0.299 * r + 0.587 * g + 0.114 * b2
            else:
                lum = 0.299 * px[0] + 0.587 * px[1] + 0.114 * px[2]
            out.append(lum)
        prev = line
    return out


def check_first_image(image_path) -> tuple[str, str]:
    """Return (CHECK_OK|CHECK_SUSPICIOUS|CHECK_UNKNOWN, detail). Never raises."""
    if image_path is None or not Path(image_path).is_file():
        return CHECK_UNKNOWN, "画像がありません"
    tmpdir = tempfile.mkdtemp(prefix="recordreplay-check-")
    try:
        small = os.path.join(tmpdir, "small.png")
        if not make_png_copy(str(image_path), small, 64):
            return CHECK_UNKNOWN, "縮小コピーを作れませんでした"
        values = read_png_luminance(small)
        if not values:
            return CHECK_UNKNOWN, "PNG を解析できませんでした"
        n = len(values)
        mean = sum(values) / n
        var = sum((v - mean) ** 2 for v in values) / n
        detail = f"平均輝度 {mean:.1f}、分散 {var:.2f}（{n} 画素）"
        return (CHECK_SUSPICIOUS if var < UNIFORM_VARIANCE_MAX else CHECK_OK), detail
    except Exception as exc:  # the check must never stop recording
        return CHECK_UNKNOWN, f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Change fingerprint (cheap "did the screen change?" for the engine)
# ---------------------------------------------------------------------------

def frame_fingerprint(path: str) -> Optional[tuple]:
    """Quantized grid luminance of the frame, or None if unavailable.

    sips resamples the frame to FINGERPRINT_GRID pixels in native code (one
    spawn, ~20 ms); only those ~144 pixels are decoded in-process and each
    luminance is quantized by FINGERPRINT_QUANTUM. Display dithering and
    other +-1..2 level noise stay inside one quantum, while real edits move
    a cell across quanta. Lets the engine skip unchanged frames before any
    full-size processing or disk write.
    """
    grid_x, grid_y = FINGERPRINT_GRID
    tmpdir = tempfile.mkdtemp(prefix="recordreplay-fp-")
    try:
        small = os.path.join(tmpdir, "grid.png")
        result = _run([SIPS, "-z", str(grid_y), str(grid_x), path,
                       "--out", small], timeout=20)
        if result is None or result.returncode != 0 or not os.path.isfile(small):
            return None
        if png_dimensions(small) != (grid_x, grid_y):
            return None
        values = read_png_luminance(small)
        if not values or len(values) != grid_x * grid_y:
            return None
        return tuple(int(v // FINGERPRINT_QUANTUM) for v in values)
    except Exception:
        return None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

class MacCapture:
    """capture_fn / fingerprint_fn / process_fn / app_fn for the engine.

    capture() hides our windows, reads the frontmost app (so the recorder
    itself is not recorded), captures display 1 and shows our windows again.
    It deliberately does NOT re-activate the front app afterwards: showing
    our windows never changes the front app, and the old osascript
    re-activation (plus a per-capture topmost re-assert) churned the front
    app's activation state every tick — a prime suspect for disturbing
    inline edits (e.g. artboard renaming) in the app being recorded.
    Downscaling is deferred to process(), which the engine calls only for
    frames that are actually kept.
    """

    def __init__(self, gui: "RecorderApp"):
        self.gui = gui
        self._front_name: Optional[str] = None

    def capture(self, path: str) -> bool:
        self._front_name = None
        front: Optional[FrontApp] = None
        result: Optional[subprocess.CompletedProcess] = None
        hidden = self.gui.hide_windows()
        try:
            time.sleep(HIDE_DELAY_SEC)
            front = query_front_app()
            result = _run([SCREENCAPTURE, "-x", "-D", str(DISPLAY_ID), "-t", "png", path],
                          timeout=20)
            if result is None or result.returncode != 0:
                result = _run([SCREENCAPTURE, "-x", "-t", "png", path], timeout=20)
        finally:
            self.gui.show_windows(hidden)
        if front is not None and front.pid != OWN_PID:
            self._front_name = front.name
        if result is None:
            raise RuntimeError("screencapture を実行できません")
        if result.returncode != 0:
            return False
        if png_dimensions(path) is None:
            raise RuntimeError("撮影画像の形式を確認できませんでした")
        return True

    def fingerprint(self, path: str) -> Optional[tuple]:
        # engine fingerprint_fn: cheap change check on the raw capture.
        return frame_fingerprint(path)

    def process(self, path: str) -> None:
        # engine process_fn: downscale a frame that is about to be kept.
        error = shrink_and_verify(path)
        if error:
            raise RuntimeError(error)

    def front_app(self) -> Optional[str]:
        # Called by the engine right after capture(); returns the name read
        # while our windows were hidden.
        return self._front_name


# ---------------------------------------------------------------------------
# Rust capture helper (ScreenCaptureKit, in-process)
# ---------------------------------------------------------------------------

HELPER_NAME = "rr-capture"
# RR_CAPTURE=legacy pins the recorder to the screencapture path (escape
# hatch / A-B benchmarking). GUI launches normally never set it.
HELPER_ENV_FORCE_LEGACY = "RR_CAPTURE"


def _make_tiny_png() -> bytes:
    """A valid 1x1 transparent PNG, built in-process (no magic constants)."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    raw = b"\x00\x00\x00\x00\x00"  # filter byte + one RGBA pixel
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# Written by RustCapture.capture() to satisfy the engine's "capture_fn must
# leave a non-empty file" contract; process() replaces it with the real
# rendered frame whenever the frame is kept, and the engine deletes it when
# the frame is skipped. It is never a kept screenshot itself.
PLACEHOLDER_PNG = _make_tiny_png()


def _find_helper() -> Optional[Path]:
    candidates = [
        HERE / "Record & Replay.app" / "Contents" / "Helpers" / HELPER_NAME,
        HERE / HELPER_NAME,
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


class RustCapture:
    """capture_fn / fingerprint_fn / process_fn / app_fn backed by rr-capture.

    rr-capture is a small resident Rust process that captures through
    ScreenCaptureKit in-process, so a tick spawns no subprocess at all:
    capture() stashes the frame inside the helper and computes the change
    fingerprint there (from the pre-encode pixels), and only frames the
    engine decides to keep are rendered to disk, by process(). The helper
    lives inside the .app bundle, so it inherits the bundle's
    screen-recording grant through the process tree.

    If the helper is missing, dies, or a capture fails inside it, that grab
    falls back to MacCapture (the screencapture path), so recording keeps
    working exactly as before on any machine.
    """

    def __init__(self, gui: "RecorderApp"):
        self.gui = gui
        self.legacy = MacCapture(gui)
        self._front_name: Optional[str] = None
        self._pending: Optional[str] = None   # "rust" | "legacy" | None
        self._fingerprint: Optional[tuple] = None
        self.last_timings: dict = {}
        self._proc: Optional[subprocess.Popen] = None
        self._rbuf = bytearray()
        if os.environ.get(HELPER_ENV_FORCE_LEGACY) == "legacy":
            self._helper_path: Optional[Path] = None
        else:
            self._helper_path = _find_helper()

    # -- helper process plumbing ----------------------------------------------

    def _ensure_helper(self) -> bool:
        if self._proc is not None:
            if self._proc.poll() is None:
                return True
            self._proc = None
            self._rbuf.clear()
        if self._helper_path is None:
            return False
        try:
            self._proc = subprocess.Popen(
                [str(self._helper_path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
            resp = self._request({"cmd": "ping"}, timeout=5.0)
        except Exception:
            self._kill_helper()
            return False
        if not resp or not resp.get("ok"):
            self._kill_helper()
            return False
        return True

    def _kill_helper(self) -> None:
        proc, self._proc = self._proc, None
        self._rbuf.clear()
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass

    def _request(self, obj: dict, timeout: float) -> Optional[dict]:
        """One JSON line out, one JSON line back (unbuffered, with timeout)."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            return None
        try:
            proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
            proc.stdin.flush()
        except (OSError, ValueError):
            return None
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            nl = self._rbuf.find(b"\n")
            if nl >= 0:
                line = bytes(self._rbuf[:nl])
                del self._rbuf[:nl + 1]
                try:
                    data = json.loads(line.decode("utf-8"))
                except ValueError:
                    return None
                return data if isinstance(data, dict) else None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                return None
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                return None
            if not chunk:
                return None
            self._rbuf += chunk

    def helper_stats(self) -> Optional[dict]:
        """The helper's self-reported counters (captures, CPU), or None."""
        if self._proc is None or self._proc.poll() is not None:
            return None
        resp = self._request({"cmd": "stats"}, timeout=5.0)
        return resp if resp and resp.get("ok") else None

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._request({"cmd": "quit"}, timeout=2.0)
        self._kill_helper()

    # -- engine hooks -----------------------------------------------------------

    def capture(self, path: str) -> bool:
        self._front_name = None
        self._pending = None
        self._fingerprint = None
        if self._ensure_helper():
            front: Optional[FrontApp] = None
            resp: Optional[dict] = None
            hidden = self.gui.hide_windows()
            try:
                time.sleep(HIDE_DELAY_SEC)
                front = query_front_app()
                resp = self._request({"cmd": "capture"}, timeout=25.0)
            finally:
                self.gui.show_windows(hidden)
            if front is not None and front.pid != OWN_PID:
                self._front_name = front.name
            if resp is not None and resp.get("ok"):
                self._pending = "rust"
                fp = resp.get("fingerprint")
                if isinstance(fp, list):
                    self._fingerprint = tuple(fp)
                self.last_timings = {
                    "capture_ms": resp.get("capture_ms"),
                    "fingerprint_ms": resp.get("fingerprint_ms"),
                }
                with open(path, "wb") as fh:
                    fh.write(PLACEHOLDER_PNG)
                return True
            # Helper failed mid-grab: drop it and use the legacy path below.
            self._kill_helper()
        ok = self.legacy.capture(path)
        self._front_name = self.legacy._front_name
        self._pending = "legacy"
        return ok

    def fingerprint(self, path: str) -> Optional[tuple]:
        # engine fingerprint_fn: for Rust grabs the fingerprint was computed
        # in the helper from the raw pixels, before any encode.
        if self._pending == "rust":
            return self._fingerprint
        return self.legacy.fingerprint(path)

    def process(self, path: str) -> None:
        # engine process_fn: render the stashed frame at the stored size.
        if self._pending == "rust":
            resp = self._request(
                {"cmd": "render", "path": path, "max_edge": MAX_LONG_EDGE_PX},
                timeout=30.0)
            if resp is None or not resp.get("ok"):
                detail = (resp or {}).get("error", "応答なし")
                raise RuntimeError(
                    f"Rust ヘルパーで画像を書き出せませんでした: {detail}")
            self.last_timings["render_ms"] = resp.get("render_ms")
            return
        self.legacy.process(path)

    def front_app(self) -> Optional[str]:
        return self._front_name


# ---------------------------------------------------------------------------
# Dialogs
# ---------------------------------------------------------------------------

def _place_near(win: tk.Toplevel, anchor: tk.Misc, dy: int = 30) -> None:
    try:
        x = anchor.winfo_rootx()
        y = anchor.winfo_rooty() + anchor.winfo_height() + dy
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
    except tk.TclError:
        pass


def _bind_command_return(widget: tk.Misc, handler) -> None:
    for sequence in ("<Command-Return>", "<Command-KP_Enter>"):
        try:
            widget.bind(sequence, handler)
        except tk.TclError:
            pass  # "Command" modifier exists only on macOS


def _focus(win: tk.Toplevel, widget: tk.Misc) -> None:
    win.lift()
    try:
        win.focus_force()
    except tk.TclError:
        pass
    widget.focus_set()


class CommentDialog:
    def __init__(self, app: "RecorderApp", seq: int):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title(f"コメント（#{seq}）")
        self.win.attributes("-topmost", True)
        self.win.protocol("WM_DELETE_WINDOW", self.on_close)

        tk.Label(self.win, text="いま何をしているか、なぜそうするかを書いてください。",
                 anchor="w").pack(fill="x", padx=10, pady=(10, 4))
        self.text = tk.Text(self.win, width=56, height=7, wrap="word", undo=True)
        self.text.pack(fill="both", expand=True, padx=10)

        self.show_details = tk.BooleanVar(value=False)
        tk.Checkbutton(self.win, text="詳細を入力する", variable=self.show_details,
                       command=self._toggle_details).pack(anchor="w", padx=10, pady=(6, 0))
        holder = tk.Frame(self.win)
        holder.pack(fill="x", padx=10)
        self.details = tk.LabelFrame(holder, text="詳細（任意）")
        self.entries: dict[str, tk.Entry] = {}
        for row, (key, label) in enumerate(STEP_LABELS):
            tk.Label(self.details, text=label, anchor="e").grid(row=row, column=0, sticky="e",
                                                              padx=(6, 4), pady=2)
            entry = tk.Entry(self.details, width=44)
            entry.grid(row=row, column=1, sticky="we", padx=(0, 6), pady=2)
            self.entries[key] = entry
        self.details.columnconfigure(1, weight=1)

        buttons = tk.Frame(self.win)
        buttons.pack(fill="x", padx=10, pady=10)
        tk.Label(buttons, text="⌘Return で保存" if IS_MAC else "", fg="gray").pack(side="left")
        tk.Button(buttons, text="保存", width=8, command=self.on_save).pack(side="right")
        tk.Button(buttons, text="取消", width=8, command=self.on_cancel).pack(side="right",
                                                                           padx=(0, 6))

        # Only Command-Return is bound; Return keeps inserting a newline.
        _bind_command_return(self.text, self._on_save_key)
        _bind_command_return(self.win, self._on_save_key)

        _place_near(self.win, app.root)
        _focus(self.win, self.text)

    def _toggle_details(self) -> None:
        if self.show_details.get():
            self.details.pack(fill="x", pady=(4, 0))
            self.entries["operation"].focus_set()
        else:
            self.details.pack_forget()

    def _on_save_key(self, _event=None):
        self.on_save()
        return "break"

    def on_save(self) -> None:
        text = self.text.get("1.0", "end-1c")
        step = {key: entry.get() for key, entry in self.entries.items()}
        try:
            self.app.rec.save_comment(text, step)
        except RecorderError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self.win)
            return
        self._close()

    def on_cancel(self) -> None:
        try:
            self.app.rec.cancel_comment()
        except RecorderError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self.win)
            return
        self._close()

    def on_close(self) -> None:
        if self.text.get("1.0", "end-1c").strip():
            if not messagebox.askyesno(APP_TITLE, "入力した内容を破棄して、このコメントを取消しますか？",
                                       parent=self.win):
                return
        self.on_cancel()

    def _close(self) -> None:
        self.win.destroy()
        self.app.comment_dialog = None
        self.app.update_buttons()


class DebriefDialog:
    """Shown after the session has already been stopped; answers go to set_debrief()."""

    def __init__(self, app: "RecorderApp", session_dir: Path):
        self.app = app
        self.session_dir = session_dir
        self.win = tk.Toplevel(app.root)
        self.win.title("終了後のふりかえり")
        self.win.attributes("-topmost", True)
        self.win.protocol("WM_DELETE_WINDOW", self.on_skip)

        tk.Label(self.win, justify="left", anchor="w",
                 text="録画は終了しました。画面だけでは伝わらないことを書き残してください（すべて任意）。\n"
                      "例：資料を作る／ファイルを整理する などの目的、使ったファイル名 など"
                 ).pack(fill="x", padx=10, pady=(10, 6))
        form = tk.Frame(self.win)
        form.pack(fill="x", padx=10)
        self.entries: dict[str, tk.Entry] = {}
        for row, (key, label) in enumerate(DEBRIEF_LABELS):
            tk.Label(form, text=label, anchor="e").grid(row=row, column=0, sticky="e",
                                                      padx=(0, 4), pady=2)
            entry = tk.Entry(form, width=48)
            entry.grid(row=row, column=1, sticky="we", pady=2)
            self.entries[key] = entry
        form.columnconfigure(1, weight=1)

        buttons = tk.Frame(self.win)
        buttons.pack(fill="x", padx=10, pady=10)
        tk.Button(buttons, text="保存", width=8, command=self.on_save).pack(side="right")
        tk.Button(buttons, text="スキップ", width=8, command=self.on_skip).pack(side="right",
                                                                            padx=(0, 6))

        _place_near(self.win, app.root)
        _focus(self.win, self.entries["goal"])

    def on_save(self) -> None:
        answers = {key: entry.get().strip() for key, entry in self.entries.items()}
        if any(answers.values()):
            try:
                self.app.rec.set_debrief(answers)
            except RecorderError as exc:
                messagebox.showerror(APP_TITLE, str(exc), parent=self.win)
                return
        self._close()

    def on_skip(self) -> None:
        self._close()

    def _close(self) -> None:
        self.win.destroy()
        self.app.debrief_dialog = None
        self.app.update_buttons()
        open_path(self.session_dir)


class ReviewWindow:
    def __init__(self, app: "RecorderApp", session_dir: Path):
        self.app = app
        self.session_dir = session_dir
        self.items: list[dict] = []
        self.thumb_dir = tempfile.mkdtemp(prefix="recordreplay-thumbs-")
        self.thumb_cache: dict[int, Optional[str]] = {}
        self._photo = None

        self.win = tk.Toplevel(app.root)
        self.win.title(f"見直し — {session_dir.name}")
        self.win.protocol("WM_DELETE_WINDOW", self.close)

        tk.Label(self.win, anchor="w", justify="left",
                 text="残したくない画像を選んで「この画像を除外」を押してください。\n"
                      "除外は manifest.json に記録され、そのあと画像が削除されます。"
                 ).pack(fill="x", padx=10, pady=(10, 4))

        body = tk.Frame(self.win)
        body.pack(fill="both", expand=True, padx=10)
        left = tk.Frame(body)
        left.pack(side="left", fill="both", expand=True)
        self.listbox = tk.Listbox(left, width=48, height=18, activestyle="dotbox",
                                  exportselection=False)
        scroll = tk.Scrollbar(left, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scroll.set)
        self.listbox.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._show_thumbnail())
        self.listbox.bind("<Double-Button-1>", lambda _e: self.on_open())

        box = tk.Frame(body, width=THUMB_EDGE_PX + 20, height=THUMB_EDGE_PX + 20,
                       relief="groove", borderwidth=1)
        box.pack(side="left", padx=(10, 0), anchor="n")
        box.pack_propagate(False)
        self.thumb_label = tk.Label(box, text="画像を選ぶと\nここに表示します", fg="gray",
                                    wraplength=THUMB_EDGE_PX)
        self.thumb_label.pack(expand=True)

        self.info_var = tk.StringVar()
        tk.Label(self.win, textvariable=self.info_var, anchor="w", fg="gray").pack(
            fill="x", padx=10, pady=(4, 0))

        buttons = tk.Frame(self.win)
        buttons.pack(fill="x", padx=10, pady=10)
        tk.Button(buttons, text="画像を開く", command=self.on_open).pack(side="left")
        tk.Button(buttons, text="この画像を除外", command=self.on_redact).pack(side="left",
                                                                         padx=6)
        tk.Button(buttons, text="閉じる", command=self.close).pack(side="right")

        self.refresh()

    def refresh(self) -> None:
        try:
            self.items = engine.list_screenshots(self.session_dir)
        except RecorderError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self.win)
            self.items = []
        self.listbox.delete(0, "end")
        for event in self.items:
            name = Path(event["file"]).name
            app = f"  [{event['app']}]" if event.get("app") else ""
            mark = "  ★コメント位置" if "anchor_for_seq" in event else ""
            self.listbox.insert("end", f"#{event['seq']:>4}  {name}{app}{mark}")
        self.info_var.set(f"画像 {len(self.items)} 枚")
        self._show_thumbnail()

    def _current(self) -> Optional[dict]:
        selection = self.listbox.curselection()
        if not selection or selection[0] >= len(self.items):
            return None
        return self.items[selection[0]]

    def _thumbnail_path(self, event: dict) -> Optional[str]:
        seq = event["seq"]
        if seq not in self.thumb_cache:
            dst = os.path.join(self.thumb_dir, f"{seq}.png")
            ok = make_png_copy(str(self.session_dir / event["file"]), dst, THUMB_EDGE_PX)
            self.thumb_cache[seq] = dst if ok else None
        return self.thumb_cache[seq]

    def _show_thumbnail(self) -> None:
        event = self._current()
        if event is None:
            self._photo = None
            self.thumb_label.configure(image="", text="画像を選ぶと\nここに表示します")
            return
        name = Path(event["file"]).name
        path = self._thumbnail_path(event)
        photo = None
        if path:
            try:
                photo = tk.PhotoImage(file=path)
            except tk.TclError:
                photo = None
        if photo is None:
            self._photo = None
            self.thumb_label.configure(image="", text=f"{name}\n（サムネイルを表示できません）")
        else:
            self._photo = photo
            self.thumb_label.configure(image=photo, text="")

    def _selected(self) -> Optional[dict]:
        event = self._current()
        if event is None:
            messagebox.showinfo(APP_TITLE, "一覧から画像を選んでください。", parent=self.win)
        return event

    def on_open(self) -> None:
        event = self._selected()
        if event:
            open_path(self.session_dir / event["file"])

    def on_redact(self) -> None:
        event = self._selected()
        if not event:
            return
        reason = simpledialog.askstring(
            APP_TITLE, f"{Path(event['file']).name} を除外します。\n理由（空欄可）：",
            parent=self.win)
        if reason is None:
            return
        try:
            engine.apply_redaction(self.session_dir, event["seq"], reason)
        except RecorderError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self.win)
            return
        cached = self.thumb_cache.pop(event["seq"], None)
        if cached:
            try:
                os.remove(cached)
            except OSError:
                pass
        index = self.listbox.curselection()[0]
        self.refresh()
        if self.items:
            index = min(index, len(self.items) - 1)
            self.listbox.selection_set(index)
            self.listbox.see(index)
            self._show_thumbnail()
        self.info_var.set(f"除外しました：{Path(event['file']).name}（残り {len(self.items)} 枚）")

    def close(self) -> None:
        self._photo = None
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        shutil.rmtree(self.thumb_dir, ignore_errors=True)
        self.app.review_window = None


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class RecorderApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)
        self.root.minsize(320, 96)

        self.state_data = load_state()
        self.rec: Optional[Recorder] = None
        self.last_session_dir: Optional[Path] = None
        self.capture = RustCapture(self)
        self.comment_dialog: Optional[CommentDialog] = None
        self.debrief_dialog: Optional[DebriefDialog] = None
        self.review_window: Optional[ReviewWindow] = None
        self._tick_job = None
        self._save_pos_job = None
        self._capturing = False
        self._tick_error: Optional[str] = None
        self._control_busy = False
        self._heartbeat_key = None
        self._heartbeat_written = 0.0

        self._build()
        self._restore_position()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<Configure>", self._on_configure)
        self.update_buttons()
        self._refresh_status()
        self.root.after(CONTROL_POLL_MS, self._poll_control)

    # -- layout ----------------------------------------------------------------

    def _build(self) -> None:
        self.status_var = tk.StringVar(value=STATE_LABELS[engine.IDLE])
        self.status_label = tk.Label(self.root, textvariable=self.status_var, anchor="w",
                                     justify="left")
        self.status_label.pack(fill="x", padx=8, pady=(8, 4))
        self._default_fg = self.status_label.cget("fg")

        row = tk.Frame(self.root)
        row.pack(fill="x", padx=8, pady=(0, 8))
        self.btn_start = tk.Button(row, text="開始", command=self.on_start)
        self.btn_pause = tk.Button(row, text="一時停止", command=self.on_pause)
        self.btn_comment = tk.Button(row, text="コメント追加", command=self.on_comment)
        self.btn_stop = tk.Button(row, text="終了", command=self.on_stop)
        self.btn_review = tk.Button(row, text="見直し", command=self.on_review)
        for col, button in enumerate((self.btn_start, self.btn_pause, self.btn_comment,
                                      self.btn_stop, self.btn_review)):
            button.grid(row=0, column=col, sticky="we", padx=2)
            row.columnconfigure(col, weight=1)
        self.btn_review.grid_remove()  # shown only after a session has been stopped

    # -- settings / window position ---------------------------------------------

    def denylist(self) -> set[str]:
        apps = self.state_data.get("denylist_apps")
        if not isinstance(apps, list) or not all(isinstance(a, str) for a in apps):
            apps = DEFAULT_DENYLIST
        return {a.strip().casefold() for a in apps if a.strip()}

    def _restore_position(self) -> None:
        try:
            x, y = int(self.state_data["x"]), int(self.state_data["y"])
        except (KeyError, TypeError, ValueError):
            return
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x = min(max(0, x), max(0, sw - 100))
        y = min(max(0, y), max(0, sh - 60))
        self.root.geometry(f"+{x}+{y}")

    def _on_configure(self, event) -> None:
        if event.widget is not self.root or self._capturing:
            return
        if self._save_pos_job is not None:
            self.root.after_cancel(self._save_pos_job)
        self._save_pos_job = self.root.after(600, self._save_position)

    def _save_position(self) -> None:
        self._save_pos_job = None
        try:
            if self.root.state() != "normal":
                return
            self.state_data["x"] = self.root.winfo_x()
            self.state_data["y"] = self.root.winfo_y()
        except tk.TclError:
            return
        # Keep the denylist editable in the same file.
        self.state_data.setdefault("denylist_apps", list(DEFAULT_DENYLIST))
        save_state(self.state_data)

    # -- hide / show around a capture ------------------------------------------

    def _all_windows(self) -> list:
        windows = [self.root]
        for child in self.root.winfo_children():
            if isinstance(child, tk.Toplevel):
                windows.append(child)
        return windows

    # Our windows are made invisible for a capture by dropping their alpha to
    # 0, NOT by withdraw/deiconify. On macOS (Tk Aqua) `wm deiconify` orders
    # the window front and makes it the key window, which activates this app
    # and takes keyboard focus away from the app being recorded — once per
    # capture tick, so typing in the recorded app kept being interrupted.
    # An alpha change only touches the window's opacity: no ordering, no key
    # window, no app activation. The window also stays mapped, so the
    # always-on-top panel (timer, stop button) remains usable between grabs.

    def hide_windows(self) -> list:
        """Make our visible windows transparent. Returns [(win, prev_alpha|None)].

        prev_alpha None means the window had to be withdrawn instead (the
        -alpha attribute was rejected); show_windows undoes each the same way.
        """
        self._capturing = True
        hidden = []
        for win in self._all_windows():
            try:
                if not win.winfo_exists() or win.state() == "withdrawn":
                    continue
            except tk.TclError:
                continue
            try:
                prev = float(win.attributes("-alpha"))
                win.attributes("-alpha", 0.0)
                hidden.append((win, prev))
            except (tk.TclError, ValueError):
                try:
                    win.withdraw()
                    hidden.append((win, None))
                except tk.TclError:
                    pass
        try:
            self.root.update_idletasks()
        except tk.TclError:
            pass
        return hidden

    def show_windows(self, hidden: list) -> None:
        # Only restore opacity. Nothing here may lift, focus or deiconify a
        # window that was hidden via alpha (see the note above hide_windows).
        # The -topmost attribute is untouched, so it is not re-asserted
        # either: re-asserting it on every capture churned the window
        # ordering every tick.
        for win, prev in hidden:
            try:
                if not win.winfo_exists():
                    continue
                if prev is None:
                    win.deiconify()
                else:
                    win.attributes("-alpha", prev)
            except tk.TclError:
                pass
        try:
            self.root.update_idletasks()
        except tk.TclError:
            pass
        self._capturing = False

    # -- state display ----------------------------------------------------------

    def _active(self) -> bool:
        return self.rec is not None and self.rec.state in (
            engine.RECORDING, engine.PAUSED, engine.COMMENT_OPEN)

    def update_buttons(self) -> None:
        state = self.rec.state if self.rec else engine.IDLE
        busy = self.comment_dialog is not None or self.debrief_dialog is not None

        def set_state(button, enabled):
            button.configure(state="normal" if enabled else "disabled")

        set_state(self.btn_start, state in (engine.IDLE, engine.FINISHED) and not busy)
        set_state(self.btn_pause, state in (engine.RECORDING, engine.PAUSED) and not busy)
        set_state(self.btn_comment, state in (engine.RECORDING, engine.PAUSED) and not busy)
        set_state(self.btn_stop, state in (engine.RECORDING, engine.PAUSED) and not busy)
        self.btn_pause.configure(text="再開" if state == engine.PAUSED else "一時停止")

        if self.last_session_dir is not None and not self._active():
            self.btn_review.grid()
            set_state(self.btn_review, not busy)
        else:
            self.btn_review.grid_remove()

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        seconds = int(seconds)
        h, rest = divmod(seconds, 3600)
        m, s = divmod(rest, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

    def _refresh_status(self) -> None:
        warn = None
        if self.rec is None or self.rec.started_at is None:
            text = STATE_LABELS[engine.IDLE]
        else:
            rec = self.rec
            text = (f"{STATE_LABELS.get(rec.state, rec.state)}  "
                    f"{self._format_elapsed(rec.elapsed_seconds())}  撮影 {rec.kept_count} 枚")
            if rec.state == engine.PAUSED and rec.pause_reason in AUTO_PAUSE_LABELS:
                text += "\n" + AUTO_PAUSE_LABELS[rec.pause_reason]
            if rec.state == engine.RECORDING and rec.consecutive_failures >= FAIL_WARN_THRESHOLD:
                warn = f"⚠ 撮影失敗が続いています（{rec.consecutive_failures} 回）"
            elif self._tick_error and rec.state != engine.FINISHED:
                warn = f"⚠ {self._tick_error}"
        if warn:
            self.status_var.set(f"{text}\n{warn}")
            self.status_label.configure(fg="red")
        else:
            self.status_var.set(text)
            self.status_label.configure(fg=self._default_fg)
        self.root.after(STATUS_REFRESH_MS, self._refresh_status)

    # -- capture loop -------------------------------------------------------------

    def _interval_ms(self) -> int:
        assert self.rec is not None
        return max(200, int(self.rec.settings["interval_sec"] * 1000))

    def _schedule_tick(self) -> None:
        self._cancel_tick()
        self._tick_job = self.root.after(self._interval_ms(), self._on_tick)

    def _cancel_tick(self) -> None:
        if self._tick_job is not None:
            try:
                self.root.after_cancel(self._tick_job)
            except tk.TclError:
                pass
            self._tick_job = None

    def _auto_pause_condition(self) -> Optional[str]:
        """'secure_input' / 'denylist_app' if recording must pause now, else None."""
        if secure_input_enabled():  # None (unknown) does not pause
            return "secure_input"
        front = query_front_app()
        if front is not None and front.pid != OWN_PID and front.name.casefold() in self.denylist():
            return "denylist_app"
        return None

    def _apply_auto_pause(self, rec: Recorder) -> None:
        if rec.state not in (engine.RECORDING, engine.PAUSED):
            return  # e.g. comment open: no automatic handling
        if rec.state == engine.PAUSED and rec.pause_reason not in engine.AUTO_PAUSE_REASONS:
            return  # manual or comment pause: never resume automatically
        condition = self._auto_pause_condition()
        if rec.state == engine.RECORDING and condition:
            rec.pause(condition)
            self.update_buttons()
        elif rec.state == engine.PAUSED and condition is None:
            rec.resume(rec.pause_reason)
            self.update_buttons()

    def _on_tick(self) -> None:
        self._tick_job = None
        rec = self.rec
        if rec is None or rec.state == engine.FINISHED:
            return
        try:
            self._apply_auto_pause(rec)
            if rec.state == engine.RECORDING:
                rec.tick()
            self._tick_error = None
        except RecorderError as exc:
            self._tick_error = str(exc)
        self._schedule_tick()

    # -- button handlers ------------------------------------------------------------

    def _abort(self, rec: Recorder, reason: str) -> None:
        try:
            rec.abort(reason)
        except RecorderError:
            pass

    # -- control channel (.control/, used by mcp_server.py) -------------------
    #
    # MCP サーバーが ~/record-sessions/.control/ に req-<id>.json を置き、
    # ここが拾って UI 操作と同じ内部経路で実行し、result-<id>.json に
    # 成功／失敗理由を書き戻す。失敗は握りつぶさず結果に残す。

    def _poll_control(self) -> None:
        try:
            self._control_heartbeat()
            if not self._control_busy:
                self._control_process_one()
        except Exception:
            pass  # 制御チャネルの不調で UI 本体を落とさない
        try:
            self.root.after(CONTROL_POLL_MS, self._poll_control)
        except tk.TclError:
            pass

    def _control_heartbeat(self) -> None:
        state = self.rec.state if self.rec is not None else engine.IDLE
        session_dir = ""
        if self.rec is not None and self.rec.session_dir is not None:
            session_dir = str(self.rec.session_dir)
        # The consumer (mcp_server) treats a heartbeat as fresh for 6 s, so
        # rewriting the file on every 500 ms poll is wasted disk churn.
        # Write immediately on a state/session change, otherwise at most
        # once per HEARTBEAT_MIN_INTERVAL_SEC.
        key = (state, session_dir)
        now = time.time()
        if key == self._heartbeat_key and now - self._heartbeat_written < HEARTBEAT_MIN_INTERVAL_SEC:
            return
        write_json_atomic(CONTROL_DIR / "heartbeat.json", {
            "pid": OWN_PID,
            "epoch": now,
            "state": state,
            "session_dir": session_dir,
        })
        self._heartbeat_key = key
        self._heartbeat_written = now

    def _control_process_one(self) -> None:
        if not CONTROL_DIR.is_dir():
            return
        requests = sorted(CONTROL_DIR.glob("req-*.json"),
                          key=lambda p: (p.stat().st_mtime, p.name))
        if not requests:
            return
        path = requests[0]
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            try:
                path.unlink()
            except OSError:
                pass
            return
        request_id = str(request.get("id") or path.stem.removeprefix("req-"))
        self._control_busy = True
        try:
            ok, message, extra = self._control_dispatch(request)
        except Exception as exc:  # 想定外も結果ファイルに正直に残す
            ok, message, extra = False, f"制御処理で想定外のエラー: {exc}", {}
        finally:
            self._control_busy = False
        result = {"id": request_id, "action": request.get("action"),
                  "ok": ok, "message": message, "finished_epoch": time.time()}
        result.update(extra)
        try:
            write_json_atomic(CONTROL_DIR / f"result-{request_id}.json", result)
        except OSError:
            pass
        try:
            path.unlink()
        except OSError:
            pass

    def _control_session_extra(self) -> dict:
        if self.rec is not None and self.rec.session_dir is not None:
            return {"session_id": self.rec.session_dir.name,
                    "session_dir": str(self.rec.session_dir)}
        return {}

    def _control_dispatch(self, request: dict):
        action = request.get("action")
        if action == "start":
            return self._control_start(str(request.get("case_name") or ""))
        if action == "pause":
            return self._control_pause()
        if action == "resume":
            return self._control_resume()
        if action == "comment":
            return self._control_comment(str(request.get("text") or ""))
        if action == "stop":
            return self._control_stop()
        return False, f"未知のアクションです: {action}", {}

    def _control_start(self, case_name: str):
        if self._active():
            return False, "すでに録画中です", {}
        if self.comment_dialog is not None or self.debrief_dialog is not None:
            return False, "ダイアログ表示中のため開始できません", {}
        if self.review_window is not None:
            self.review_window.close()
        rec = Recorder(engine.DEFAULT_ROOT, capture_fn=self.capture.capture,
                       app_fn=self.capture.front_app,
                       settings={"max_long_edge_px": MAX_LONG_EDGE_PX,
                                 "display": {"id": DISPLAY_ID}},
                       process_fn=self.capture.process,
                       fingerprint_fn=self.capture.fingerprint)
        try:
            status = rec.start(case_name)
        except RecorderError as exc:
            if rec.state not in (engine.IDLE, engine.FINISHED):
                self._abort(rec, f"開始処理でエラー: {exc}")
            return False, str(exc), {}
        # on_start と同じ開始時チェック（失敗理由は正直に返す）
        if status == engine.FAILED or rec.consecutive_failures > 0:
            rec.log("開始時の画像チェック: 最初の撮影に失敗", "ERROR")
            self._abort(rec, "最初の撮影に失敗（画面収録の許可が無い可能性）")
            return False, "最初の撮影に失敗しました（画面収録の許可が無い可能性）", {}
        verdict, detail = check_first_image(rec.last_screenshot_path)
        rec.log(f"開始時の画像チェック: {verdict}（{detail}）",
                "WARNING" if verdict == CHECK_SUSPICIOUS else "INFO")
        if verdict == CHECK_SUSPICIOUS:
            self._abort(rec, "最初の画像がほぼ一様（画面収録の許可が無い可能性）")
            return False, "最初の画像がほぼ一様でした（画面収録の許可が無い可能性）", {}
        self.rec = rec
        self._tick_error = None
        self.update_buttons()
        self._schedule_tick()
        return True, "録画を開始しました", self._control_session_extra()

    def _control_pause(self):
        rec = self.rec
        if rec is None or rec.state != engine.RECORDING:
            state = rec.state if rec is not None else engine.IDLE
            return False, f"録画中ではありません（状態: {state}）", {}
        try:
            rec.pause("user")
        except RecorderError as exc:
            return False, str(exc), {}
        self.update_buttons()
        return True, "一時停止しました", self._control_session_extra()

    def _control_resume(self):
        rec = self.rec
        if rec is None or rec.state != engine.PAUSED:
            state = rec.state if rec is not None else engine.IDLE
            return False, f"一時停止中ではありません（状態: {state}）", {}
        try:
            rec.resume("user")
        except RecorderError as exc:
            return False, str(exc), {}
        self.update_buttons()
        return True, "再開しました", self._control_session_extra()

    def _control_comment(self, text: str):
        if not text.strip():
            return False, "コメント本文が空です", {}
        rec = self.rec
        if rec is None or rec.state not in (engine.RECORDING, engine.PAUSED):
            state = rec.state if rec is not None else engine.IDLE
            return False, f"録画中ではありません（状態: {state}）", {}
        if self.comment_dialog is not None:
            return False, "コメント入力中です", {}
        try:
            seq = rec.begin_comment()
        except RecorderError as exc:
            return False, str(exc), {}
        try:
            rec.save_comment(text)
        except RecorderError as exc:
            try:
                rec.cancel_comment()
            except RecorderError:
                pass
            return False, str(exc), {}
        self.update_buttons()
        extra = self._control_session_extra()
        extra["comment_seq"] = seq
        return True, "コメントを記録しました", extra

    def _control_stop(self):
        rec = self.rec
        if rec is None or rec.state not in (engine.RECORDING, engine.PAUSED):
            state = rec.state if rec is not None else engine.IDLE
            return False, f"録画中ではありません（状態: {state}）", {}
        pressed_at = rec.now()
        self._cancel_tick()
        try:
            session_dir = rec.stop(at=pressed_at)
        except RecorderError as exc:
            self._schedule_tick()
            return False, str(exc), {}
        self.last_session_dir = session_dir
        self.update_buttons()
        return True, "録画を終了しました", {
            "session_id": session_dir.name, "session_dir": str(session_dir)}

    def on_start(self) -> None:
        if self._active():
            return
        title = simpledialog.askstring(
            APP_TITLE,
            "これから記録する作業のテーマを入力してください（空欄でも開始できます）。\n"
            "例：資料を作る、ファイルを整理する",
            parent=self.root)
        if title is None:
            return
        if self.review_window is not None:
            self.review_window.close()
        rec = Recorder(engine.DEFAULT_ROOT, capture_fn=self.capture.capture,
                       app_fn=self.capture.front_app,
                       settings={"max_long_edge_px": MAX_LONG_EDGE_PX,
                                 "display": {"id": DISPLAY_ID}},
                       process_fn=self.capture.process,
                       fingerprint_fn=self.capture.fingerprint)
        try:
            status = rec.start(title)
        except RecorderError as exc:
            if rec.state not in (engine.IDLE, engine.FINISHED):
                self._abort(rec, f"開始処理でエラー: {exc}")
            messagebox.showerror(APP_TITLE, str(exc), parent=self.root)
            return

        # (a) the first capture failed
        if status == engine.FAILED or rec.consecutive_failures > 0:
            rec.log("開始時の画像チェック: 最初の撮影に失敗", "ERROR")
            self._abort(rec, "最初の撮影に失敗（画面収録の許可が無い可能性）")
            messagebox.showwarning(APP_TITLE, PERMISSION_MESSAGE, parent=self.root)
            return
        # (b) the first kept image is almost uniform (e.g. all black)
        verdict, detail = check_first_image(rec.last_screenshot_path)
        rec.log(f"開始時の画像チェック: {verdict}（{detail}）",
                "WARNING" if verdict == CHECK_SUSPICIOUS else "INFO")
        if verdict == CHECK_SUSPICIOUS:
            self._abort(rec, "最初の画像がほぼ一様（画面収録の許可が無い可能性）")
            messagebox.showwarning(APP_TITLE, PERMISSION_MESSAGE, parent=self.root)
            return

        self.rec = rec
        self._tick_error = None
        self.update_buttons()
        self._schedule_tick()

    def on_pause(self) -> None:
        if self.rec is None:
            return
        try:
            if self.rec.state == engine.RECORDING:
                self.rec.pause("user")
            elif self.rec.state == engine.PAUSED:
                self.rec.resume("user")
        except RecorderError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self.root)
        self.update_buttons()

    def on_comment(self) -> None:
        if self.rec is None or self.comment_dialog is not None:
            return
        try:
            seq = self.rec.begin_comment()  # anchor capture + auto pause happen here
        except RecorderError as exc:
            messagebox.showerror(APP_TITLE, f"コメントを開けませんでした。\n\n{exc}",
                                 parent=self.root)
            self.update_buttons()
            return
        self.comment_dialog = CommentDialog(self, seq)
        self.update_buttons()

    def on_stop(self) -> None:
        rec = self.rec
        if rec is None or rec.state not in (engine.RECORDING, engine.PAUSED):
            return
        pressed_at = rec.now()   # the session ends at the moment of the click
        self._cancel_tick()
        try:
            session_dir = rec.stop(at=pressed_at)
        except RecorderError as exc:
            messagebox.showerror(APP_TITLE, f"終了処理に失敗しました。もう一度「終了」を押してください。\n\n{exc}",
                                 parent=self.root)
            self._schedule_tick()
            return
        self.last_session_dir = session_dir
        self.debrief_dialog = DebriefDialog(self, session_dir)
        self.update_buttons()

    def on_review(self) -> None:
        if self.last_session_dir is None:
            return
        if self.review_window is not None:
            self.review_window.win.lift()
            return
        self.review_window = ReviewWindow(self, self.last_session_dir)

    def on_close(self) -> None:
        if self.rec is not None and self.rec.state == engine.COMMENT_OPEN:
            messagebox.showinfo(APP_TITLE, "コメント入力中です。先に保存または取消してください。",
                                parent=self.root)
            return
        if self._active():
            answer = messagebox.askyesnocancel(
                APP_TITLE,
                "録画中です。\n\n"
                "「はい」：終了処理をしてから閉じる\n"
                "「いいえ」：終了処理をせずに閉じる（記録は未完了のまま残ります）",
                parent=self.root)
            if answer is None:
                return
            if answer:
                try:
                    self.rec.stop()
                except RecorderError as exc:
                    messagebox.showerror(APP_TITLE, str(exc), parent=self.root)
                    return
        self._cancel_tick()
        if self.review_window is not None:
            self.review_window.close()
        try:
            self.capture.close()
        except Exception:
            pass
        self._save_position()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    RecorderApp().run()


if __name__ == "__main__":
    main()
