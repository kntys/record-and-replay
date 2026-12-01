#!/usr/bin/env python3
"""Record & Replay MCP サーバー（stdio）＋ ワンショット CLI モード.

レコーダー本体（撮影・権限）は Record & Replay.app が持ち、このサーバーは
「薄い口」として次の2系統を提供する。

- 読み取り系（アプリ不要）: ~/record-sessions/ の保存領域を直接読む
  list_sessions / get_session / get_screenshot
- 制御系（アプリ経由）: ~/record-sessions/.control/ にリクエスト JSON を
  原子的に置き、起動中のアプリが拾って実行し、結果 JSON を書き戻す
  record_start / record_pause / record_resume / record_comment / record_stop
  アプリが起動していなければ、先に .app を open してからリクエストを置く。

使い方:
  MCP サーバーとして:  python3 mcp_server.py
  CLI モード（1回だけ実行）:
      python3 mcp_server.py --call list_sessions '{}'
      python3 mcp_server.py --call get_session '{"session_id": "..."}'
      python3 mcp_server.py --call get_screenshot '{"session_id": "...", "seq": 3}'
      python3 mcp_server.py --call record_comment '{"text": "..."}'

公式 MCP SDK (mcp パッケージ) があればそれで serve し、無ければ stdio の
JSON-RPC 最小実装にフォールバックする。ツールの中身はどちらでも同じ。
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
SESSIONS_ROOT = Path.home() / "record-sessions"
CONTROL_DIR = SESSIONS_ROOT / ".control"
APP_BUNDLE = HERE / "Record & Replay.app"
SIPS = "/usr/bin/sips"
OPEN = "/usr/bin/open"

HEARTBEAT_FRESH_SEC = 6.0
APP_LAUNCH_TIMEOUT_SEC = 30.0
IMAGE_INLINE_MAX_BYTES = 1_500_000   # これを超える画像は縮小して返す
IMAGE_DOWNSCALE_EDGE = 1280

# 制御リクエストの応答待ち上限（アプリ起動待ちは含まない）
CONTROL_TIMEOUTS = {"start": 60.0, "pause": 20.0, "resume": 20.0,
                    "comment": 60.0, "stop": 30.0}


class ToolError(Exception):
    """ツールの正直な失敗（握りつぶさず呼び出し側へ返す）。"""


# ---------------------------------------------------------------------------
# content helpers（MCP の content 配列と同じ形の dict で統一する）
# ---------------------------------------------------------------------------

def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _json_text(obj) -> dict:
    return _text(json.dumps(obj, ensure_ascii=False, indent=2))


def _image(png_bytes: bytes) -> dict:
    return {"type": "image",
            "data": base64.b64encode(png_bytes).decode("ascii"),
            "mimeType": "image/png"}


# ---------------------------------------------------------------------------
# 読み取り系
# ---------------------------------------------------------------------------

def _read_manifest(session_dir: Path):
    try:
        return json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _session_dir(session_id: str) -> Path:
    if not session_id or "/" in session_id or "\\" in session_id \
            or session_id.startswith("."):
        raise ToolError(f"セッション ID が不正です: {session_id!r}")
    target = SESSIONS_ROOT / session_id
    if not target.is_dir():
        raise ToolError(f"セッションが見つかりません: {session_id}")
    return target


def tool_list_sessions(_args: dict) -> list:
    sessions = []
    if SESSIONS_ROOT.is_dir():
        for entry in SESSIONS_ROOT.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            manifest = _read_manifest(entry)
            if manifest is None:
                continue
            sessions.append({
                "session_id": manifest.get("session_id") or entry.name,
                "case_name": manifest.get("case_name"),
                "status": manifest.get("status"),
                "started_at": manifest.get("started_at"),
            })
    sessions.sort(key=lambda s: s.get("started_at") or "", reverse=True)
    return [_json_text({"sessions": sessions})]


def tool_get_session(args: dict) -> list:
    session_dir = _session_dir(str(args.get("session_id", "")))
    manifest = _read_manifest(session_dir)
    if manifest is None:
        raise ToolError("manifest.json を読めませんでした")
    comments = []
    for event in manifest.get("events", []):
        if event.get("type") != "comment":
            continue
        comments.append({
            "seq": event.get("seq"),
            "timestamp": event.get("timestamp"),
            "anchor_seq": event.get("anchor_seq"),
            "cancelled": bool(event.get("cancelled")),
            "text": event.get("text"),
            "step": event.get("step"),
        })
    return [_json_text({
        "session_id": manifest.get("session_id") or session_dir.name,
        "manifest": manifest,
        "comments": comments,
    })]


def _downscale_png(path: Path) -> bytes:
    """sips で縮小した PNG のバイト列を返す（失敗時は元のバイト列）。"""
    fd, tmp = tempfile.mkstemp(prefix="rr-shot-", suffix=".png")
    os.close(fd)
    try:
        result = subprocess.run(
            [SIPS, "-Z", str(IMAGE_DOWNSCALE_EDGE), str(path), "--out", tmp],
            capture_output=True, timeout=30, check=False)
        if result.returncode == 0 and os.path.getsize(tmp) > 0:
            return Path(tmp).read_bytes()
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return path.read_bytes()


def tool_get_screenshot(args: dict) -> list:
    session_dir = _session_dir(str(args.get("session_id", "")))
    try:
        seq = int(args.get("seq"))
    except (TypeError, ValueError):
        raise ToolError(f"seq が不正です: {args.get('seq')!r}")
    manifest = _read_manifest(session_dir)
    if manifest is None:
        raise ToolError("manifest.json を読めませんでした")
    event = next((e for e in manifest.get("events", [])
                  if e.get("type") == "screenshot" and e.get("seq") == seq), None)
    if event is None:
        raise ToolError(f"seq {seq} のスクリーンショットが記録にありません")
    rel = event.get("file")
    if not rel:
        raise ToolError(f"seq {seq} のスクリーンショットにファイル情報がありません")
    path = session_dir / rel
    if not path.is_file():
        raise ToolError(
            f"seq {seq} の画像ファイルがありません"
            "（見直しで除外された可能性があります）")
    data = path.read_bytes()
    if len(data) > IMAGE_INLINE_MAX_BYTES:
        data = _downscale_png(path)
    return [_image(data)]


# ---------------------------------------------------------------------------
# 制御系（.control/ 経由でアプリへ）
# ---------------------------------------------------------------------------

def _write_json_atomic(path: Path, data: dict) -> None:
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


def _app_running() -> bool:
    try:
        heartbeat = json.loads(
            (CONTROL_DIR / "heartbeat.json").read_text(encoding="utf-8"))
        return (time.time() - float(heartbeat["epoch"])) < HEARTBEAT_FRESH_SEC
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _ensure_app() -> bool:
    """アプリが起動していなければ .app を開き、ハートビートを待つ。"""
    if _app_running():
        return True
    if not APP_BUNDLE.is_dir():
        return False
    try:
        subprocess.Popen([OPEN, str(APP_BUNDLE)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    deadline = time.time() + APP_LAUNCH_TIMEOUT_SEC
    while time.time() < deadline:
        if _app_running():
            return True
        time.sleep(0.5)
    return _app_running()


def _control(action: str, payload: dict) -> list:
    CONTROL_DIR.mkdir(parents=True, exist_ok=True)
    if not _ensure_app():
        raise ToolError(
            "レコーダーアプリを起動できませんでした"
            "（Record & Replay.app が見つからないか、起動がタイムアウトしました）")
    request_id = uuid.uuid4().hex
    request = {"id": request_id, "action": action,
               "requested_epoch": time.time(), **payload}
    request_path = CONTROL_DIR / f"req-{request_id}.json"
    result_path = CONTROL_DIR / f"result-{request_id}.json"
    _write_json_atomic(request_path, request)
    deadline = time.time() + CONTROL_TIMEOUTS.get(action, 30.0)
    while time.time() < deadline:
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.2)
                continue
            try:
                result_path.unlink()
            except OSError:
                pass
            if not result.get("ok"):
                raise ToolError(str(result.get("message") or "アプリ側で失敗しました"))
            return [_json_text(result)]
        time.sleep(0.25)
    try:
        request_path.unlink()
    except OSError:
        pass
    raise ToolError("レコーダーアプリから応答がありませんでした（タイムアウト）")


def tool_record_start(args: dict) -> list:
    return _control("start", {"case_name": str(args.get("case_name") or "")})


def tool_record_pause(_args: dict) -> list:
    return _control("pause", {})


def tool_record_resume(_args: dict) -> list:
    return _control("resume", {})


def tool_record_comment(args: dict) -> list:
    text = str(args.get("text") or "")
    if not text.strip():
        raise ToolError("コメント本文が空です")
    return _control("comment", {"text": text})


def tool_record_stop(_args: dict) -> list:
    return _control("stop", {})


# ---------------------------------------------------------------------------
# ツール定義（tools/list 用）とディスパッチ
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "list_sessions",
        "description": "録画セッションの一覧（session_id・case_name・status・開始時刻）を新しい順に返す。アプリ不要。",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_list_sessions,
    },
    {
        "name": "get_session",
        "description": "1セッションの manifest 全文とコメント一覧を構造化して返す。アプリ不要。",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}},
            "required": ["session_id"],
        },
        "handler": tool_get_session,
    },
    {
        "name": "get_screenshot",
        "description": "セッション内のスクリーンショット（seq 指定）を画像として返す。大きい場合は縮小版を返す。アプリ不要。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "seq": {"type": "integer"},
            },
            "required": ["session_id", "seq"],
        },
        "handler": tool_get_screenshot,
    },
    {
        "name": "record_start",
        "description": "レコーダーアプリ経由で録画を開始する。アプリが起動していなければ自動で起動する。撮影許可が無い場合はその旨がエラーで返る。",
        "inputSchema": {
            "type": "object",
            "properties": {"case_name": {"type": "string"}},
        },
        "handler": tool_record_start,
    },
    {
        "name": "record_pause",
        "description": "録画を一時停止する（アプリ経由）。",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_record_pause,
    },
    {
        "name": "record_resume",
        "description": "一時停止中の録画を再開する（アプリ経由）。",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_record_resume,
    },
    {
        "name": "record_comment",
        "description": "最新スクリーンショットへのアンカー付きコメントとして、テキストを記録する（アプリ経由）。",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "handler": tool_record_comment,
    },
    {
        "name": "record_stop",
        "description": "録画を終了し、セッションを確定する（アプリ経由）。",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_record_stop,
    },
]

TOOL_MAP = {tool["name"]: tool for tool in TOOLS}


def call_tool(name: str, args: dict) -> list:
    tool = TOOL_MAP.get(name)
    if tool is None:
        raise ToolError(f"未知のツールです: {name}")
    return tool["handler"](args or {})


# ---------------------------------------------------------------------------
# CLI モード（--call）
# ---------------------------------------------------------------------------

def cli_call(argv: list) -> int:
    if len(argv) < 3:
        print("usage: mcp_server.py --call <tool> '<json-args>'", file=sys.stderr)
        return 2
    name = argv[2]
    try:
        args = json.loads(argv[3]) if len(argv) > 3 else {}
    except ValueError as exc:
        print(json.dumps({"error": f"引数 JSON が不正です: {exc}"},
                         ensure_ascii=False))
        return 2
    try:
        content = call_tool(name, args)
    except ToolError as exc:
        print(json.dumps({"content": [_text(str(exc))], "isError": True},
                         ensure_ascii=False))
        return 1
    except Exception as exc:  # 想定外も JSON で返す
        print(json.dumps({"content": [_text(f"内部エラー: {exc}")],
                          "isError": True}, ensure_ascii=False))
        return 1
    print(json.dumps({"content": content, "isError": False}, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# 公式 SDK での serve（mcp パッケージがある場合）
# ---------------------------------------------------------------------------

def serve_sdk() -> None:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ImageContent, TextContent

    server = FastMCP("recordreplay")

    def convert(contents: list) -> list:
        out = []
        for item in contents:
            if item["type"] == "image":
                out.append(ImageContent(type="image", data=item["data"],
                                        mimeType=item["mimeType"]))
            else:
                out.append(TextContent(type="text", text=item["text"]))
        return out

    def run(name: str, args: dict) -> list:
        try:
            return convert(call_tool(name, args))
        except ToolError as exc:
            raise RuntimeError(str(exc)) from exc

    @server.tool()
    def list_sessions() -> list:
        """録画セッションの一覧（session_id・case_name・status・開始時刻）。アプリ不要。"""
        return run("list_sessions", {})

    @server.tool()
    def get_session(session_id: str) -> list:
        """1セッションの manifest 全文とコメント一覧。アプリ不要。"""
        return run("get_session", {"session_id": session_id})

    @server.tool()
    def get_screenshot(session_id: str, seq: int) -> list:
        """セッション内のスクリーンショット（seq 指定）を画像で返す。アプリ不要。"""
        return run("get_screenshot", {"session_id": session_id, "seq": seq})

    @server.tool()
    def record_start(case_name: str = "") -> list:
        """録画を開始する（アプリ経由。未起動なら自動起動）。"""
        return run("record_start", {"case_name": case_name})

    @server.tool()
    def record_pause() -> list:
        """録画を一時停止する（アプリ経由）。"""
        return run("record_pause", {})

    @server.tool()
    def record_resume() -> list:
        """一時停止中の録画を再開する（アプリ経由）。"""
        return run("record_resume", {})

    @server.tool()
    def record_comment(text: str) -> list:
        """最新スクリーンショットへのアンカー付きコメントを記録する（アプリ経由）。"""
        return run("record_comment", {"text": text})

    @server.tool()
    def record_stop() -> list:
        """録画を終了し、セッションを確定する（アプリ経由）。"""
        return run("record_stop", {})

    server.run()


# ---------------------------------------------------------------------------
# 最小 JSON-RPC 実装（SDK が無い場合の stdio フォールバック）
# ---------------------------------------------------------------------------

def serve_minimal() -> None:
    stdout = sys.stdout

    def send(obj: dict) -> None:
        stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        stdout.flush()

    def reply(req_id, result) -> None:
        send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def reply_error(req_id, code: int, message: str) -> None:
        send({"jsonrpc": "2.0", "id": req_id,
              "error": {"code": code, "message": message}})

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        method = request.get("method", "")
        req_id = request.get("id")
        params = request.get("params") or {}

        if method.startswith("notifications/"):
            continue
        if method == "initialize":
            reply(req_id, {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "recordreplay", "version": "1.0.0"},
            })
        elif method == "ping":
            reply(req_id, {})
        elif method == "tools/list":
            reply(req_id, {"tools": [
                {"name": t["name"], "description": t["description"],
                 "inputSchema": t["inputSchema"]} for t in TOOLS]})
        elif method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            try:
                content = call_tool(name, args)
                reply(req_id, {"content": content, "isError": False})
            except ToolError as exc:
                reply(req_id, {"content": [_text(str(exc))], "isError": True})
            except Exception as exc:
                reply(req_id, {"content": [_text(f"内部エラー: {exc}")],
                               "isError": True})
        elif req_id is not None:
            reply_error(req_id, -32601, f"未対応のメソッドです: {method}")


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--call":
        return cli_call(sys.argv)
    try:
        # SDK があっても FastMCP API が無い版（mcp 2.x で改名）では
        # 最小実装に落とす。通常は .venv-mcp に mcp<2 を入れて使う。
        from mcp.server.fastmcp import FastMCP  # noqa: F401
    except ImportError:
        serve_minimal()
    else:
        serve_sdk()
    return 0


if __name__ == "__main__":
    sys.exit(main())
