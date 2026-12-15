# 引き継ぎ：ツイキャス対応（2026-12-16）

この文書は、NicoLive Studio にツイキャス（TwitCasting）の視聴機能を足す作業を、別の AI（Meta の Muse）に任せるための引き継ぎです。
最初にこの文書を全部読み、次に調査メモ `docs/twitcasting-research-2026-12-16.md` を全部読んでから作業を始めてください。

## 0. 最初に守ること（必ず読む）

- **ユーザーは日本語で話す。答えも日本語で書く。**
- **Cookie・トークン・パスワードの値を、画面・ログ・コミット・テストに出さない。** 名前と長さだけを出す。パスワードはユーザー本人が入力する。
- **ユーザーのアカウントで書き込むこと（コメント投稿、サポート、アイテム送信など）は、送る前に必ず、送り先と中身をユーザーに確認する。** テストで勝手に投稿しない。
- **受け取るだけの調査でも、他人のユーザー名やコメント本文を記録しない。** 形（キーの名前、件数）だけを記録する。
- **他のツールのコードを写さない。** 参考にしたツール（調査メモ 8 章）は、仕組みを読むだけ。ライセンスがはっきりしないものが多い。
- **ツイキャスのサーバーに負担をかけない。** 一覧の自動更新や、短い間隔でのポーリングはしない（Kick でも同じ方針にした。下の「通信の方針」を参照）。
- **止めてよいのは、自分で起動したプロセスだけ。**
- **既存のニコ生と Kick の機能を壊さない。** 作業のたびに全部のテストを流す。
- コミットはユーザーに頼まれたときだけ。`MPC-BE/`、`madVR/`、`HANDOFF_KICK.md` はコミットしない。
- リポジトリは公開されている。GitHub に上げる前に、追加した行に Cookie の値・トークン・メールアドレス・アカウント名が入っていないかを確かめる。

## 1. プロジェクトの概要

- NicoLive Studio（NicoLiveViewer）は、Python と Tkinter で作った非公式のニコ生ビューワ。Windows 向けが中心で、macOS・Linux 向けのビルドもある。Kick にも対応済み。
- 起動：`python launch.py`（ソースから実行）。同時に 1 つしか起動しない仕組みなので、新しいコードを試すときは、前に起動したアプリを閉じてから起動する。
- テスト：`PYTHONPATH="src;tests" python -m unittest discover -s tests`（2026-12-16 時点で 480 件）。
  - `test_discovery_loading` の `test_cached_images_are_displayed_before_missing_images_are_downloaded` は、全体で流すとタイミング次第で落ちることがある（前からある問題。単体では通る）。
- 作業ブランチ：`feature/kick-viewer`（PR: sukesan666/NicoLiveViewer#1）。ツイキャスは別のブランチ（例：`feature/twitcasting`）を切って作るのがよい。どこから切るかはユーザーに確認する。
- リポジトリにある `mpv.exe` と `ffmpeg.exe` を使う（設定の `player_path` と `ffmpeg_path`）。

## 2. 作るものの範囲

### 作るもの
1. ツイキャスのライブを mpv で再生する（最高画質。合言葉付きは後回しでよい）。
2. コメントをニコ生と同じように映像の上に流す。
3. ギフト（アイテム）を映像の上に表示する。
   - `flowitem` の演出は公式に近い動き（右から左へ流す）にする。
   - それ以外の演出は、アイテムのアイコンを浮かび上がらせる共通の表示にする。
4. 番組を探す一覧（人気・新着・検索）。開いたときと「更新」ボタンのときだけ読む。
5. ログイン（公式 OAuth）と、コメント投稿。
6. サポート中（フォロー中）の人の配信開始の通知。

### 作らないもの（今回は対象外）
- 録画、アーカイブ（録画の再生）、メンバー限定配信。
- 枠（フレーム）アイテムと、`flowitem` 以外の演出を公式どおりに再現すること（調査メモ 7 章の「枠」を参照）。
- アイテムを贈ること、サポートすること。
- 視聴ページ用のトークン（`frontendapi.twitcasting.tv/movies/<id>/token`）の仕組みを真似すること。ログインなしでは 400 になり、真似するのは壊れやすく、利用規約にも近づく。

## 3. 主なファイル（真似する元になるもの）

| ファイル | 役割 | ツイキャスでの使い方 |
|---|---|---|
| `src/nicoview/kick.py` | Kick の通信（API、Pusher、再生、チャット、配信開始の検知） | ツイキャス用に `src/nicoview/twitcasting.py` を新しく作るときの作りの手本 |
| `src/nicoview/kick_ui.py` | Kick タブ、フォロー中、番組を探す、投稿ウィンドウ | ツイキャスのタブと「番組を探す」の手本 |
| `src/nicoview/kick_overlay.py` | Kick のコメントとスタンプの描画（MPC-BE 用の別ウィンドウ） | ツイキャスは mpv を使うので、これは使わない |
| `src/nicoview/assets/comments.lua` | mpv の中でニコ生のコメントを流すスクリプト（`nico-comment`、`nico-config`、`nico-clear` を受け取る） | ツイキャスのコメントもこれで流す。アイテムの表示はここに足すか、別のスクリプトにする |
| `src/nicoview/playback.py` | mpv の起動引数 | ツイキャスでは URL と Cookie の渡し方が違う（下の 5 章） |
| `src/nicoview/player_ipc.py` | mpv との IPC | コメントやアイテムを mpv に送るときに使う |
| `src/nicoview/worker.py` | ニコ生の再生とコメントの流し込み | 参考にする。ニコ生は mpv の標準入力に映像を流し込んでいるが、ツイキャスは URL を直接渡せる |
| `src/nicoview/studio_ui.py` | メイン画面。プラットフォームのタブ（`platform_book`：「全部」「ニコ生」「Kick」）、イベントの処理、Kick の再生・通知・報酬 | ツイキャスのタブを足し、「全部」タブに再生中のツイキャスを混ぜる |
| `src/nicoview/settings.py` / `settings_ui.py` | 設定の既定値・検証・設定画面 | ツイキャスの設定を足す |
| `src/nicoview/i18n.py` | 英語の訳 | 画面に出す日本語の文言は、すべて英訳を足す |
| `tests/test_kick.py` ほか | テスト | ツイキャス用のテストを `tests/test_twitcasting.py` などに作る |

## 4. ツイキャスについて分かっていること（要点）

詳しくは調査メモを読むこと。ここには、作業に直接効く事実だけをまとめる。

- **再生**：`GET https://twitcasting.tv/streamserver.php?target=<ユーザー>&mode=client&player=pc_web`（ログイン不要）。
  - `movie.id` と `movie.live` が返る。`tc-hls.streams` の `high` / `medium` / `low` が HLS（fMP4）。
  - high は区切りが 8 秒と長い（遅れが大きい）。medium・low は 2 秒。どれを既定にするかは試して決める。
  - `llfmp4`（WebSocket）と `webrtc` は mpv で再生できない。
- **コメント**：`POST https://twitcasting.tv/eventpubsuburl.php`（フォーム：`movie_id`）で WebSocket の URL が返る。視聴ページはその URL に `&gift=1` を付けてつなぐ。ログイン不要。
  - 届く形：`type: "comment"`（`id`, `message`, `createdAt`, `author`, `isAnonymous`, `numComments`）、`type: "gift"`、`type: "poll_status_update"`（アンケート）。
- **ギフト**：`item` に `name`, `image`, `effectCommand`, `showsSenderInfo`。名前が空のギフト（コインの種、演出だけの知らせ）は表示しない。
- **`flowitem(画像の名前, 時間ms, 個数, 開始番号, コマ数)`**：画像は `<名前>_<番号>.png`（1 から）。画面を 9 段に分け、空いている段に右から左へ流す。流れる時間は 0.5〜2 倍でばらつかせる（調査メモ 7 章）。
- **公式 API v2**：ベース `https://apiv2.twitcasting.tv`、ヘッダー `X-Api-Version: 2.0`、ほとんど 60 回 / 60 秒。
  - 一覧：`GET /search/lives?type=recommend|new|word|tag|category&lang=ja`。
  - コメント投稿：`POST /movies/:id/comments`（1〜140 文字、Bearer トークン）。
  - 配信開始：`wss://realtime.twitcasting.tv/lives`（全体の新着ライブが流れる、1 トークン 5 接続まで）。
  - ログイン：OAuth2 の Implicit（`response_type=token`）。ClientSecret は配布する exe に入れない。

## 5. つまずきやすい点（試作で分かったこと）

- **mpv に HLS の URL を渡しただけでは再生できない。** プレイリストを読んだときに付く Cookie（`lvhls_ssid_<番組ID>`）がないと、映像の部分が 401 になる。
  - mpv の `--cookies=yes` では足りなかった。
  - アプリでプレイリストを 1 回読んで Cookie を受け取り、`--http-header-fields=Cookie: lvhls_ssid_<番組ID>=<値>` で mpv に渡すと再生できた。**この値はログに出さない。**
  - 長時間再生したときに Cookie が切れるかは未確認。切れるなら、Kick の自動復帰（`KickPlayer` の `_guard_loop`）と同じように、開き直す仕組みを作る。
- **mpv に画像を重ねるには `overlay-add` を使う。**
  - 画像は ffmpeg で BGRA の生データに変換し、アルファを掛け合わせて（premultiplied）からファイルに書く。そうしないと縁が汚くなる。
  - 試作は `overlay-add` を 1/30 秒ごとに呼び直して位置を動かして動いた。`overlay-add` の id は 0〜63 の範囲で使い回す。
- **streamlink は HLS の中の `preroll-` で始まる部分を捨てている。** mpv で配信の頭に別の映像が出るなら、同じ扱いを考える（コードは写さない）。
- **ギフトはまとめて届くことがある**（WebSocket の 1 つの知らせに配列で入る）。

## 6. 通信の方針（Kick と同じ）

- 一覧は自動で更新しない。開いたときと「更新」ボタンのときだけ読む。
- 再生中の確認は、30 秒に 1 回程度の軽いものまで。
- 再接続は、間隔を広げながら行う（例：2 秒から最大 60 秒）。
- 配信開始の通知は、プッシュ型（Realtime API）を基本にする。ポーリングにする場合は、ユーザーに間隔を確認する。
- 公式 API の残り回数（`X-RateLimit-Remaining`）を見て、0 に近づいたら止まる。

## 7. 作業の順番と、終わりの条件

段階ごとに、ユーザーに報告して確認をもらってから次へ進む。

### 第 1 段階：再生とコメント（難しさ 3）
- ユーザー名か URL（`https://twitcasting.tv/<ユーザー>`）を入れると、mpv で再生が始まる。
- コメントが、ニコ生と同じ見た目で流れる（`comments.lua` を使う）。
- 配信が終わったら、そのことが分かる（`streamserver.php` の `movie.live` が false になる、または WebSocket が閉じる）。
- メイン画面に「ツイキャス」タブを足し、「全部」タブにも再生中のツイキャスが出る。
- 終わりの条件：実際の配信で、映像とコメントが 10 分以上止まらずに出る。テストが全部通る。

### 第 2 段階：アイテムの表示（難しさ 5）
- ギフトが届いたら、`flowitem` は帯の画像を右から左へ流し、それ以外はアイコンを浮かび上がらせる。
- 画像はキャッシュする（同じ画像を何度も取りに行かない）。
- 設定で、アイテムの表示をオフにできる。
- 終わりの条件：実際の配信で、ギフトが届いたときに表示される（ギフトはたまにしか来ないので、受け取るだけで待つ）。

### 第 3 段階：番組を探す（難しさ 4）
- 公式 API の `search/lives` で、おすすめ・新着・キーワード検索を出す。ダブルクリックで再生。
- 公式 API を使うには ClientID が要る。アプリの登録はユーザーにやってもらう（開発者ページ `https://twitcasting.tv/developer.php`）。登録に必要な情報（コールバック URL など）をユーザーに伝える。

### 第 4 段階：ログインとコメント投稿（難しさ 6）
- Implicit でトークンを受け取る。PC の中で受け取る方法（ローカルのポートで待つ、など）を決めて、ユーザーに確認してから作る。
- トークンは、Kick の `KickSessionStore` と同じように、アプリの保存場所に安全に保存する（Windows では DPAPI など、今の作りに合わせる）。
- コメント投稿のウィンドウを作る。**実際に投稿して確かめるときは、送り先と中身をユーザーに確認してから 1 回だけ送る。**

### 第 5 段階：配信開始の通知（難しさ 6）
- 方式は決まっている（調査メモ 9 章）。公式 Realtime API に 1 本つなぎ、サポート中の人だけを拾う。つなぎ直したときだけ `search/lives?type=new&limit=100` で取りこぼしを拾う。
- WebHook、ブラウザのプッシュ通知（FCM）、`latest-movie` の真似、短い間隔のポーリングは使わない（理由は調査メモ 9.1）。
- 作る前に、Realtime API に 1 分あたり何件流れてくるかを、受け取るだけで 10 分ほど測ってユーザーに報告する（見積もりは 1 分に 10〜44 件）。
- 通知はトーストで出し、クリックで再生できるようにする（Kick の `nicoview://kick/<slug>` と同じ仕組みを、`nicoview://twitcasting/<ユーザー>` のように足す）。

## 8. 報告のしかた

- 段階ごとに、やったこと、実物で確かめたこと、確かめていないことを分けて書く。
- 確かめていないことを「できた」と書かない。
- テストの件数と、落ちたテストの名前を書く。
- ユーザーの判断が要ることは、最後に 1 つの質問にして聞く。

## 9. 関連する文書

- 調査メモ：`docs/twitcasting-research-2026-12-16.md`（API、視聴ページの仕組み、利用規約、既存のツール、アイテム表示の試作、参考にしたもの）
- Kick の仕様書：`docs/kick-viewer-spec-2026-12-14.md`（タブやバッジなど、画面の決まりの参考）
- Kick の引き継ぎ：`HANDOFF_KICK.md`（作業の注意。一部の内容は古い）
