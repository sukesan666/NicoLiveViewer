# チャンネルアニメのコメントのみ保存モード 設計書・指図書

作成日: 2026-12-19 ／ 状態: 段階 1〜3 実装済み（ブランチ `feature/comments-only`）、段階 4 は API の実地確認済み・実装中。3.3 の判定と 3.4 の見積もりは 2026-12-19 に実データで確認済み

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
`channel_id`、`provider`、`work_title`（番組名の「○話上映会」より前。公式の上映会は提供者名 `author` が「株式会社ドワンゴ」のような会社名のことが多いので、提供者名は番組名から取れないときだけ使う。`scheduler.anime_work_title`）、`episode`（タイトルから取れた話数の文字列。取れなければ空）、`begin_time`。

### 3.4 タイムシフト予約の自動化と 10 件の枠（段階 4）

**目的**：アニメ上映会のコメントは**タイムシフトから取るのを本命**にし、生放送中の保存は保険にする。
アプリがタイムシフト予約を入れ、放送後にコメントを一括で取り、取り終えたら予約を消して枠を空ける。

**タイムシフトを本命にする理由**（2026-12-19 決定。仕組みからの見立てで、実データでの比較は未実施）：

| | 生放送中に保存（保険） | タイムシフトで保存（本命） |
|---|---|---|
| 取りこぼし | 回線断・スリープ・アプリ停止の間は欠ける | 放送後にサーバーの過去ログをまとめて読むので欠けにくい |
| 時刻 | どちらもサーバーの書き込み時刻（`timestamp`）なので同じ | 同左 |
| 必要なこと | 放送中にアプリが動いていること。予約は不要 | 放送 30 分前までの予約（一般会員 10 件）とログイン |
| 取得時間 | 放送時間ぶん | 放送後に数十秒〜数分 |
| 中身 | 届いた時点のもの | 運営・配信者が消したコメントは入らない可能性がある |

実装時の確認事項：同じ番組を生放送とタイムシフトの両方で保存し、件数と中身を比べる（段階 4 の 9）。タイムシフトの方が明らかに少ない場合は本命を入れ替える。

**無料会員の制約**（ニコニコ公式ヘルプ「タイムシフトの使い方」 https://qa.nicovideo.jp/faq/show/738 、2026-12-18 更新版で確認）：

| 項目 | 一般会員 | プレミアム会員 |
|---|---|---|
| 同時に予約できる件数 | **10 件** | 100 件 |
| 予約できる時期 | **放送開始の 30 分前まで**（放送中・開始 30 分以内・放送後は不可） | 放送後も公開期間中なら可（事後予約） |
| 件数に数えないもの | 視聴期限・公開期間が終わった番組（公開期間中の有料公式番組は数える） | 同左 |
| 削除 | タイムシフト予約リスト（https://www.nicovideo.jp/my/timeshift-reservations ）から | 同左 |

**ブラウザで確認した仕様**（2026-12-19、一般会員でログインした状態。予約の追加・削除はしていない）：

- 上映会は「公式の無料生放送」。公式ヘルプ（https://qa.nicovideo.jp/faq/show/737 ）：**1 アカウントにつき 1 回だけ視聴可能**、公開期間は番組終了直後から 7 日後の 23:59:59 まで、視聴期限は「タイムシフト視聴ボタンを押した時点から放送時間＋24 時間以内かつ公開期間内」。
- 視聴ページの `embedded-data`（`data-props`）にタイムシフトの情報がある。放送済みの `lv351461653`（薬屋のひとりごと 60話上映会）の値：
  - `programTimeshift.watchLimit = "Once"`、`publication.status = "Open"`、`publication.expireTime`（公開期限。12/26 23:59 の翌秒）、`reservation.expireTime`（予約期限）、`validDuration = 88306`（＝放送時間 1906 秒＋24 時間）
  - `programTimeshiftWatch.condition.needReservation = true`、未予約の一般会員は `userProgramTimeshiftWatch.status = "NoPermission"`、`userProgramReservation.isReserved = false`
  - 画面には「事前にタイムシフト予約をしていない場合、視聴にはニコニコプレミアム登録が必要です」と表示 → **一般会員は放送後に予約できない**ことを確認
- **予約期限は「開場（`openTime`）の 30 分前」**（開始の 30 分前ではない）。上映会は開始 10 分前に開場するので、実質「開始 40 分前」。例：`lv351504864` は開始 22:00・開場 21:50・`reservation.expireTime` 21:20。
- 放送前の `program.endTime` は仮の値（`lv351504864` は開始から 6.5 時間後）で当てにならない。終了は `status` が `ENDED` になったことで判断する。
- `user.accountType` が会員種別（一般会員は `"standard"`）。
- 予約一覧は `https://live.nicovideo.jp/embed/timeshift-reservations` の `embedded-data` の `reservations.reservations`（配列）。各要素に `nicoliveProgramId`、`status`、`isActive`、`timeshiftSetting`（`watchLimit`・`requirement`・`status`・`reservationDeadline`）、`timeshiftTicket.reserveTimeMs`、`timeshift.isPlayable`。画面には使用数「7/10」が出る。API 一覧（非公式）よりこちらを読むのが確実。
- 確認時点でこのアカウントは 10 件中 7 件を、「いつでも何回でも視聴可能」（`watchLimit = "UNLIMITED"`）の古い番組（2011〜2026 年）で使っていた。期限切れにならないので枠を占め続ける。**同日にユーザーが整理し、0 件になった**（自動化に 10 件使える状態）。
- **予約の実地確認（2026-12-19）**：上映会 `lv351504864` の視聴ページで「タイムシフトを予約する」を押すと、`https://live2.nicovideo.jp/api/v2/programs/lv351504864/timeshift/reservation` に `fetch` が送られ、予約された（ダイアログ「予約リストに登録しました／2026/12/29(火)の0:00までご視聴いただけます」）。予約一覧では `watchLimit = "ONCE"`、`requirement = "RESERVATION"`、`status = "BEFORE_OPEN"`、`endTime = "2026-12-29T00:00:00+0900"`（視聴できる最終時刻）、`reservationDeadline = "2026-12-21T21:20:00+0900"`。メソッドとヘッダーはブラウザの記録から読めなかった（コミュニティ資料では `POST`）。
- **予約・削除の通信の形（公式ページの JavaScript で確認、2026-12-19）**：予約リストページ（`pc-timeshift-reservations.*.js`）と視聴ページ（`nico.*.js`）に、次の 2 つの呼び出しが定義されている。
  - 予約：`POST /api/v2/programs/{programId}/timeshift/reservation`、ヘッダー `Accept: application/json` と `X-Frontend-Id`（値は呼び出し側が渡す。実地では `live2.nicovideo.jp` 宛て）
  - 削除：`DELETE /api/v2/timeshift/reservations?programIds=lv…&programIds=lv…`（複数まとめて消せる）、ヘッダー `Accept: application/json`
  - Zenn「ニコニコAPI備忘録」の削除の説が正しく、「予約と同じパスへの DELETE」説は今の公式ページでは使われていない。
- **削除の実地確認**：確認に使ったブラウザでは確認ダイアログを出せず、削除の通信そのものは記録できなかった（テスト予約はユーザーが自分のブラウザで削除し、予約リストが 0 件に戻ったことを確認）。削除のダイアログには「予約リストから削除すると、視聴権が失効するため、視聴期間中の番組は視聴できなくなります」とある。→ **削除すると視聴権が消える**ので、アプリはコメントの取得が `complete` になってから削除すること（取得中・失敗時に消さない）。
- **アプリのセッションからの実地確認（2026-12-21、段階 4 の 1）**：アプリが保存したログイン情報（`requests`＋Cookie のみ、CSRF 用のヘッダーなし）で、次がすべて通った。送ったヘッダーは `Accept: application/json`・`Origin`・`Referer` と、予約だけ `X-Frontend-Id: 9`（視聴ページの `site.frontendId`）。
  - 予約：`POST https://live2.nicovideo.jp/api/v2/programs/lv351504864/timeshift/reservation` → HTTP 200、`{"meta":{"status":200},"data":{"expiryTime":"2026-12-29T00:00:00+09:00"}}`。予約一覧に `BEFORE_OPEN` で入った。
  - 削除：同じ住所への `DELETE` → HTTP 200、`data` なし。予約一覧から消えた（視聴ページが使う 1 件ずつの削除。一覧ページのまとめて削除は試していない）。
  - 視聴の開始（チケットの使用）：視聴ページの「視聴する」ボタン（`useTimeshiftTicket`）は同じ住所への `PATCH` を送り、成功したらページを読み直す。予約がないと `TICKET_NOT_FOUND` が返り、ページは予約してから使い直す。視聴を始めたあとの lv351497511 に送ると HTTP 200（使用済みのチケットへの `PATCH` は成功扱いで、一覧の状態も変わらない）。
  - **視聴を始めるまで、タイムシフトの視聴用 WebSocket から映像もコメントももらえない**（2026-12-21、lv351497511 で確認）。予約しただけの番組に streamlink で接続すると「番組の放送は終了しました。」になった。アプリのタイムシフト取得は、接続の前に `PATCH` を送る必要がある。視聴を始めると「放送時間＋24 時間」の視聴期限が始まり、その間は何度でも開き直せる。
  - 予約一覧：`https://live.nicovideo.jp/embed/timeshift-reservations` を同じセッションで読める（`reservations.reservations` に各番組の `timeshiftSetting.status`（`BEFORE_OPEN`・`OPENED` など）と `timeshiftTicket.expireTimeMs`）。
  - 未確認：失敗時の応答（予約期限切れ・上限・未ログイン）。期限切れの番組への予約は、一般会員では 403 が返る見込み（コミュニティ資料）だが、万一通ると予約が増えるので試していない。
- タイムシフトのコメント取得の不具合（2026-12-21 に修正）：streamlink が `stream` を受けて 6 秒以内に映像が開かれないと WebSocket を閉じるため、その直後に届く `messageServer` を取り逃していた。さらに、終わった番組の過去ログは `at=now` では読めず、番組の終了時刻から読む必要があった。修正後、lv351497511 で 7,955 件を約 3 秒で取得。生放送の録画（7,687 件）にあるコメントはすべて含まれ、生放送で取り逃した開場直後の約 8 分（268 件）も入っていた（段階 4 の 9 の比較の結果。**タイムシフトを本命にする**方針で確定）。タイムシフトの映像は実時間の約 46 倍の速さで取れた（41 分 52 秒を 54 秒）。
- 2026-12-19 時点の残りの確認（上で解決済み）：`X-Frontend-Id` の値、アプリのログイン済みセッション（`requests`＋Cookie）から呼んで同じ応答になるか、CSRF 対策のヘッダーが要らないか、削除の宛先ホスト（`live2.nicovideo.jp` の見込み）。

**実データでの見積もり**（2026-12-19 に取得した 12/19〜12/22 の予約中番組）：

- 「〇話上映会」は 4 日で 38 本（1 日 8〜12 本）。19 時〜翌 1 時に 30 分おきに集中。
- 「放送 2 時間前に予約・放送終了直後に取得して削除」、1 話もの 30 分・振り返り上映会 5 時間と仮定すると、**同時に必要な枠は最大 8 件**。10 件に収まる。振り返り上映会を外せばさらに減る。

**方式**：

1. **予約は直前に入れる**：03:00 の検索では「予約候補」として記録するだけ。放送開始の `reserve_lead` 前（既定 2 時間）に予約を入れる。予約期限は各番組の `programTimeshift.reservation.expireTime`（開場の 30 分前）を使い、これを過ぎた候補は予約しない。早く入れて枠を埋めっぱなしにしない。
2. **放送後に取得して削除**：番組の `status` が `ENDED` になってから数分後に、`record_scope='comments'` のタイムシフトジョブを起動する（段階 1 の処理）。完了したら予約を削除する。失敗したら 30 分おきに 3 回まで再試行し、最後に失敗しても公開期限の 1 日前には削除する（枠を返すことを優先）。
3. **生放送の保存は保険として並行する**：アプリが放送中に動いていれば、段階 3 の単発予約で生放送のコメントも保存する（予約の有無に関係なく）。タイムシフトの取得が `complete` になったら、その番組の生放送分は「控え」扱いにする（メタデータ `superseded_by` にタイムシフト分のパスを書き、ライブラリでは本命だけを表示。設定 `keep_live_backup` が OFF（既定）なら控えのファイルは削除）。タイムシフトの取得が最後まで失敗した番組だけ、生放送分を本命として残す。
4. **枠が足りないとき**：その番組は予約せず、生放送の保存だけになる。優先度は「1 話もの ＞ 振り返り上映会」、同じ優先度なら放送が早い順。枠が空いたら、まだ予約期限（開始 30 分前）前の候補から予約する。
5. **手動の予約と共存**：10 件の枠はブラウザなどで自分で入れた予約と共有。予約前に予約リストを読んで空き枠を数え、**アプリが入れた予約（自分の記録にある番組 ID）だけ**を削除対象にする。ユーザーの予約は絶対に消さない。使ってよい枠の上限 `reservation_budget` を設定で持つ（既定は「10 − ユーザーの予約数」と 8 の小さい方。2026-12-19 にユーザーが古い予約を整理したので、このアカウントでは 8）。枠が少ないほど 4. の「生放送の保存だけ」になる番組が増えるので、設定画面で「古い予約を整理すると枠が増える」ことを案内する。
6. **プレミアム会員**：上限 100 件・事後予約ありなので、`reservation_budget` を大きくでき、取り逃した番組も放送後に予約できる。会員種別は視聴ページのデータ（`user.isPremium` など）で判定する（要確認）。

**予約・削除の API は非公式**（公式の資料なし）。コミュニティの資料：

- 予約：`POST https://live2.nicovideo.jp/api/v2/programs/{lvID}/timeshift/reservation`（fireattack/python-scripts、OGA45/nicotv）
- 削除：同じパスへの `DELETE`（bjctw の gist）と、`DELETE https://live2.nicovideo.jp/api/v2/timeshift/reservations?programIds=...`（Zenn「ニコニコAPI備忘録」）の 2 説があり、食い違っている
- 一覧：旧 `live.nicovideo.jp/api/watchingreservation` は 2022-11-24 に廃止。`live.nicovideo.jp/embed/timeshift-reservations` を読む方法が紹介されている
- いずれもログイン必須。ヘッダー `X-Frontend-Id` が必要という資料がある
- エラー：存在しない番組は 404 `PROGRAM_NOT_FOUND`、予約期限切れなどは 403（Zenn）

→ **実装の最初に、ログインした状態で 1 件だけ予約・一覧・削除を試し、実際のパスと応答を確かめてから**作り込むこと。ここが動かなければ段階 4 は中止し、生放送の保存（段階 1〜3）を本命として運用する。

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
   - 2026-12-19 追加：このルールは**標準で登録**する。アプリの初回起動時（この版に更新後の最初の起動を含む）に 1 回だけ自動で追加し、状態ファイルに `default_anime_comments_rule: true` を記録する。ユーザーが削除したら、次の起動で戻さない。
   - 起動の仕組み：3 時の検索で入った単発予約は作品チャンネルの `channel_id` を持つので、既存の通知用フォロー（`start_push_follows`）がそのチャンネルをフォローし、放送開始のプッシュ通知で保存が始まる。
6. テスト：`tests/test_scheduler.py`・`tests/test_official_search_schedule.py` の作法で、ルールの保存・復元、検索結果からの予約追加、重複しないこと、`record_scope` の引き継ぎ。

### 段階 4：タイムシフト予約の自動化（10 件の枠の管理）

**実装状況（2026-12-21）**：1・2・4・6・7・8 を実装。`src/nicoview/timeshift.py`（`TimeshiftClient`・`TimeshiftPlan`・`plan()`）、取得ジョブは worker が接続前に `PATCH`（視聴の開始）を送る（`use_ticket`）。候補は 3 の `ts_state` を予約レコードではなく別の保存先 `timeshift_plan`（状態ファイル）に持つ（生放送の単発予約は実行後に消えるため）。設定と表示は設定画面ではなく予約画面の「タイムシフト」タブ（オン／オフ・使ってよい枠・候補ごとの状態・使用数）。`reserve_lead_minutes` は設定ファイルのみ。**画面の整理（2026-12-21）**：アニメ上映会の設定は「タイムシフト」タブの選択 1 つ（使わない／生放送だけ／タイムシフトだけ／両方）にまとめ、ルールの追加・削除と `timeshift_auto`・`timeshift_only` を同時に変える（「予約」タブの専用ボタンは廃止）。公式番組のタイムシフト録画（タグ・キーワードのルールの `via_timeshift`、番組単位の「タイムシフトで録画を予約」）も同じ計画で動き、アニメの選択がオフでも処理する。実行前のタイムシフトの予定は「予約」タブにも並び、そこから取り消せる。ルールは「随時を表示しない」で隠れる（「予約を追加」の公式タグ・公式キーワードのタブで見られ、削除できる）。配信者の再生・録画の予約は 1 行にまとめて表示。予約できなかった・取得に 3 回失敗したときはトースト通知。「今すぐ確認」ボタンあり。**未実装**：3 の生放送分を「控え」にする処理（`superseded_by`・`keep_live_backup`）と、プレミアム会員の判定（6）。生放送分は今は両方とも残る。

前提：段階 1〜3 が終わっていること。方式は 3.4。

1. **API の実地確認（必須・最初に行う）**：ログイン済みのセッションで、予約候補から 1 件選び、予約 → 一覧 → 削除を手で試す小さなスクリプトを `tests/` の外（`tools/` など、配布物に入らない場所）に作って実行する。確認した結果（パス、メソッド、必要なヘッダー、成功・失敗時の応答）を本書 3.4 に追記してから次へ進む。動かなければここで止めて報告する。
2. 新モジュール `src/nicoview/timeshift.py`：
   - `TimeshiftClient(session)`：`reserve(lv_id)`、`delete(lv_id)`、`list()`（予約中の番組 ID と期限）。通信先は確認したパスだけに限定し、リダイレクトは追わない。エラーは「予約できる時期を過ぎています」「予約数の上限です」「ログインが必要です」などアプリの文言に変換する。
   - `ReservationPlanner`（通信しない純粋なロジック）：候補一覧・現在の予約一覧・アプリが入れた予約の記録・`reservation_budget`・現在時刻を受け、「今予約する番組」「今削除する番組」「今タイムシフト取得を始める番組」を返す。優先度・直前予約・枠不足時の扱いは 3.4 のとおり。
3. `scheduler.py`：段階 3 の自動ルールで見つけた番組を、単発予約（生放送のコメント保存＝保険）に加えて「タイムシフト予約候補」（本命）としても記録する（`ts_state`：`candidate` → `reserved` → `fetching` → `done` / `skipped` / `failed`、`ts_reserved_by_app: true`）。保存・復元に含める。
4. 実行ループ（`studio_ui` の予約処理と同じ周期）で 5 分に 1 回 `ReservationPlanner` を回し、結果に従って `TimeshiftClient` を呼ぶ。タイムシフト取得は `launch(program, 'record', record_scope='comments')` で既存の同時実行数の枠に入れる。ログインしていなければ段階 4 全体を止め、予約画面に理由を出す。
5. タイムシフト取得が `complete` になったら、同じ番組 ID の生放送分（`kind=='comments'`）のメタデータに `superseded_by` を書き、`keep_live_backup` が OFF なら生放送分のファイルを削除する。タイムシフト取得が最後まで失敗した番組は `ts_state='failed'` で、生放送分を本命のまま残す。ライブラリ（段階 2 の 5）は `superseded_by` のある行を表示しない。
6. 設定（`settings.py`・`settings_ui.py`）：`timeshift_auto`（既定 OFF。ON にするときに「ニコニコのタイムシフト予約リストを、このアプリが自動で追加・削除します」と確認を出す。段階 4 を使うならタイムシフトが本命なので、ON を推奨として案内する）、`reservation_budget`（既定は「10 − ユーザーの予約数」と 8 の小さい方。一覧ページで数える。プレミアム会員なら 100 まで）、`reserve_lead_minutes`（既定 120。予約期限 `reservation.expireTime` より前でなければならない）、`keep_live_backup`（既定 OFF。生放送分の控えを残すか）。
7. 予約画面：候補ごとに `ts_state` と「アプリが予約中」の表示。予約リストの使用数（例「タイムシフト予約 6/10（うちアプリ 4）」）。
8. テスト：
   - `ReservationPlanner` を中心に（通信なし）：枠に収まる／足りないときの優先度、直前予約（開始 2 時間前より前は予約しない、開始 30 分前を過ぎたら予約しない）、ユーザーの予約を消さない、取得失敗時の再試行と期限前の削除。生放送分とタイムシフト分の切り替え（タイムシフト完了で生放送分が控えになる／失敗なら生放送分が残る）。
   - 3.4 の実データ（38 本・最大 8 件）を固定データにして、`reservation_budget=8` で取りこぼしが 0 になること。
   - `TimeshiftClient` は応答を差し替えて、成功・403・404・ログイン切れの変換を確認。
9. **実データでの比較（手動・1 回）**：上映会 1 本を生放送とタイムシフトの両方で保存し、件数・最初と最後のコメントの時刻・重複を比べて本書 3.4 に結果を追記する。タイムシフトの方が少ない場合は、本命と保険を入れ替える（`ReservationPlanner` に `primary='live'|'timeshift'` を持たせておく）。

## 5. 受け入れ条件

- 「11話上映会」のような公式のアニメ番組 1 本（タイムシフト視聴権あり）で「コメントだけ保存」を実行すると、映像ファイルなしで `comments.jsonl` と `comments.metadata.json`（`state: complete`）ができる。
- 放送中のアニメ上映会で実行すると、番組終了後に自動で完了する。途中で停止すると `interrupted` で残る。
- `position` が番組開始からの秒になっている（タイムシフトと生放送で同じ基準）。
- 自動ルールを登録して翌 03:00 の検索が走ると、「〇話上映会」だけが「コメント保存」の単発予約として並び、ラジオ・特番は入らない。
- ライブラリに「コメントのみ」として表示され、状態が正しい（完了／中断）。
- 段階 4：`timeshift_auto` を ON にして 1 日動かすと、上映会が放送 2 時間前に予約され、放送後にタイムシフトからコメントが保存され、予約が削除される。予約リストのアプリ分が `reservation_budget` を超えず、ユーザーが自分で入れた予約は残っている。
- 既存の再生・録画・再生＋録画・予約のテストがすべて通る。
- 保存した `comments.jsonl` を Prime JK Sync の「ニコ生録画のコメント」で読み込み、`base = vpos` の対応表で同期表示できる。

## 6. 注意

- 上映会は放送後にタイムシフトで見られる期間が限られる（多くは 1 週間程度）。段階 4 ではタイムシフトからの取得を本命、生放送中の保存を保険にする（3.4）。段階 4 ができるまでは生放送の保存が唯一の手段。
- 視聴権のない番組（チャンネル会員限定など）はコメントも取れない。エラー文言は既存の「再生できる配信がありません…」を流用。
- 多数の番組を同時に保存しても映像を取らないので軽いが、視聴セッション（WebSocket の座席）は番組ごとに 1 つ使う。同時実行数の上限は既存設定に従う。
- 取得頻度はニコニコの負担にならない範囲（予約検索は 1 日 1 回、生放送の終了確認は 30 秒に 1 回、予約の計画は 5 分に 1 回、予約・削除は 1 件ずつ間隔を空ける）に抑える。
- タイムシフト予約の追加・削除はユーザーのアカウントの状態を変える。設定で明示的に ON にしたときだけ動かし、アプリが入れた予約以外には触れない。


## 追記（2026-12-19）上映会は作品名で保存する

- 上映会（番組名が「○話上映会」「第○話上映会」「○～○話振り返り上映会」「○枚目上映会」で終わるもの。後ろの【…】は無視）は、コメントのみの保存も映像つきの録画も、保存フォルダを提供者名ではなく作品名にする（`保存先/作品名/日付 時刻 番組名 id/`）。
- 映像つきの録画の `video.metadata.json` にも `work_title` と `episode` を書く。上映会でない番組は今までどおり提供者名のフォルダで、`episode` を書かない。
- 理由：Prime JK Sync などが、保存フォルダから作品と話数で保存を探せるようにするため。提供者名が会社名だと、作品を見分けられない。
- テスト：`tests/test_comments_only.py` の `ScreeningNamingTests`。
