# NicoLive Studio — ニコ生・Kick・ツイキャス対応ライブビューア

**[日本語](#日本語) | [English](#english)**

---

<a id="日本語"></a>

## 日本語

**ニコニコ生放送・Kick・ツイキャス**に対応した非公式ライブ配信ビューアです（Windows・Linux・macOS 対応）。  
**mpv**（ニコ生・ツイキャス）および **MPC-BE**（Kick・madVR / SVP 連携）による高画質再生と、**NicoJK 方式の滑らかなコメント描画**を備え、番組探し・視聴・録画（ニコ生）・自動予約・配信開始通知をひとつの画面でまとめて扱えます。

詳しい操作方法は [USAGE.md](USAGE.md)、実装と確認の範囲は [FEATURE_STATUS.md](FEATURE_STATUS.md)、変更履歴は [RELEASE_NOTES.md](RELEASE_NOTES.md) を参照してください。

### 主な機能

- **3プラットフォーム統合（「全部」「ニコ生」「Kick」「ツイキャス」タブ）**：
  - **ニコニコ生放送**：再生・録画・再生＋録画・タイムシフト／録画ファイル再生・コメント投稿（色／184 匿名）・ニコ生ゲーム・自動予約・WebPush 配信開始通知
  - **Kick**（Windows / MPC-BE）：ライブ再生・madVR / SVP 連携・コメント＆スタンプ表示・コメント投稿・人気配信／検索／フォロー中一覧・配信開始通知＆自動起動・視聴時間トラッキング（レベル／スタンプ報酬の確認・自動受取）
  - **ツイキャス**（mpv / SVP 連携対応）：ライブ再生（優先画質 `high` / `medium` / `low`）・コメント＆アイテム表示・番組を探す（フォロー中の番組・おすすめ・新着・検索）・OAuth ログイン・確認付きコメント投稿・サポート中の配信開始通知（Realtime API）
  - **「全部」タブ**：再生・録画中の番組とフォロー中／サポート中の配信中ユーザーをプラットフォーム横断で一覧表示（ダブルクリックで再生）
- **NicoJK 方式の共通コメント描画＆高画質映像**：
  - Windows 環境の既定で **NicoJK 方式の透明オーバーレイ描画**（コメント 1 件ごとの GDI+ 事前ビットマップキャッシュ＋ダーティ行クリア）をニコ生・ツイキャス・Kick 共通で採用（mpv 側は設定から従来の内蔵 OSD にも切替可能、非 Windows は自動で内蔵 OSD を使用）
  - mpv のデバンド（`--deband=yes`）と高品質スケーラ（`ewa_lanczossharp` / `mitchell`）を標準適用、フォント・文字サイズ・コメント FPS（1～240、既定 120fps）を設定可能
  - Windows 環境での SVP（SmoothVideo Project）フレーム補間連携に対応（ニコ生・ツイキャス・Kick）
- **安全・簡単なログイン**：専用プロファイルのブラウザ（Microsoft Edge / Google Chrome / Chromium / Brave）または OAuth ループバックでログインし、ログイン状態・API キーを OS ごとに暗号化して保存（Windows は DPAPI、Linux / macOS はユーザー専用鍵による AES-256-GCM）
- **録画・自動予約・ライブラリ（ニコ生）**：mpv を開かない録画専用モード、映像（`.ts`）とコメント（`.comments.jsonl`）の別ファイル保存・シーク連動再生、番組・ユーザー・チャンネル・公式キーワード／タグの自動予約
- **通知と一覧の快適機能**：
  - Windows 標準通知に番組サムネイルを表示（サムネイルがない場合は配信者写真、それもなければアプリアイコンへ自動フォールバック）。通知クリックからの直接再生にも対応
  - すべての表一覧で列見出しクリックによる昇順／降順ソートに対応
  - 日本語／English 切替、ダーク／ライトテーマ、画面の拡大率（100～250％）・位置・サイズの保存、設定の書き出し・読込・バックアップ、NG 設定、通知音と静かな時間帯、自動起動・自動スリープ抑制

> 再生・録画の同時処理数は共通の設定で最大 16 です。実際に処理できる数は PC・回線・配信方式によります。

---

### 必要な外部ツール

配布パッケージやソースコードには **mpv**・**FFmpeg**・**SVP** を同梱していません。お使いの OS に合わせて導入してください（標準パスに入っていれば自動検出し、設定画面から手動指定もできます）。

- **[mpv](https://mpv.io/installation/)**（ニコ生・ツイキャスの再生・コメント表示に必須）
- **[MPC-BE](https://sourceforge.net/projects/mpcbe/)**（Kick の再生に必須・Windows のみ）
- **[FFmpeg](https://ffmpeg.org/download.html)**（配信方式やサムネイル・アイテム画像生成に応じて必要）
- **Microsoft Edge / Google Chrome / Chromium / Brave**（ブラウザログイン時に使用）
- **SVP 4 / madVR**（任意・Windows のみ。SVP 連携には SVP 本体と SVP 付属の mpv または MPC-BE フィルタが必要）

| OS | 導入コマンドの例 | 設定・データの保存先 |
| :--- | :--- | :--- |
| **Windows** | 公式インストーラー等から `mpv.exe` / `ffmpeg.exe` を配置 | `%APPDATA%\NicoLiveViewer` |
| **Linux (Ubuntu/Debian)** | `sudo apt install python3-venv python3-tk mpv ffmpeg` | `~/.config/NicoLiveViewer` |
| **macOS (Homebrew)** | `brew install mpv ffmpeg` | `~/Library/Application Support/NicoLiveViewer` |

---

### 起動方法（配布パッケージ版）

- **Windows**：フォルダ全体を展開し、`NicoLiveViewer.exe` を開きます（`_internal` フォルダも同じ場所に必要です）。
- **Linux**：展開したフォルダ内の `./NicoLiveViewer` を実行します。
- **macOS**：`NicoLiveViewer.app` を開きます。

初回はログイン画面から「ブラウザでログイン」を押し、開いた専用ブラウザでログインと二段階認証を完了してからブラウザのウィンドウを閉じてください。

---

### ソースコードから実行

Python 3 と Tkinter が必要です。依存パッケージは [requirements.txt](requirements.txt) に記載しています。

#### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe launch.py
```

#### Linux / macOS (Bash / Zsh)
```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/python launch.py
```

#### テストの実行
```powershell
# Windows (PowerShell)
$env:PYTHONPATH = 'src;tests'
.\.venv\Scripts\python.exe -m unittest discover -s tests
```
```bash
# Linux / macOS
PYTHONPATH=src:tests ./.venv/bin/python -m unittest discover -s tests
```

---

### パッケージ（実行ファイル）のビルド

- **Windows (`dist/NicoLiveViewer/NicoLiveViewer.exe`)**
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\build-public.ps1
  ```
- **Linux (`dist/NicoLiveViewer/NicoLiveViewer`)**
  ```bash
  bash ./build-linux.sh
  ```
- **macOS Universal 2 (`dist/NicoLiveViewer.app` — Intel & Apple Silicon 両対応)**
  ```bash
  # python.org 公式の macOS Universal2 インストーラーの Python で .venv を作成した場合、
  # 1つの .app に arm64 と x86_64 の両方がまとまります（単一アーキテクチャ環境では自動でネイティブビルドになります）。
  bash ./build-macos.sh
  ```

> ビルドスクリプト単体では第三者ライセンス通知・対応ソースの配布準備は完了しません。アプリのソースは [MIT License](LICENSE)、依存物と再配布時の注意は [THIRD_PARTY.md](THIRD_PARTY.md) を確認してください。

---

### 自動予約・免責事項

- 番組・ユーザーの放送状態を定期照会せず、**放送開始のプッシュ通知**で再生・録画を開始します。予約対象のユーザー・チャンネルはニコニコアカウントでもフォローします（予約解除時にサイト側のフォローは解除しません）。
- 公式キーワード・タグの検索は日本時間の毎日午前3時（取得失敗時は1時間おきに再試行）です。通知の未配信・無効化・期限切れや、PC のスリープ・アプリ終了中は自動実行できません。
- 本アプリはニコニコ・Kick・ツイキャスの公式製品ではありません。視聴権限のある番組を対象に利用してください。
- Kick・ツイキャスはライブ視聴・コメント・通知を対象としており、録画・アーカイブ／VOD・サブ限定／合言葉／メンバー限定配信は対象外です。ニコ生の Web 版 NG 自動同期・公式ギフト演出も対象外です。

---

<a id="english"></a>

## English

An unofficial live stream viewer for **Niconico Live, Kick, and TwitCasting** (**Windows, Linux, and macOS**).  
It combines high-quality playback via **mpv** (Niconico / TwitCasting) and **MPC-BE** (Kick, with madVR / SVP integration) with smooth **NicoJK-style comment rendering**, providing a unified desktop interface for discovery, watching, recording (Niconico), automated scheduling, and live-start notifications.

For detailed usage instructions, see [USAGE.md](USAGE.md) (Japanese). For implementation and verification coverage, see [FEATURE_STATUS.md](FEATURE_STATUS.md) (Japanese), and for changes, see [RELEASE_NOTES.md](RELEASE_NOTES.md) (Japanese).

### Key Features

- **3 Platforms in One App (`All`, `Niconico`, `Kick`, `TwitCasting` tabs)**:
  - **Niconico Live**: Playback, recording, watch + record, timeshift/local playback, colored & anonymous (`184`) comment posting, Niconico Live Games, automated scheduling, and WebPush live-start notifications
  - **Kick** (Windows / MPC-BE): Live playback, madVR / SVP integration, comments & inline emotes, chat posting, popular/search/followed lists, live-start notifications & auto-start, and watch-time tracking (level & stamp rewards viewer / auto-claim)
  - **TwitCasting** (mpv / optional SVP): Live playback (`high` / `medium` / `low` quality), comments & gift item display, discovery window (`Followed streams`, `Recommend`, `New`, `Search`), OAuth login, confirmed comment posting, and supported broadcaster live-start notifications (Realtime API)
  - **`All` Tab**: Unified view of active playback/recordings and live followed/supported streamers across platforms (double-click to play)
- **Unified NicoJK-Style Comment Rendering & High-Quality Video**:
  - Uses a **NicoJK-style transparent Win32 overlay** by default on Windows across Niconico, TwitCasting, and Kick (per-comment GDI+ pre-rendered bitmap cache + dirty-row clearing); mpv platforms can also switch back to built-in mpv OSD in Settings (auto-fallback on Linux/macOS)
  - Built-in mpv debanding (`--deband=yes`) and high-quality scaling (`ewa_lanczossharp` / `mitchell`), configurable font, size, and comment FPS (1–240, default 120 FPS)
  - Optional SVP (SmoothVideo Project) frame interpolation support on Windows across Niconico, TwitCasting, and Kick
- **Secure Login & Credential Storage**: Isolated browser profile login or OAuth loopback; sessions and user API keys are encrypted per user (DPAPI on Windows; AES-256-GCM on Linux/macOS).
- **Notifications & Table UX**:
  - Windows standard notifications show the stream thumbnail, automatically falling back to the broadcaster's profile photo and then the app icon; click notifications to start playback
  - Click any column header in any list to sort ascending/descending
  - Japanese and English UI, dark/light themes, UI scaling (100–250%), settings export/import/backup, in-app NG filters, notification sounds, quiet hours, autostart, and sleep prevention.

> A shared setting allows up to 16 concurrent playback and recording tasks. The actual number depends on your computer, network connection, and streaming format.

---

### External Requirements

Prebuilt packages and this repository do not bundle **mpv**, **FFmpeg**, or **SVP**. Install them for your OS (they are auto-detected from standard paths or can be selected in Settings):

- **[mpv](https://mpv.io/installation/)** (required for Niconico and TwitCasting playback)
- **[MPC-BE](https://sourceforge.net/projects/mpcbe/)** (required for Kick playback, Windows only)
- **[FFmpeg](https://ffmpeg.org/download.html)** (required depending on streaming format and for thumbnail/item image generation)
- **Microsoft Edge / Google Chrome / Chromium / Brave** (used for interactive browser login)
- **SVP 4 / madVR** (optional, Windows only; requires SVP and its compatible mpv runtime or MPC-BE filter)

| OS | Example Installation | Settings & Data Directory |
| :--- | :--- | :--- |
| **Windows** | Install `mpv.exe` and `ffmpeg.exe` | `%APPDATA%\NicoLiveViewer` |
| **Linux (Ubuntu/Debian)** | `sudo apt install python3-venv python3-tk mpv ffmpeg` | `~/.config/NicoLiveViewer` |
| **macOS (Homebrew)** | `brew install mpv ffmpeg` | `~/Library/Application Support/NicoLiveViewer` |

---

### Getting Started (Prebuilt Package)

- **Windows**: Extract the entire folder and run `NicoLiveViewer.exe` (keep the `_internal` folder next to the executable).
- **Linux**: Run `./NicoLiveViewer` from the extracted folder.
- **macOS**: Open `NicoLiveViewer.app`.

Open the login window, click **Log in with browser**, complete login and two-step verification in the dedicated browser window, and then close that browser window to save your encrypted session.

---

### Run from Source

Requires Python 3 and Tkinter. Dependencies are pinned in [requirements.txt](requirements.txt).

#### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe launch.py
```

#### Linux / macOS (Bash / Zsh)
```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/python launch.py
```

#### Run Tests
```powershell
# Windows (PowerShell)
$env:PYTHONPATH = 'src;tests'
.\.venv\Scripts\python.exe -m unittest discover -s tests
```
```bash
# Linux / macOS
PYTHONPATH=src:tests ./.venv/bin/python -m unittest discover -s tests
```

---

### Build Executables

- **Windows (`dist/NicoLiveViewer/NicoLiveViewer.exe`)**
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\build-public.ps1
  ```
- **Linux (`dist/NicoLiveViewer/NicoLiveViewer`)**
  ```bash
  bash ./build-linux.sh
  ```
- **macOS Universal 2 (`dist/NicoLiveViewer.app` — Intel & Apple Silicon in one bundle)**
  ```bash
  # Using the official python.org macOS universal2 Python installer produces a single
  # universal2 .app bundle (automatically falls back to native arch on single-arch Python).
  bash ./build-macos.sh
  ```

> These build scripts alone do not complete the preparation of third-party license notices or corresponding source code for redistribution. See the [MIT License](LICENSE) for the application source, and [THIRD_PARTY.md](THIRD_PARTY.md) for dependencies and redistribution notes.

---

### Scheduling & Disclaimer

- The app does not periodically poll broadcast or user status; playback and recording start when a **live-start push notification** arrives. Users and channels added to schedules are followed on your Nico Nico account (removing a schedule does not unfollow them on the site).
- Official keyword and tag searches run daily at 03:00 Japan time (or retry hourly on failure). Scheduled jobs cannot run if notifications are disabled/expired or while the computer is asleep or the app is closed.
- This app is not an official product of Niconico, Kick, or TwitCasting. Use it only with broadcasts you are authorized to watch.
- Kick and TwitCasting support live viewing, comments, and notifications only (recording, VODs/archives, subscriber-only, password-protected, and members-only streams are excluded). Automatic synchronization with Niconico web NG lists and official gift effects are also not included.
