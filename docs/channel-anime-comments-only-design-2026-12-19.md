# チャンネルアニメのコメントのみ保存モード 設計書・指図書

作成日: 2026-12-19 ／ 状態: 設計のみ（未実装）。3.3 の判定は 2026-12-19 に実データで確認済み

## 1. 目的と範囲

ニコ生の**アニメチャンネルが流すアニメ（「11話上映会」「1～11話振り返り上映会」など）**について、映像を保存せず**コメントだけ**を `video.comments.jsonl` 形式で保存する。
保存したコメントは、Prime Video などの配信版に重ねる用途（外部の Prime JK Sync 拡張機能の「ニコ生録画のコメント」欄）で使う。

- 対象：生放送（ON_AIR）とタイムシフト（ENDED・視聴権あり）の両方。
- タイムシフトは映像を流さずに過去コメントを一括取得するので、番組の長さを待たずに数十秒〜数分で終わる。
- 既存の再生・録画・再生＋録画、予約、ライブラリの動きは変えない。
- 手動の「コメントのみ保存」はどの番組でも動く。自動予約ルールだけをアニメチャンネルの番組に絞る。

## 2. 前提（今の作り。2026-12-19 に読んだ範囲）

| 項目 | 今の作り |
|---|---|
| 実行モード | `controller.start_job` と `worker.run` が `mode in ('play','record','both')` を受ける。UI の表示名は `studio_ui.MODE` |
| コメント受信 | `stream_plugin()` の `_get_streams()` 内で視聴 WebSocket を開き、`messageServer` を受けると `Worker._on_comments` → `CommentReceiver`（NDGR）。**HLS を開かなくても WebSocket とコメント受信は動く** |
| タイムシフト | `info['archive']=True` で `CommentReceiver` が過去ログ（`backward` / `previous`）を全部たどる。`wait_complete()` で完了待ちできる |
| 保存 | `Recording` が `video.partial.ts`・`video.comments.jsonl`・`video.metadata.json` を作る。完了時に `.partial` を外すが、**`bytes>0` が条件**なので映像なしだと常に `interrupted` になる |
| 位置 | `worker._on_comments.deliver`：タイムシフトは `timestamp-beginTime`（番組開始から）、生放送は `monotonic-media_started`（録画開始から） |
| 予約 | `scheduler.Scheduler`。番組・ユーザー・チャンネル・公式キーワード・公式タグ。`mode` で重複判定（`both` は play と record の両方を占める） |
| 番組情報 | `catalog.normalize` は `provider`・`channel_id` を持つが**タグは持たない**。`Catalog.search(query, is_tag, provider)` は `providerTypes` を指定できる |
| ライブラリ | `library.scan_library` は `*.metadata.json` を探し、同じ名前の映像（`.ts` など）が無ければ `state='missing'` にする。**映像なしの保存はそのままだと「見つからない」扱いになる** |

## 3. 方式の決定

### 3.1 モードの持ち方

| 案 | 中身 | 評価 |
|---|---|---|
| A. 新しい `mode='comments'` を全体に通す | worker・controller・scheduler・UI の `mode` 判定をすべて見直す | 不採用。`('record','both')` の判定が `studio_ui` だけで 10 か所以上あり、漏れやすい |
| B. `mode='record'` のまま `record_scope='comments'` を足す | 予約の重複判定・同時実行数・終了処理は「録画」として既存のまま動く。違うのは worker が映像を開かないことだけ | **採用** |

- `record_scope` は `'full'`（既定・今まで通り）か `'comments'`。
- 同じ番組に「録画」と「コメントのみ」は両立させない（録画にコメントも含まれるため）。scheduler の既存の重複判定がそのまま効く。
- UI では「コメントのみ保存」というモードとして見せる（`MODE` の表示で `record`＋`comments` を「コメント保存」と出す）。

### 3.2 位置（`position`）の基準

コメントのみ保存では、生放送も**番組開始（`beginTime`）からの秒**で書く（`timestamp-beginTime`、`timestamp` が無い場合だけ受信時刻ベース）。
映像がないので「録画開始から」は意味がなく、番組開始基準ならタイムシフトと同じ式になり、配信版との対応表も書きやすい。
`metadata.json` に `position_base: "program_begin"`、`begin_time`、`open_time` を記録する（外部ツールが基準を判別できるように）。

### 3.3 「チャンネルのアニメ」の判定（2026-12-19 に実データで確認）

`Catalog.search('アニメ', is_tag=True, statuses=('onair','reserved'))` をログインなしで実行した結果：

| 絞り込み | 件数 | 中身 |
|---|---|---|
| `provider='channel'` | 4 | ラジオ・トーク番組だけ（「ハライチ岩井勇気のアニ番」「ラジオ鷲宮」など）。**アニメ本編の放送は 0 件** |
| 絞り込みなし | 46 | official 33・user 11・channel 2。**official の 33 件のうち 31 件が「〇話上映会」「1～N話振り返り上映会」** |

つまり、ニコ生で流れるアニメ本編は **`providerType=official` で、アニメ作品ごとのチャンネル ID（`ch2650xxx` など）が付いた番組**だった。`provider=='channel'` で絞るとアニメ本編が取れない。

採用する判定：

- **候補**：公式タグ `アニメ` の検索結果（既存の公式タグ予約と同じ `provider='official'` の検索）。
- **アニメ本編とみなす条件**：`channel_id` がある、かつ、タイトルが上映会の形（正規表現 `(\d+(?:[～〜~-]\d+)?話|[一二三四五六七八九十]+枚目|request\s*\d+\.?)\s*(振り返り)?上映会$` ／ 作品によって話数の書き方が違うので、既定は `上映会$` だけで判定し、厳しい正規表現は任意設定にする）。
- 対象外の例：`animelo+`（ch312）の特番、朗読劇の上映会。除外したいものはルールの「除外キーワード」で外す。
- 任意で「作品チャンネルを指定」（`channel_ids`）：指定したチャンネルの番組だけ保存する。

この判定なら、**既存の「公式タグ」予約の仕組みをほぼそのまま使える**（`official_tag='アニメ'` の検索結果を、上の条件で絞ってから単発予約にする）。

保存するメタデータに足すもの（外部ツールが作品と話数を自動で照合できるように）：
`channel_id`、`provider`、`work_title`（=番組の提供者名 `author`。作品名になっている）、`episode`（タイトルから取れた話数の文字列。取れなければ空）、`begin_time`。

## 4. 変更内容（指図書）

作業は上から順に。各段階でテストを足して `python -m pytest tests` を通すこと。コードコメントは既存に合わせて英語、UI 文言は日本語＋`i18n.py` に英訳を追加。

### 段階 1：worker で映像なしのコメント保存（中核）

1. `controller.start_job` に引数 `record_scope='full'` を追加し、`'full'|'comments'` 以外は `ValueError`。`mode!='record'` で `comments` が来たらエラー。start メッセージに載せる。
2. `worker.run`：
   - `self.record_scope=message.get('record_scope','full')`。
   - `comments` のときは mpv のパス確認・`MediaProxy`・`_launch` を行わない（`mode='record'` なので既にそうなる）。
   - `plugin.streams()` は呼ぶ（WebSocket 開始と番組情報取得のため）。**`stream.open()` は呼ばない**。
   - 録画ループの代わりに「コメント待ちループ」：
     - タイムシフト：`self.receiver` ができるまで最大 30 秒待ち、`receiver.wait_complete(self.stop)` → 完了なら `completed=True`。
     - 生放送：`self.stop.wait(5)` を回し、`self.is_program_ended(refresh=True)`（30 秒に 1 回だけ refresh）で終了検知。終了後 10 秒待って取りこぼしを受けてから `completed=True`。
     - WebSocket 切断（`disconnect_reason` がある・`ws` スレッド終了）で番組未終了なら、既存の `_reopen_live_stream` を最大 3 回使って WebSocket だけつなぎ直す（`stream` は使わない）。
   - `job_ready` は最初のコメント受信時、または開始 10 秒後に出す。ステータス文言は「コメント保存中」「過去コメントを保存しています…」。
3. `worker._on_comments.deliver`：`record_scope=='comments'` かつ非タイムシフトのとき、`position=comment.timestamp-self.begin_time`（`timestamp` か `begin_time` が無ければ従来の式）。
4. `recording.Recording`：
   - コンストラクタに `comments_only=False`。`True` のときは `.ts` を作らず（`self.video=None`）、空き容量の下限を 16MB に下げる。ファイル名は `comments.partial.jsonl` → 完了時 `comments.jsonl`、メタデータは `comments.metadata.json`。**既存録画の `video.*` 名は変えない**。
   - `write`/`flush` は `video is None` なら何もしない。`finish` の完了条件は、comments_only では `bytes>0` の代わりに「1 件以上保存」。
   - メタデータに `kind: "comments"`、`position_base`、`begin_time`、`open_time`、`comment_count` を足す。
5. テスト（`tests/test_comments_only.py` 新規）：
   - `Recording(comments_only=True)`：`.ts` ができない、完了で `.partial` が外れる、0 件なら `interrupted`、メタデータの項目。
   - `Worker.run`：`stream_plugin` を patch（`tests/test_media_regressions.py` の書き方を流用）。タイムシフトで `wait_complete` 後に完了・`stream.open` が呼ばれない。生放送で `is_program_ended` が True になったら終了。position が `timestamp-beginTime` になる。

### 段階 2：UI と手動実行

1. `studio_ui.MODE` の表示に「コメント保存」を追加（ジョブ一覧の表示は `record_scope` を見て出し分け）。
2. メニュー「録画・予約」に「入力したURLのコメントだけ保存」を追加（`launch_url('record', record_scope='comments')`）。番組一覧の右クリックメニューにも同じ項目。
3. `launch()` に `record_scope` を通す。`check_resources` は comments のとき帯域・ffmpeg のチェックを省く（同時実行数の上限には数える）。
4. 完了時の処理（`studio_ui.py` 680 行付近）：トーストの文言を「コメントの保存が完了しました」に分ける（`record_scope` を見る）。
5. ライブラリ（`library.scan_library`）：メタデータの `kind=='comments'` なら、映像を探さずに `comments.jsonl`（未完了なら `comments.partial.jsonl`）を `path` にし、`state` はメタデータの値を使う（今の作りだと `missing` になる）。行に `kind` を足し、一覧で「コメントのみ」と表示。ダブルクリックは再生せずフォルダを開く（`Timeline.from_sidecar` は映像のパスから `.comments.jsonl` を探す作りなので、再生に渡さないこと）。テストは `tests/test_studio_media.py` の作法で `scan_library` に comments_only の保存フォルダを読ませる。
6. テスト：`tests/test_studio_shell.py` の作法でメニュー項目と `launch` 引数を確認。

### 段階 3：予約（チャンネルのアニメ自動保存）

1. `scheduler.add`：`program.get('record_scope')` を `item['record_scope']`（`'full'` 既定）に保存。復元時も保持。重複判定は今のまま（`mode` で判断）。
2. 新ルールは**公式タグルールの拡張**として作る：`official_tag='アニメ'`、`record_scope='comments'`、`anime_filter=True`、任意で `channel_ids`（空なら全作品）・`exclude_keywords`。タイトルは「アニメ上映会のコメント（毎日自動）」。既存の公式タグ処理（`scheduler.py` 241 行付近、`catalog.search(tag, is_tag=True, provider='official', ...)`）を通り、見つかった番組を 3.3 の条件（`channel_id` あり・タイトルが `上映会` で終わる・除外キーワードなし・`channel_ids` 指定時は一致）で絞ってから、`source=ルール名`・`record_scope='comments'` の単発予約にする。既存の `seen` で重複を防ぐ。
3. 重複判定：同じタグ `アニメ` の通常の公式タグルール（録画・再生）とは `record_scope` が違えば共存できるようにする（今の判定は `mode` だけを見るので、`record_scope` も比較に加える）。
4. 番組の話数・作品名は予約に `episode`・`work_title` として持たせ、start メッセージ経由で worker の `metadata` に渡す（3.3）。
5. 予約画面（`open_reservations` / `SchedulePicker`）にルール追加ボタン「チャンネルのアニメのコメントを毎日自動保存」。
6. テスト：`tests/test_scheduler.py`・`tests/test_official_search_schedule.py` の作法で、ルールの保存・復元、検索結果からの予約追加、重複しないこと、`record_scope` の引き継ぎ。

## 5. 受け入れ条件

- 「11話上映会」のような公式のアニメ番組 1 本（タイムシフト視聴権あり）で「コメントだけ保存」を実行すると、映像ファイルなしで `comments.jsonl` と `comments.metadata.json`（`state: complete`）ができる。
- 放送中のアニメ上映会で実行すると、番組終了後に自動で完了する。途中で停止すると `interrupted` で残る。
- `position` が番組開始からの秒になっている（タイムシフトと生放送で同じ基準）。
- 自動ルールを登録して翌 03:00 の検索が走ると、「〇話上映会」だけが「コメント保存」の単発予約として並び、ラジオ・特番は入らない。
- ライブラリに「コメントのみ」として表示され、状態が正しい（完了／中断）。
- 既存の再生・録画・再生＋録画・予約のテストがすべて通る。
- 保存した `comments.jsonl` を Prime JK Sync の「ニコ生録画のコメント」で読み込み、`base = vpos` の対応表で同期表示できる。

## 6. 注意

- 上映会は放送後にタイムシフトで見られる期間が限られる（多くは 1 週間程度）。自動ルールは放送中に保存するのが基本で、取り逃しはタイムシフトで後から一括保存できる。
- 視聴権のない番組（チャンネル会員限定など）はコメントも取れない。エラー文言は既存の「再生できる配信がありません…」を流用。
- 多数の番組を同時に保存しても映像を取らないので軽いが、視聴セッション（WebSocket の座席）は番組ごとに 1 つ使う。同時実行数の上限は既存設定に従う。
- 取得頻度はニコニコの負担にならない範囲（予約検索は 1 日 1 回、生放送の終了確認は 30 秒に 1 回）に抑える。
