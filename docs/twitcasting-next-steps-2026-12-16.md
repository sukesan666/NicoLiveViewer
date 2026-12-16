# ツイキャス対応：残りの作業の設計と引き継ぎ（2026-12-16）

次に作業する人（AI を含む）向けの文書。最初に「1. 今の状態」と「2. 守ること」を読むこと。
詳しい仕組みは次の 3 つにある。

- [twitcasting-research-2026-12-16.md](twitcasting-research-2026-12-16.md)：ツイキャスの仕様の調査（API、再生、コメント、アイテム、配信開始の検知）
- [twitcasting-handoff-2026-12-16.md](twitcasting-handoff-2026-12-16.md)：最初の実装（第 1〜5 段階）の引き継ぎ
- `twitcasting-work-memo-2026-12-16.md`：Muse による第 1〜5 段階の作業メモ（未コミット、作業フォルダにある）

## 1. 今の状態

ブランチ `feature/twitcasting`（手元だけ、GitHub には未 push）。main から分岐。

| コミット | 内容 |
|---|---|
| `19c8ffa` | Muse：再生、コメント、アイテム、番組を探す、ログイン、通知（第 1〜5 段階） |
| `3333673` | バグ修正 6 件：`c:` / `g:` 付きの配信者 ID、mpv の窓を閉じたら止める、待機状態からの復帰、流れるアイテムの画像の選び方、ログインのキャンセル、つなぎ直しの取りこぼし |
| `be8b4fe` | ツイキャスタブをニコ生タブと同じ並びにした（ログイン窓・投稿窓・音量・消音） |

テスト：`PYTHONPATH="src;tests" python -m unittest discover -s tests` で 543 件中 542 件が通る。
落ちる 1 件（`test_cached_images_are_displayed_before_missing_images_are_downloaded`）は前からタイミング次第で落ちるもので、ツイキャスとは関係ない。

### 実物で動くと確かめたもの（ログインなし）
- `streamserver.php` から HLS を取り、mpv で最高画質を再生（Cookie `lvhls_ssid_<movieid>` を `--http-header-fields` で渡す）
- コメントの受信と、ニコ生風に流す表示
- ギフトの受信と、アイコンが浮かび上がる表示
- `c:` 付きの配信者 3 人の配信 URL と Cookie の取得

### まだ実物で確かめていないもの
- ClientID が要るもの全部：番組を探す、ログイン、コメント投稿、配信開始の通知、Realtime API の量
- 流れるアイテム（`flowitem`、お茶の帯など）の実配信での表示
- 10 分以上の連続再生、Cookie の長時間の有効性、自動復帰
- mpv の窓を閉じたら止まること、待機状態からの復帰（テストのみ）
- 音量・消音のスライダーが実際の mpv に効くこと（テストのみ）
- コメント投稿窓の見た目（ログインが要るため、テストのみ）
- トーストのクリックで再生（`nicoview://twitcasting/<user>` の仕組みはある）

## 2. 守ること

- 報告は日本語。「やったこと／実物で確かめたこと／確かめていないこと」を分けて書く。
- Cookie、トークン、パスワード、ClientID、ClientSecret の値は、画面・ログ・コミット・テストに出さない（名前と長さだけ）。
- ClientSecret は exe に入れない。チャットにも貼らせない。
- 本人のアカウントでの書き込み（コメント投稿など）は、送る前に送り先と本文を本人に確認する。テストで勝手に投稿しない。
- 受信だけの調査でも、他人のユーザー名やコメント本文を記録しない（形と件数だけ）。
- 他のツールのコードを写さない（仕組みを読むだけ）。
- ツイキャスに負担をかけない。一覧の自動更新や短い間隔のポーリングはしない。読み直しは、起動・ログイン・「更新」ボタン・つなぎ直したとき（5 分に 1 回まで）だけ。
- 止めてよいのは、自分で起動したプロセスだけ。
- 既存のニコ生・Kick を壊さない。作業のたびにテストを流す。
- コミットは頼まれたときだけ。`MPC-BE/`、`madVR/`、`HANDOFF_KICK.md`、`docs/kick-remaining-design-2026-12-16.md` はコミットしない。
- push の前に、追加した行に秘密情報やメールアドレスがないか調べる（リポジトリは公開）。

## 3. 本人にやってもらうこと（ほかの作業の前提）

ClientID の登録。手順は Muse の作業メモの「本人がやる ClientID 登録手順」にある。要点：

1. `https://twitcasting.tv/developer.php` でアプリを登録する。
2. Callback URL は `http://127.0.0.1:49321/twitcasting/callback`（ログイン窓にも表示している）。
3. Scope は書き込み可（Write）。
4. ClientID と ClientSecret を「番組を探す」の窓の API 設定に貼って保存する（このPCに暗号化して保存され、画面には出ない）。
5. ツイキャスタブの「ログイン」→「ツイキャスにログイン」。

## 4. 残りの作業（この順に進める）

### 作業 A：ClientID が要る機能の実物確認（必須）
登録が済んだら、次を実物で確かめ、壊れていれば直す。

1. 「番組を探す」の一覧と検索が出るか。サムネイルが出るか。
2. ログインとログアウト。トークンが暗号化して保存されるか（値は見ない）。
3. コメント投稿：**送る前に本人に送り先と本文を確認して 1 回だけ**。投稿窓の見た目も確かめる。
4. 配信開始の通知：サポート中の人が配信を始めたら、トーストが出て、クリックで再生が始まるか。

終わりの条件：4 つとも、実物で動いたか、壊れていた点を直して報告した。

### 作業 B：Realtime API の量の実測（必須）
配信開始の通知は、ツイキャス全体の新着ライブが流れてくる Realtime API（`wss://realtime.twitcasting.tv/lives`）から、サポート中の人だけを拾う作り。

1. ログインした状態で 10 分つなぎ、1 分あたりの件数と 1 件の大きさを数える（中身は記録しない）。夜（20〜23 時）にも 1 回測る。
2. サーバーから切られる頻度と、切られたあとに取りこぼしを拾えているか（`search/lives?type=new&limit=100` を 1 回読む）を確かめる。
3. 見積もりは 1 分 10〜44 件（調査メモ 9 章）。1 分 200 件を大きく超えるようなら、作りを考え直して本人に相談する。

終わりの条件：件数と切られる頻度を報告した。

### 作業 C：長めの再生の確認（必須）
1. 30 分ほど 1 つの配信を再生し、止まらないか、止まったら自動で戻るかを確かめる。
2. mpv の窓を閉じたら再生が止まり、開き直さないか（`'closed'` の扱い）。
3. 音量と消音のスライダーが効くか。
4. 流れるアイテム（`flowitem`）が来たら、右から左へ流れるか。来なければ「来なかった」と書く。

終わりの条件：結果を報告した。直したものがあれば、テストも足した。

### 作業 D：「全部」タブにサポート中の配信中の人を並べる（あると便利）
今の「全部」タブ（`studio_ui.py` の `refresh_all_list`）は、ツイキャスは**再生中のものだけ**を出す。Kick は、フォロー中で配信中の人も「配信中」として並べている。

設計：
- 通知の仕組みが持っているサポート中の一覧（読み直しは起動・ログイン・「更新」・つなぎ直しのときだけ）に、配信中かどうかを持たせる。
- Realtime API で配信開始を受け取ったら、その人を「配信中」にする。Kick と同じく、一覧全体は読み直さない。
- `refresh_all_list` で、配信中で、まだ再生していない人を `twitcasting-live:<user>` という iid で並べる。ダブルクリックで再生。
- 配信の終了は Realtime では届かない。再生していない人の「配信中」は、次の読み直しまで残る。気になるなら、ダブルクリックで再生しようとして配信していなかったら、その場で外す。
- 通信を増やさないこと。この機能のために新しいポーリングを足さない。

終わりの条件：テストを足して、実物で 1 回確かめた。

### 作業 E：設定画面のツイキャス専用ページ（あると便利）
今の設定は 3 つが別々のページにある：`twitcasting_items_enabled`（再生・コメント）、`twitcasting_notify`（通知）、`twitcasting_comments_enabled`。

設計：Kick 専用ページ（`settings_ui.py`）と同じ形で「ツイキャス」ページを作り、次をまとめる。
- コメントを流す、アイテムを表示する、配信開始を通知する
- 画質（high / medium / low。既定は high）。`twitcasting.py` で HLS を選ぶところに設定を渡す
- API 設定とログインの状態の表示、「ログイン窓を開く」ボタン（値は表示しない）

文言は `i18n.py` に日英で足す。終わりの条件：テストを足して、画面で確かめた。

## 5. 作らないもの
- 録画、アーカイブ、メンバー限定の配信
- 枠（フレーム）アイテム：今の枠の画像は `status/viewer` にしかなく、視聴ページ用のトークンが要る（ログインなしでは 400）。そのトークンの取り方を真似しない。
- `flowitem` 以外の演出を公式どおりに再現すること
- アイテムを贈ること、サポートすること
- madVR 対応：ツイキャスは 720p〜1080p、0.4〜3 Mbps で、効果がほとんどない。mpv と SVP で十分。

## 6. 関係するファイル
| ファイル | 中身 |
|---|---|
| `src/nicoview/twitcasting.py` | API、HLS の取得、コメント受信、アイテム表示、mpv の起動と監視、OAuth、Realtime |
| `src/nicoview/twitcasting_ui.py` | ツイキャスタブ、ログイン窓、投稿窓、番組を探す窓 |
| `src/nicoview/studio_ui.py` | プレイヤーの管理、通知、「全部」タブ、`nicoview://twitcasting/` |
| `src/nicoview/settings.py` / `settings_ui.py` | 設定の既定値と設定画面 |
| `src/nicoview/i18n.py` | 英訳 |
| `tests/test_twitcasting.py` | ツイキャスのテスト |
| `tests/test_studio_shell.py` | 通知とつなぎ直しのテスト（`TwitCastingCatchUpTests` など） |

## 7. ほかに残っていること
- `feature/twitcasting` はまだ GitHub に上げていない。上げて PR を作るかは本人に聞く。
- Muse の作業メモ `docs/twitcasting-work-memo-2026-12-16.md` は未コミット。
- 作業フォルダに Muse のテストの残り（`.test-item-cache-…` 2 つと `.test-tmp`）がある。Git には入っていない。消すなら本人に聞く。

## 8. 追記：2026-12-16 08:10 時点（作業を中断）

### 済んだこと
- 開発者ページにアプリ「NicoLive Studio」を登録した（Scope は Read and Write、Callback URL は `http://127.0.0.1:49321/twitcasting/callback`）。
- 本人が ClientID と ClientSecret を「番組を探す」窓の API 設定に保存した（`%APPDATA%\NicoLiveViewer\twitcasting-api.dat` がある。値は見ていない）。
- アプリはソース版で起動中（`pythonw launch.py`）。

### 見つけたバグ（未修正・最初にやること）
**ツイキャスタブの「ログイン」窓で「ツイキャスにログイン」を押しても、何も起きない。**

- 原因：`twitcasting_ui.py` の `TwitCastingPanel.start_login` が `self._credential_store()` を呼ぶが、このメソッドは `TwitCastingDiscoveryWindow` にしかない（705 行あたり）。`AttributeError` で止まり、`pythonw` なので画面には何も出ない。Muse の最初の実装（`19c8ffa`）からあるバグ。
- 直し方：`TwitCastingPanel` に、`_token_store` と同じ形で `_credential_store` を足す。
  ```python
  def _credential_store(self):
      store = getattr(self.app, 'store', None)
      directory = getattr(store, 'directory', None)
      if directory is None:
          return None
      return TwitCastingCredentialStore(directory / 'twitcasting-api.dat')
  ```
- テストを足す：`TwitCastingPanelTests` で、API 設定がある状態で `start_login` を呼ぶと `_login_busy` が True になり、`webbrowser.open` が呼ばれることを確かめる（`webbrowser.open` と `OAuthCallbackReceiver` は差し替える）。
- 再現用のスクリプト（値は出さない）：仮の設定フォルダに `twitcasting-api.dat` をコピーして `StudioApp` を開き、`open_login()` → `login_button.invoke()` を呼び、`root.report_callback_exception` でエラーを拾う。
- ログインの部品（API 設定の読み込み、許可画面の URL、戻りの受け口 127.0.0.1:49321）は、単体では正常に動くことを確かめた。

### 直したあとの手順
1. アプリを閉じて起動し直す（自分で起動したものだけ止める。今のアプリは本人の依頼で起動し直したもの）。
2. 本人に「ログイン」→「ツイキャスにログイン」を押してもらい、ブラウザで許可してもらう。
3. `twitcasting-token.dat` ができたことと、タブの下に「ツイキャスにログインしました。」が出ることを確かめる（値は見ない）。
4. そのあと、この文書の「4. 残りの作業」の作業 A から進める。

### コミットの状態
- この追記と、上のバグの修正は、まだコミットしていない（`c2082cd` が最新）。
- `feature/twitcasting` は GitHub に未 push。
