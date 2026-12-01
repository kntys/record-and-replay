# Record & Replay

作業を実演しながら、その画面とコメントを記録するための小さなツールです。
「この作業はこうやる」を実際に手を動かして見せ、要所で一言ずつ説明を添えておくと、
あとから手順書やスキル（自動化・AI への作業指示）にまとめるための材料がそろいます。

記録はフォルダ＋JSON（`manifest.json`）という特定のサービスに依存しない形で保存されます。
ネットワーク通信は行いません。

> **状態：実験版（v1）です。** 作者の実務（macOS）で使うために作り、基本動作は
> 実機で確認していますが、本格的な運用・検証はこれからです。仕様は変わることがあります。

- 記録アプリ本体：`app.py`（Python 標準ライブラリのみ）＋撮影エンジン `engine.py`
- 撮影ヘルパー：`capture-helper/`（Rust / ScreenCaptureKit、macOS 専用）
- MCP サーバー：`mcp_server.py`（エージェントからの読み取り・制御。公式 SDK が無ければ最小実装に自動フォールバック）
- スキル化の手順書：`record-to-skill.md`（録画セッションから SKILL.md の下書きを起こすためのメタスキル）


## 起動

`レコード開始.command` をダブルクリックします。

- 初回だけ、同じフォルダに `.venv`（Python 3.14 の実行環境）を `uv` で作成します。
  `uv` は `~/.local/bin/uv` を優先し、無ければ PATH 上のものを使います。
- Python 3.14 がこの Mac に無い場合、ダウンロードはせずに理由を表示して止まります。
- 手動で起動する場合：`.venv/bin/python app.py`
- ダブルクリックで開けない場合は、ターミナルで一度だけ
  `chmod +x レコード開始.command` を実行してください。

依存は Python 標準ライブラリ（tkinter を含む）だけです。

## 初回の許可

macOS では、画面を撮影するために許可が必要です。

1. システム設定 ＞ プライバシーとセキュリティ ＞ 画面収録 を開く
2. このツールを起動したアプリ（ターミナル、または Python）を許可する
3. ツールをいったん終了して起動し直す

許可が無いと、撮影に失敗するか、真っ黒な画像になります。
開始直後に最初の画像を検査し、撮影に失敗した・ほぼ一色の画像だった場合は
録画を開始せずに案内を出します（作りかけの記録フォルダは「未完了」として残ります）。

最前面アプリ名の取得と、撮影後に作業中のアプリへフォーカスを戻す処理のため、
「System Events」の操作許可（オートメーション）を求められることがあります。
許可しなくても録画はできます（アプリ名が記録されず、自動一時停止の除外アプリ判定も働きません）。

## 使い方

小さな窓が常に最前面に表示されます。録画中のボタンは4つです。

| ボタン | 動作 |
|---|---|
| 開始 | テーマ（自由記入、空欄可。例：資料を作る）を入れて録画を始めます |
| 一時停止／再開 | 撮影を止める・再開します |
| コメント追加 | 押した瞬間の画面を「アンカー画像」として撮影し、自動で一時停止してコメント欄を開きます |
| 終了 | 押した瞬間で録画を締めます。そのあと、ふりかえり（目的／使ったファイル／画面に出ていない設定／終わったことの確かめ方／除外した画像の理由）を書けます。スキップも可 |

録画を終了すると「見直し」ボタンが現れ、画像の一覧とサムネイルを見ながら、
残したくない画像を除外できます。

コメント欄：

- 本文は複数行で書けます（Return は改行）。保存は「保存」ボタンか ⌘Return。
- 「詳細を入力する」にチェックすると、操作名／入力値／対象ファイル／期待結果／確認方法 の欄が開きます。
- 「取消」または窓を閉じると、そのコメントは取消として記録されます（本文は残りません）。
- コメントを閉じると、録画中だった場合は自動で再開します。
- アンカー画像を撮影できなかった場合は、コメント欄を開かずにエラーを表示します（何も記録されません）。

## 自動一時停止

次の状態になると録画は自動で一時停止し、状態が解けると自動で再開します。

- **パスワード入力中**（macOS のセキュア入力が有効なとき）
- **除外アプリが最前面のとき**

自動で再開するのは、自動で止まった場合だけです。自分で押した一時停止や、
コメント入力による一時停止は自動では再開しません。コメント入力中は判定しません。

除外アプリの一覧は `recorder_state.json`（app.py と同じフォルダ）の `denylist_apps` で編集できます。
ファイルが無い場合は既定の一覧を使い、窓を動かしたときなどに既定値が書き込まれます。
アプリ名は最前面アプリの表示名（大文字・小文字は区別しません）で指定します。

```json
{
  "x": 40,
  "y": 60,
  "denylist_apps": ["キーチェーンアクセス", "Keychain Access", "1Password", "Bitwarden", "LastPass"]
}
```

編集後はツールを起動し直してください。

## 保存先と中身

```
~/record-sessions/<YYYYMMDD-HHMMSS>_<テーマのスラッグ>/
  manifest.json     … 記録の正。すべてのイベント（撮影・一時停止・コメント等）と設定
  recorder.log      … 動作ログ（撮影失敗・開始時の画像チェック結果などもここに出ます）
  screenshots/      … 撮影画像（直前と同一の画像は保存しません）
  comments/         … コメント本文（1件1ファイル）
```

- **正は `manifest.json` です。** 画像やコメントのファイルは manifest から参照される実体です。
  manifest の `schema` は `recordreplay.manifest`、テーマは `case_name` に入ります。
- テーマに英数字以外しか無い場合、フォルダ名のスラッグは `session` になります。
- 録画中も manifest は操作のたびに書き出されます（一時ファイルからの置き換えなので、途中で壊れた状態にはなりません）。
  書き込みに失敗した操作は記録されず、もう一度同じ操作をやり直せます。
- 異常終了・中止した場合は `status: "incomplete"` のまま残ります。正常に終了したものだけが `status: "complete"` になります。
- 画像の除外は「manifest に記録 → 画像を削除」の順で行います。削除に失敗しても除外の記録は残り、
  同じ画像をもう一度除外すると削除だけをやり直します。
- 画面の窓位置は `recorder_state.json` に保存され、次回復元されます。

## MCP サーバー（エージェントからの読み取り・制御）

`mcp_server.py` は、Muse／Claude Code／Codex などのエージェントから
Record & Replay を使うための薄い口です。撮影と画面収録の権限は従来どおり
アプリ本体（Record & Replay.app）が持ち、MCP サーバーは保存領域と制御
チャネルだけを相手にします。トランスポートは stdio です。

### ツール一覧

| ツール | 種別 | 内容 |
|---|---|---|
| `list_sessions` | 読み取り | セッション一覧（id・case_name・status・開始時刻） |
| `get_session` | 読み取り | manifest 全文＋コメント一覧を構造化して返す |
| `get_screenshot` | 読み取り | session_id と seq で指定したスクリーンショットを画像で返す（大きい場合は縮小版） |
| `record_start` | 制御 | 録画開始（case_name 指定可） |
| `record_pause` / `record_resume` | 制御 | 一時停止／再開 |
| `record_comment` | 制御 | 最新スクリーンショットへのアンカー付きコメントを記録（テキストのみ渡す） |
| `record_stop` | 制御 | 録画終了（ふりかえりダイアログは出ません） |

- **読み取り系はアプリ不要**です。`~/record-sessions/` を直接読みます。
- **制御系はアプリ経由**です。`~/record-sessions/.control/` にリクエストを
  置き、起動中のアプリが拾って UI 操作と同じ経路で実行し、結果（成功／
  失敗理由）を書き戻します。アプリが起動していない場合は、MCP サーバーが
  先に Record & Replay.app を開いてからリクエストを置きます。撮影許可が
  無い等の失敗は、理由がそのままエラーとして返ります。

### 登録方法（Claude Code の例）

```
claude mcp add --scope user recordreplay \
  ~/Developers/record-and-replay/.venv-mcp/bin/python \
  ~/Developers/record-and-replay/mcp_server.py
```

公式 MCP SDK（mcp パッケージ、**1.x 系**を `.venv-mcp` にインストール）が
入っていればそれを使い、無ければ stdio の JSON-RPC 最小実装に自動で
フォールバックします（ツールの中身は同じです）。SDK 2.x は FastMCP の
API が変わっているため、現行のサーバーは 1.x 前提です
（導入例：`uv pip install --python .venv-mcp/bin/python "mcp<2"`）。

### CLI モード（1回だけ実行）

MCP を経由しなくても、同じツールを1回だけ実行できます。

```
~/Developers/record-and-replay/.venv-mcp/bin/python \
  ~/Developers/record-and-replay/mcp_server.py --call list_sessions '{}'
~/Developers/record-and-replay/.venv-mcp/bin/python \
  ~/Developers/record-and-replay/mcp_server.py \
  --call get_screenshot '{"session_id": "...", "seq": 3}'
```

結果は JSON で標準出力に返ります。

### スキル化について

セッションから SKILL.md の下書きを起こす手順は、同梱の
`record-to-skill.md`（メタスキル）にまとめてあります。エージェントは
上記の読み取りツールでセッションを読み、この手順に従って下書きを作ります。

## 撮影エンジン（Rust ヘルパー）

撮影は、.app バンドル内の Rust 製ヘルパー `rr-capture`
（`Record & Replay.app/Contents/Helpers/`、予備としてプロジェクト直下にも配置）が
常駐プロセスとして担当します。ScreenCaptureKit でインプロセス撮影するため、
ティックごとのサブプロセス起動がなく、変化のないフレームはエンコードも
ディスク書き込みもされません（指紋判定はエンコード前のピクセルで実施）。
ヘルパーが無い・失敗した撮影は、従来の `screencapture` 経路に自動で
フォールバックします（`RR_CAPTURE=legacy` で従来経路に固定も可能）。
ソースは正本の `capture-helper/`（Cargo プロジェクト）。再ビルドは
`cargo build --release` で行い、出来たバイナリを両配置先へコピーして
.app を ad-hoc 再署名してください。

## 既知の制限

- 撮影のたびにレコーダーの窓を一瞬隠してから撮影します（自分の窓を写さないため）。
  そのため約2秒ごとに窓が一瞬消えます。撮影後に作業中のアプリを再アクティブ化は
  しません（前面アプリの状態を変えないため）。
- 撮影はメインディスプレイのみです。
- 撮影画像は長辺 2560px 以下に縮小して保存します（縮小できなかった画像は保存しません）。
  画面の文字などがどこまで読み取れるかは、画面の内容や文字の大きさによります。
- 一時停止中は撮影しません。コメント追加時のアンカー画像だけは一時停止中でも撮影します。
- 直前と完全に同一の画像は保存せず、次に保存した画像に「スキップした枚数」を記録します。
- 開始時の画像チェックは目安です。本当に一色の画面を映している場合も「疑わしい」と判定されます。

## License

MIT License — see [LICENSE](LICENSE). Copyright (c) 2026 kntys.

---

## English summary

Record & Replay is a small macOS tool for recording a hands-on demonstration:
timed screenshots plus pause-and-annotate comments, stored as a plain folder with
a `manifest.json` as the source of truth — no network access, no external service.
It exists to turn tacit "watch me do it" know-how into material for procedure
documents and agent skills (a meta-skill, `record-to-skill.md`, drafts a SKILL.md
from a recorded session). A stdio MCP server lets agents list/read sessions and
control recording. The recorder itself is Python (standard library only); screen
capture uses a small Rust helper built on ScreenCaptureKit. Status: experimental
v1, built for the author's own work and still being put through real use.
