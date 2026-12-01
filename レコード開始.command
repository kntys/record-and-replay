#!/bin/bash
# Record & Replay を起動します（ダブルクリックで実行）。
# ネットワーク通信は行いません（Python のダウンロードもしません）。
cd "$(dirname "$0")" || exit 1

pause_and_exit() {
  read -r -p "Enter キーで閉じます…" _
  exit 1
}

if [ ! -x ".venv/bin/python" ]; then
  if [ -x "$HOME/.local/bin/uv" ]; then
    UV="$HOME/.local/bin/uv"
  elif command -v uv >/dev/null 2>&1; then
    UV="$(command -v uv)"
  else
    echo "uv が見つかりません。uv をインストールしてから、もう一度起動してください。"
    pause_and_exit
  fi
  echo "初回準備：Python 環境を作成しています…"
  if ! "$UV" venv --python 3.14 --no-python-downloads .venv; then
    echo ""
    echo "Python 環境を作成できませんでした。"
    echo "この Mac に Python 3.14 が見つからない可能性があります。"
    echo "このツールは自動でダウンロードしません。Python 3.14 を用意してから、もう一度起動してください。"
    pause_and_exit
  fi
fi

exec .venv/bin/python app.py
