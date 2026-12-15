# ツイキャス対応の調査（2026-12-16）

ツイキャス（TwitCasting）のライブを、Kick と同じように「再生＋コメント＋配信開始通知」で扱えるかを調べた結果。
コードはまだ書いていない。

調べ方:
- 公式 API v2 のドキュメント（https://apiv2-doc.twitcasting.tv）を読んだ。
- 視聴ページ（`https://twitcasting.tv/<ユーザー>`）が使っている仕組みを、配信中の 1 番組で、ログインなし・受け取るだけで確かめた（書き込みなし、ユーザー名は記録していない）。
- 利用規約（https://twitcasting.tv/indexlicense.php、英語版）を読んだ。日本からの利用には日本語版が優先されると書かれており、日本語版は未読。

## 1. 公式 API v2

- ベース URL `https://apiv2.twitcasting.tv`、ヘッダー `X-Api-Version: 2.0`。
- 開発者ページでアプリを登録し、ClientID と ClientSecret をもらう。
- 認証
  - ユーザーとしての呼び出し: OAuth2 の `Authorization: Bearer <token>`。
    - サーバー向けの Authorization Code（ClientSecret が必要）と、アプリ向けの Implicit（ClientSecret 不要、トークンは URL の `#` 以降で返る）がある。
    - トークンの有効期限は 180 日（15552000 秒）。リフレッシュトークンはない。
  - アプリとしての呼び出し: `Authorization: Basic base64(ClientID:ClientSecret)`（WebHook 用）。
  - ClientSecret は第三者に漏らさないようにと書かれている。配布するデスクトップアプリには埋め込めないので、使うなら Implicit。
- 回数制限: ほとんどの API が 60 回 / 60 秒（サポーター一覧系は 30 回）。超えると HTTP 403、エラー 2000。残り回数は `X-RateLimit-Remaining` で分かる。
- このアプリで使いそうなもの

| 用途 | API | メモ |
|---|---|---|
| ユーザー情報・配信中か | `GET /users/:id` | `is_live`, `last_movie_id` |
| 今の配信 | `GET /users/:id/current_live` | 配信していなければ 404 |
| 番組情報 | `GET /movies/:id` | `title`, `subtitle`（テロップ）, `category`, `is_protected`（合言葉）, `is_membership`（メンバー限定）, `hls_url`, `current_view_count` |
| サムネイル | `GET /users/:id/live/thumbnail` | 認証なし・回数制限なし |
| コメント取得 | `GET /movies/:id/comments` | 最大 50 件ずつ。リアルタイム用ではない（ポーリングになる） |
| コメント投稿 | `POST /movies/:id/comments` | 1〜140 文字。同じ文の連投や送りすぎはエラー |
| ギフト | `GET /gifts?slice_id=` | 自分宛てのギフト（配信者向け） |
| 検索 | `GET /search/lives?type=new\|recommend\|tag\|word\|category&lang=ja` | 人気・新着一覧に使える。最大 100 件 |
| カテゴリ | `GET /categories?lang=ja` | |
| 配信開始のリアルタイム通知 | `wss://realtime.twitcasting.tv/lives` | 全体の新着ライブが流れてくる。1 トークン 5 接続まで |
| WebHook | `POST /webhooks`（livestart / liveend など） | 受け取る公開サーバーが必要。デスクトップアプリ単体では使えない |

- API でできないこと: フォロー中（サポート中）の人の一覧は取れる（`/users/:id/supporting`、30 回/分、20 件ずつ）が、「フォロー中の人の配信開始」だけを知らせる仕組みはない。

## 2. 視聴ページの仕組み（実物で確認）

### 再生
- `GET https://twitcasting.tv/streamserver.php?target=<ユーザー>&mode=client&player=pc_web`
  - ログインなしで、`movie.id` と `movie.live`（配信中か）と、配信の URL 一式が返る。
  - `tc-hls.streams` に `high` / `medium` / `low` の HLS（fMP4）がある。
    - URL に署名や期限は付いていなかった（Kick と違い、途中で URL が切れる心配は少ない）。
    - 確認した番組では、high は 8 秒区切り、medium と low は 2 秒区切りだった。high の遅れは大きめになる。
    - mpv はそのまま再生できる形式（`#EXT-X-MAP` 付きの fMP4 HLS）。
  - ほかに低遅延の `llfmp4`（WebSocket で fMP4 を流す）と `webrtc` があるが、mpv では再生できない。
  - `dvr.hls`（追っかけ再生）はログインなしでは 403。
- 合言葉付き・メンバー限定の配信は、視聴ページでも合言葉やログインが必要（この調査では試していない）。

### コメント
- `POST https://twitcasting.tv/eventpubsuburl.php`（フォーム: `movie_id`）で、WebSocket の URL が返る（ログインなしで可）。
- 視聴ページは、その URL に `gift=1` を付けてつなぐ。
- 45 秒つないで 15 件届いた。届いたのはすべて `type: "comment"` で、中身は次のとおり。
  - `id`, `message`, `createdAt`, `author`（`id`, `name`, `screenName`, `profileImage`, `grade`）, `isAnonymous`, `numComments`
- ギフト（`type: "gift"` と思われる）は、この 45 秒には来なかったので形は未確認。

### タイトルや視聴者数
- 視聴ページは `frontendapi.twitcasting.tv/movies/<id>/status/viewer` を一定間隔で読んでいる（トークンが必要。ログインなしでのトークン取得は 400 になり、取り方は未確認）。
- タイトルやテロップは公式 API の `GET /movies/:id` でも取れる。

## 3. 利用規約で気をつけること

- 英語版の「Safety」2 項: 自動化された手段（ボット、スクレイパーなど）で、許可なく情報を集めたりアクセスしたりしてはいけない、という趣旨。
- 同 11 項: サービスに負担をかける行為の禁止。
- 録画やコメントの保存について、特別な条項は見つからなかった。
- サードパーティの視聴アプリについて、許可も禁止も書かれていない。
- 公式 API には別の利用規約ページがなく、守るべきことは回数制限と ClientSecret の扱いだけが書かれている。

→ 視聴ページの非公式な仕組み（`streamserver.php`、`eventpubsuburl.php`）を使うと、Kick と同じく「非公式経路」になる。
人が 1 番組を見るのに使う範囲（再生 1 本とコメント 1 本）なら負荷は視聴ページと同じだが、一覧の定期取得などの自動収集は避けたほうがよい。
一覧や配信開始の検知は、公式 API を使うのが安全。

## 4. このアプリでの対応案

| 機能 | 使うもの | 公式 / 非公式 |
|---|---|---|
| 再生 | `streamserver.php` の `tc-hls`（high を既定）を mpv で再生 | 非公式（公式 API の `hls_url` も使える場合は優先） |
| コメント | `eventpubsuburl.php` の WebSocket を受け取り、今のコメント表示に流す | 非公式 |
| コメント投稿 | 公式 API `POST /movies/:id/comments`（OAuth のトークンが必要） | 公式 |
| 人気・新着一覧 | 公式 API `GET /search/lives`（開いたときと「更新」ボタンだけ） | 公式 |
| 配信開始の通知 | 公式 Realtime API（全体の新着ライブ）を受け取り、サポート中の人だけを拾う | 公式・プッシュ型 |
| ログイン | 公式 OAuth（Implicit）でトークンをもらう。ClientSecret は使わない | 公式 |

- 公式 API を使うには、アプリを 1 つ登録して ClientID をもらう必要がある（ユーザーの作業）。
  - Implicit を使うため、コールバック URL をどうするかを決める必要がある（ローカルで受け取る、ブラウザから URL を貼ってもらう、など）。
- 配信開始の通知は、Realtime API の新着ライブの量がどのくらいかを、実際に確かめてから決める（全体の新着がすべて流れてくるため）。
- 再生とコメントは mpv で、ニコ生と同じ流れ方にできる見込み（Kick のような MPC-BE 専用ではなくてよい）。

## 5. まだ分かっていないこと

- ギフトの WebSocket 上の形。
- 合言葉付き・メンバー限定配信の扱い（対象外にするかどうか）。
- Realtime API で 1 分あたりに届く新着ライブの数。
- 日本語版の利用規約の内容。
- `frontendapi` のトークンの取り方（タイトルや視聴者数の更新に使うなら）。

## 6. 既存のツールの作り（GitHub で読んだもの）

コードは読んだだけで、写していない。ライセンスがはっきりしないものも多いので、作るときは仕組みだけを参考にする。

| ツール | 種類 | 再生 | コメント | 配信中かの判定 | ログイン |
|---|---|---|---|---|---|
| [actlaboratory/TCV](https://github.com/actlaboratory/TCV)（Python、2026-11 更新） | 読み上げ向けのツイキャス閲覧ソフト。いちばん近い | なし（ブラウザで開く） | 公式 API `GET /movies/:id/comments` を `slice_id` 付きでポーリング | 公式 API `GET /users/:id` の `is_live` と `last_movie_id` | 公式 OAuth の Implicit。ローカルのポート（9338）で受け取る |
| 同上 | | | ギフトとアンケートは `eventpubsuburl.php` の WebSocket で受け取る | | |
| [streamlink の twitcasting プラグイン](https://github.com/streamlink/streamlink/blob/master/src/streamlink/plugins/twitcasting.py) | 再生 | `streamserver.php` の `llfmp4`（WebSocket）を優先、次に `tc-hls` の high / medium / low | なし | `streamserver.php` の `movie.live` | なし（合言葉は `word=md5(合言葉)` を URL に付ける） |
| [yt-dlp の twitcasting](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/twitcasting.py) | 再生・保存 | 同上。合言葉も同じ形 | なし | `POST https://frontendapi.twitcasting.tv/watch/user/<id>` の `is_live` | 合言葉はフォームで送る |
| [jzhang046/croned-twitcasting-recorder](https://github.com/jzhang046/croned-twitcasting-recorder)（Go） | 自動録画 | `streamserver.php` | なし | cron で決めた間隔ごとに `streamserver.php` を確認（ポーリング） | なし |

分かったこと:
- **再生**: どのツールも `streamserver.php` を使っている。この方法が事実上の標準。
  - streamlink は、HLS の中の `preroll-` で始まる部分（配信前に流れる映像）を捨てている。mpv で再生するときも、最初に別の映像が流れる可能性がある。
  - 合言葉付きの配信は、`word=md5(合言葉)` を URL に付ければ再生できる。
- **コメント**:
  - TCV は公式 API のポーリングで取っている（1 分 60 回の制限内）。
  - 視聴ページと同じ `eventpubsuburl.php` の WebSocket なら、ポーリングせずに受け取れる（この調査で確認済み）。
- **ギフトの形**（TCV のコードから）: WebSocket で `type: "gift"` として届く。
  - `item.name`、`item.image`、`item.effectCommand`、`sender.id`、`sender.screenName`、`sender.name`。
  - 名前が空のものは「コインの種」（`icon_incentive_coin.png`）か、演出だけの通知（`effectCommand` が `embeddeditem(` で始まる）なので、読み飛ばしている。
  - ほかに `poll_status_update`（アンケート）も届く。
- **配信開始の通知**: 調べた範囲では、どのツールもフォロー中の人の配信開始をプッシュでは受け取っていない。TCV は 1 人を見続ける作り、録画ツールはポーリング。
  - 軽い確認には `POST frontendapi.twitcasting.tv/watch/user/<id>`（`is_live` だけ返る）が使われている。

## 7. アイテム（ギフト）表示の確認（実物で確認）

### 届くギフトの形
人気の配信 12 本のコメント用 WebSocket を、受け取るだけで 5 分つないだら、ギフトが 19 件届いた（ユーザーの情報は記録していない）。
- `type: "gift"`。中身は `id`, `createdAt`, `message`, `plainMessage`, `isPaidGift`, `score_items`, `item`, `sender`。
  - `sender` は `id`, `name`, `screenName`, `profileImage`, `grade`。
  - `item` は `name`, `image`（アイコン画像の URL）, `detailImage`, `effectCommand`（演出の指示）, `showsSenderInfo`。
- 例:
  - お茶ｘ10: `effectCommand` は `flowitem("https://twitcasting.tv/img/anim/anim_tea_10.winter", 3000, 1, 5, 5)`
  - お茶: `effectCommand` は空（演出なし。アイテムの説明にも「エフェクトはありません」とある）
  - 延長応援コイン: `flowitem(".../img/anim/cp_h24cas_coin", 3000, 1, 0, 2);`
- アイテムのアイコンは 114×114 の PNG。ログインなしで取れる（`https://twitcasting.tv/img/item_*.png`）。

### 演出の仕組み
- 演出は映像の中には入っていない。視聴ページが、映像の上の iframe（`/mwebanimation.php`、`ItemEffect.js`）に `effectCommand` を渡して描いている。
- 演出の種類は 30 近くある: `flowitem`, `flowitemwithsteam`, `flowspecialitem`, `fuwafuwa`, `clap`, `cracker`, `fireworks`, `dropcoin`, `dropcircle`, `droprect`, `droprecttext`, `droptext`, `fallingitem`, `fallingleaf`, `balloon`, `snow`, `sakura`, `rain`, `shootingstar`, `stampitem`, `imageitem`, `rareitem`, `frameitem` など。
- いちばん多い `flowitem(画像の名前, 時間ms, 個数, 開始番号, コマ数)` の動き（`ItemEffect.js` を読んで確認）:
  - 画像は `<名前>_<番号>.png`（番号は 1 から。コマ数が 0 ならそのままの名前）。お茶ｘ10 は `_1`〜`_5`、延長応援コインは `_1`〜`_2` があった。高さ 74 px の横長の画像（お茶が何杯も並んだ帯など）。
  - 画面を 9 段に分けた空いている段を選び、右端から左端の外まで流す。流れる時間は「時間」の 0.5〜2 倍でばらつかせる。
  - 「個数」の数だけ、少しずつ時間をずらして流す。

### mpv での表示（試作で確認）
- 試作の mpv スクリプトで、mpv の `overlay-add`（画像を映像の上に重ねる機能）を使って、実際のツイキャスの配信の上に表示できた。
  - アイコンを下から浮かび上がらせる表示と、`flowitem` の帯画像を右から左へ流す表示の両方を試した。
  - 画像は ffmpeg で、アルファを掛け合わせた BGRA の生データに変換して渡す（mpv の決まり）。
- mpv でツイキャスを再生するときの注意（試作で分かった）:
  - プレイリストを読んだときに付く Cookie（`lvhls_ssid_<番組ID>`）がないと、映像の部分が 401 になって再生できない。
  - mpv の `--cookies=yes` では足りなかった。アプリでプレイリストを 1 回読んで Cookie を受け取り、`--http-header-fields=Cookie: ...` で mpv に渡すと再生できた。
- 公式とまったく同じにはならないもの:
  - `flowitem` 以外の演出（花火、紙吹雪、ふわふわ、雪など）は、それぞれ動きを作る必要がある。最初は `flowitem` だけ公式どおりに動かし、ほかはアイコンを浮かび上がらせる共通の表示にするのが現実的。

### 枠（フレーム）アイテム
- 「おしゅしだよフレーム」などの枠は、映像と同じ大きさの PNG（中央が透けたもの）を映像の上に重ねるだけなので、表示は `overlay-add` でできる。
- ただし、今かかっている枠の URL は、視聴ページが定期的に読む `frontendapi.twitcasting.tv/movies/<id>/status/viewer` の `movie.frame` にしか入っていない。
  - この読み込みには専用のトークンが要り、ログインなしで取ろうとすると 400 になった。視聴ページはページ用の ID を付けて取っている。真似するのは壊れやすく、利用規約の「許可のない自動アクセス」にも近いので避ける。
- 枠のギフトの知らせ（WebSocket）に枠の画像が入っているかは未確認（5 分の受信では枠のギフトが来なかった）。
- 対応するときは、`flowitem` とアイコン表示を先に作り、枠は後回しにする。

## 8. 参考にしたもの

コードは読んだだけで、写していない（ライセンスがはっきりしないものが多い）。

### 中身を読んだアプリ・ツール
| 名前 | 何のツールか | 参考にしたところ |
|---|---|---|
| [actlaboratory/TCV](https://github.com/actlaboratory/TCV) | ツイキャス閲覧支援ソフト（Python、読み上げ向け） | 公式 API でのコメント取得、Implicit でのログイン（ローカルのポートで受け取る）、ギフトとアンケートの WebSocket、ギフトの中身（`item`、`sender`、名前が空のギフトの読み飛ばし） |
| [streamlink の twitcasting プラグイン](https://github.com/streamlink/streamlink/blob/master/src/streamlink/plugins/twitcasting.py) | 配信の再生ツール | `streamserver.php` の使い方、画質の優先順位、合言葉（`word=md5(合言葉)`）、配信前の映像（`preroll-`）を捨てる処理 |
| [yt-dlp の twitcasting](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/twitcasting.py) | 配信・録画の保存ツール | 合言葉の扱い、`frontendapi.twitcasting.tv/watch/user/<id>` での配信中かの確認 |
| [jzhang046/croned-twitcasting-recorder](https://github.com/jzhang046/croned-twitcasting-recorder) | 自動録画ツール（Go） | 配信中かを一定間隔で確かめる作り（ポーリング） |

### 名前と説明だけ見たもの（中身は未読）
- [Ryohei0Otsuka/caspulse](https://github.com/Ryohei0Otsuka/caspulse)：ローカルで動くツイキャスビューアー（コメントや盛り上がりを可視化）
- [mu5dvlp/comment-analyzer](https://github.com/mu5dvlp/comment-analyzer)：YouTube・ツイキャスのコメントをリアルタイムで取って分析するデスクトップツール
- [HoloArchivists/TwcLazer](https://github.com/HoloArchivists/TwcLazer)、[prinsss/twitcasting-recorder](https://github.com/prinsss/twitcasting-recorder)：録画ツール
- [tauto1127/TwitcastingCommentViewer](https://github.com/tauto1127/TwitcastingCommentViewer)、[er072391/Twitcasting_CommentViewer_forLinux](https://github.com/er072391/Twitcasting_CommentViewer_forLinux)、[ryujimiya/TwcasChatListen](https://github.com/ryujimiya/TwcasChatListen)：コメントビューアー（どれも更新が止まっている）
- [sokomin/TwicasAutoAlert](https://github.com/sokomin/TwicasAutoAlert)：配信開始の通知ツール

### ツイキャス公式の資料
- [API v2 ドキュメント](https://apiv2-doc.twitcasting.tv)、[API の案内](https://twitcasting.tv/indexapi.php)、[開発者ページ](https://twitcasting.tv/developer.php)、[API の変更履歴（GitHub）](https://github.com/twitcasting/PublicApiV2)
- [利用規約（英語版）](https://twitcasting.tv/indexlicense.php)

### 視聴ページで読んだもの
- 視聴ページのスクリプト `https://twitcasting.tv/js/v1/PlayerPage2.js`：コメント用 WebSocket（`eventpubsuburl.php`）、視聴者用の状態（`status/viewer`）、枠（`frame`）の受け渡し
- 演出のスクリプト `https://twitcasting.tv/js/v1/ItemEffect.js`（`/mwebanimation.php` から読み込まれる）：演出の種類と `flowitem` の動き
- `https://twitcasting.tv/streamserver.php`、`https://twitcasting.tv/eventpubsuburl.php`、`https://frontendapi.twitcasting.tv/item_box/<id>`：実際に呼んで、返ってくる形を確かめた

## 9. 配信開始の通知の受け取り方（詳しい分析、2026-12-16）

ログインせず、受け取るだけで確かめた。公式 API は ClientID がないので、ドキュメントを読んだだけ。

### 9.1 候補ごとの比較

| 方式 | 仕組み | 必要なもの | 遅れ | ツイキャスへの通信 | 判定 |
|---|---|---|---|---|---|
| A. 公式 Realtime API | `wss://realtime.twitcasting.tv/lives` に 1 本つなぐと、全体の新着ライブ（中身は Search Live Movies の `movie` と同じ形）が流れてくる。サポート中の人だけ拾う | ユーザーのアクセストークン（`Authorization` ヘッダーか `?token=`）。1 トークン 5 接続まで | ほぼなし | つなぎっぱなしの 1 本だけ | **本命** |
| B. 公式 WebHook | 配信者ごとに `livestart` / `liveend` を登録し、ツイキャスがこちらに POST してくる | アプリの ClientSecret（Basic 認証）と、インターネットから届く公開サーバー | ほぼなし | なし | 配る exe 単体では使えない（秘密の鍵を配れない、公開サーバーがない） |
| C. 公式 `current_live` を順に確認 | `GET /users/:id/current_live` をサポート中の人ごとに呼ぶ | アクセストークン | 確認の間隔しだい | 人数 × 回数。60 回 / 60 秒の制限 | 補助用（取りこぼしの確認）だけ |
| D. ブラウザのプッシュ通知 | サイトに `firebase-messaging-sw.js` と `manifest.json`（`gcm_sender_id`）がある。古い FCM 方式 | Google の FCM に、Chrome のふりをして登録する必要がある | ほぼなし | なし | 使わない。ログインなしのページには登録する処理が見つからず、ニコ生のような標準の Web Push（VAPID）ではないので、Mozilla のプッシュサービスでは受け取れない。真似ると壊れやすい |
| E. 視聴ページと同じ確認 | オフラインの視聴ページは `frontendapi.twitcasting.tv/users/<id>/latest-movie` を 4 秒ごとに読んでいる（`PlayerPage2.js`） | ページ用のセッション ID（ログインなしでは 400 になった） | 4 秒 | 人数 × 4 秒ごと | 使わない（量が多すぎる、真似が要る） |
| F. `watch/user` / `streamserver.php` | ログインなしで配信中かが分かる（`is_live`、`movie.live`） | なし | 確認の間隔しだい | 人数 × 回数 | 使わない。`watch/user` は返事に `"interval":1800`（30 分）を返しており、頻繁に呼ぶ想定ではない |

### 9.2 Realtime API の量の見積もり
- 番組 ID は全体で 1 つずつ増える連番なので、配信中の 60 番組の「ID と開始時刻」から、1 分あたりに作られる番組の数を見積もった。
  - 23 時台：1 分あたり約 44 件。1 時台：約 26〜32 件。3〜4 時台：約 10〜13 件。
  - この数には、非公開や合言葉付きの番組も入っている可能性があるので、Realtime に流れる数はこれ以下のはず。
  - 夜のいちばん多い時間（20〜23 時）は確かめていないが、1 分に 100 件を大きく超えることはなさそう。
- 1 件は 1〜2 KB ほどの JSON なので、多くても 1 分に 200 KB 程度。アプリの負担にもツイキャスの負担にもならない量。

### 9.3 おすすめの作り
1. ログインしたら、サポート中の一覧（`GET /users/:自分/supporting`、20 件ずつ、30 回 / 60 秒）を読む。読み直すのは、起動・ログイン・「更新」ボタンのときだけ。
2. Realtime API に 1 本つなぎ、流れてきた `broadcaster.id`（または `movie.user_id`）がサポート中の一覧にあれば、配信開始として通知する。
3. 接続が切れたら、間隔を広げながらつなぎ直す（Kick の `KickLiveWatcher` と同じ）。
4. つなぎ直したとき（最初の接続を除く）だけ、`GET /search/lives?type=new&limit=100&lang=ja` を 1 回読んで、切れていた間に始まったサポート中の人を拾う（Kick の「つなぎ直したときの読み直し」と同じ考え。5 分に 1 回まで）。
   - 100 件は、上の見積もりで 2〜10 分ぶん。それより長く切れていたときは、サポート中の人だけ `current_live` で確かめる（60 回 / 60 秒を超えないように間を空ける）。
5. 配信終了は、Realtime では届かない。再生中の番組は第 1 段階の仕組み（`movie.live`、WebSocket が閉じる）で分かる。一覧の「配信中」の表示は、Realtime で始まった人を、次の「更新」まで配信中として扱う程度でよい。

### 9.4 まだ確かめていないこと（ClientID ができたら確かめる）
- Realtime API に、本当に 1 分あたり何件流れてくるか（夜の多い時間も）。
- 合言葉付き・メンバー限定・限定公開の配信が Realtime に流れるか。
- `type=new` の検索に、日本語以外の配信者が入るか（`lang` は `ja` だけ対応）。
- Realtime の接続が、どのくらいの頻度でサーバーから切られるか。
