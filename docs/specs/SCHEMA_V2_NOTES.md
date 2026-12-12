# スキーマ 2.0-g1 定義ノート（人手可読）

根拠：図書館の目録スキーマ設計（凍結版）の第3.2・3.3節に相当する内容と、
設計判断 D1〜D5。
機械可読定義は `schema_v2.json`、検証器は `schema_v2.py`
（`validate_index(data) -> (schema_kind, problems)`）。

## 1. 版の扱い（D1）

- 索引エンベロープは `schema_version` 必須。現行の正式値は `"2.0-g1"`。
- 未知のバージョン（例：`9.9`）と欠落は Fail Closed（kind `"unknown"`）。
- 旧 `"1.0-g1"` は「旧形式（legacy）」として識別するだけであり、
  2.0-g1 として受理しない。読み込み時に黙って変換しない
  （移行は Phase 3 の専用処理。旧データの一括階層変換は禁止）。

## 2. レコード必須フィールド

`record_id`／`source`（system・locator 必須）／`search`（title 必須）／
`state`（ACTIVE／MISSING／STALE の閉じた語彙）／`canonicality`／
`body`／`classification`。任意：`source_kind`、`partial_records`。

## 3. canonicality と body（R010-05／R010-08）

- `canonicality` は必須フィールドで値 `"A"`／`"B"`。body.mode や所在の
  形式から推測で導かない。該当する場合は下位属性 `source_kind` を併記
  （例：MEMORY.md は A＋`runtime_managed_reference`＋in_place）。
- 許容組み合わせは次の表のみ。それ以外は機械的に拒否する。

| canonicality | body.mode | 判定 |
|---|---|---|
| A | none | 許可 |
| A | in_place | 許可 |
| A | stored | 禁止 |
| B | stored | 許可 |
| B | in_place | 許可 |
| B | none | 禁止 |

- mode ごとの必須フィールド：
  - `none`：`source_locator` のみ。
  - `stored`：`store_locator`／`sha256_at_storage`（64桁16進）／
    `revision`（正の整数、D4 採番）／`stored_at`（TZ付き ISO 8601）。
  - `in_place`：`locator`。B 型では `sha256_last_checked`／
    `sha256_last_checked_at` が必須（算出主体は B 型現地確認処理）。
    A 型ではこの2フィールドを**保持自体が禁止**（F012-01）―
    A 型の回答時証拠は保存されない `sha256_at_answer` であり、
    D5 の読み取り関数が都度算出する。

## 4. 分類の階層形（第3.2節）

`classification.axes` に軸ごとのエントリを持つ。各エントリは
`axis_id`（キーと一致）／`node_id`／`parent_node_id`／
`taxonomy_version`（必須）／`classification_status`
（CLASSIFIED／UNCLASSIFIED）／`rule_id`（CLASSIFIED 時必須）／
`provenance`（必須）を持つ。部分分類を許す：軸ごとに
UNCLASSIFIED のまま、あるいは浅い段までの CLASSIFIED でよい。
旧体系の自動読み替えはしない。

## 5. 部分記録と parent_revision（D2）

部分記録は `partial_record_id`（D3 の ULID）／`kind`／
`parent_record_id`／`parent_revision`／`source_range`／
`taxonomy_version`／`provenance` を必須とする。

`parent_revision` は判別子つき単一オブジェクトに確定した：

- `{"form":"stored","revision":<正の整数>}`
- `{"form":"in_place","sha256":<64桁16進>,"checked_at":<TZ付きISO 8601>}`

`form` は必須。形式同士のフィールド混在は拒否。別フィールドの有無から
形式を推測しない。`parent_revision.form` は親の body.mode と一致しなければ
ならず、親が `none` の部分記録は登録できない（F013-02）。

`source_range` は型付き和型のみ（byte_range／line_range／heading_anchor／
time_range／message_range）。自由記述のみの位置指定は禁止（R010-03）。

## 6. 採番（D3／D4）

- D3：`ulid_issuance.py` ― Monotonic ULID（26文字・接頭辞なし）。
  同一ミリ秒内は乱数部を増分して厳密な単調性を保つ。登録前に
  レジストリで図書館全体の一意性を検査し、衝突は拒否。削除済み ID は
  墓標として保持し再利用しない。本文・分類・親から生成しない。
- D4：`revision_issuance.py` ― stored 専用のレコード単位の単調増加
  整数。初回 1、以後 +1。flock と原子的状態書き込みで排他発行。
  失敗による欠番は許容、巻き戻し禁止、削除後も再利用しない。
  in_place の版識別にこの整数を使ってはならない。

## 7. 読み取り整合性（D5）

`read_consistency.py` ― 対象を一度だけ開き、同一 fd から読み、
前後の fstat（size／mtime_ns／dev／inode／ctime_ns）とパスの実体
同一性（開始時・終了時）を照合する。解析と SHA-256 は同一の読み取り
バイト列から算出する。変更検出時は再取得1回、それでも不安定なら
STALE、読み取り不能なら UNAVAILABLE。メタデータの一致をハッシュ
確認済みとは扱わない（常時ハッシュを計算する）。

呼び出し側の契約（019 監査 第5節の接続条件）：本モジュールは
parent_revision と現在のハッシュの照合を行わない。不一致なら
部分記録を適用せず STALE とする判断は呼び出し側の責務であり、
利便ラッパー `check_partial_applicability()` がその比較を行う。
in_place 部分記録の作成では、ハッシュと checked_at を同一の
読み取りから取ること。許可パスの検証（R017-04）は本モジュールの
前段に置くこと（本モジュールは任意のパスを開く）。

## 8. F019 修正（design-review 監査、REVISE への対応）

- **検証器の Fail Closed の成立（F019-01／02）**：全階層で降下前の
  型検査を徹底し、JSON で表現可能なあらゆる型の組み合わせでも
  例外を漏らさない（型プールによる 1000 件超の変異スイープで
  証明）。加えて各階層に許可フィールド一覧を設け、一覧外の
  フィールドを拒否する。body は mode 別の許可集合とし、
  A 型＋none のレコードに別名フィールドで本文を紛れ込ませる
  迂回はできなくなった。`schema_v2.json` にも同じ制約を反映。
- **意味的検証（F019-03）**：stored の部分記録は親の現在の
  `body.revision` と一致する版を指さなければならない。
  UNCLASSIFIED の軸は node_id／parent_node_id ともに null。
  部分記録の kind／taxonomy_version／provenance に型を強制。
  time_range は文字列ではなく実時刻で比較。message_range は
  message_ids と turn 範囲の排他的な和型として厳密に検証する。
- **採番の永続化（F019-04）**：ULID レジストリと revision 発行器は
  初期化マーカーで「初回初期化」と「状態喪失」を区別する。
  状態ファイルを失った場合は Fail Closed（StateLostError）とし、
  空の状態から再開して過去の ID・版番号を再発行することは
  決してない。状態ファイルの形式は厳格に検証し、破損は
  StateCorruptedError。初期化を含む全書き込みは flock の下で
  行い、置換後は親ディレクトリも fsync する。ULID 発行は
  インスタンスロックで直列化。`create_backup()`／`restore()` が
  状態のバックアップと復元検証の接続点になる。

## 9. F020 修正（design-review 監査、REVISE への対応）

- **採番の巻き戻し防止（F020-01）**：スナップショットに加えて、
  追記型・ハッシュチェーン付きの発行ジャーナルと、状態
  ディレクトリ外の復旧アンカー（高水位点）を併用する方式へ
  改めた。バックアップは世代（ジャーナル seq）で識別し、復元は
  完全性検証を通った最新と証明できるものだけを許す。既存状態
  への上書き、古いバックアップからの復旧は拒否する。状態形式は
  `ulid-registry/2`／`revision-state/2` に上げた。
- **型検証（F020-02）**：任意フィールドの不在と null を区別し、
  全フィールドに定義どおりの型を強制する。ID・所在・分類名は
  空白のみの文字列を拒否する。
- **定義の整合（F020-05）**：`schema_v2.json` は本物の JSON
  Schema（draft 2020-12）になった。構造部分（許可フィールド、
  mode 別・和型の oneOf、型、必須）は実スキーマとして表現し、
  表現できない制約はファイル内の `x-custom-constraints` に
  明示した。検証の正本は引き続き `schema_v2.py` であり、両者の
  整合は定義差分試験（TYPE_TABLE との機械照合）で担保する。
- **D5 の時刻結合（F020-03）**：`ConsistentRead` は成功した
  試行の `read_completed_at`（TZ付き）をハッシュと対にして
  返す。in_place の parent_revision は
  `create_in_place_parent_revision()` が同一読み取りから
  機械的に構築する。
- **削除の終端性（F020-04）**：削除済みレコードへの revision
  発行は拒否する（DeletedRecordError）。再登録 API は Phase 1
  では設けない。

## 10. 版の履歴（3.0-g1、4.0-g1）

版番号の規則（D1）：旧版のリーダーが黙って読めない変更は、
メジャー版を上げる。`-g1` は G2 系の世代表記で不変。

- **3.0-g1（アクセスフィールド）**：レコードレベルの任意
  フィールド `access`（参照可否の分類）を追加した。2.0-g1 の
  検証器は `access` を持つ目録を未知フィールドとして 426 件
  拒否した（実測）ため、黙って読めないことが実証され、2 → 3
  に上げた。
- **4.0-g1（チェックポイントフィールド）**：レコードレベルの
  任意フィールド `checkpoint`（締切からの段階の鎖）を追加
  した。3.0-g1 の検証器は `checkpoint` を未知フィールドとして
  拒否するため、同規則で 3 → 4 に上げた。
- `classify_schema` の扱い：4.0-g1 が現行（kind は "v2"）、
  1.0-g1 は legacy（識別のみで変換しない）、2.0-g1 と 3.0-g1
  は superseded（kind は "unknown"、版が置き換え済みである
  旨の problem を返し、黙って変換しない）。同梱サンプルの
  `samples/sample_catalog_v2.json` は 2.0-g1 の形の実例として
  残してあり、現行検証器にかけると superseded と識別される
  のが正しい挙動である。4.0-g1 の実例は
  `samples/sample_catalog_v4.json`。

## 11. アクセスフィールド（3.0-g1 で追加）

- `category` はアクセス方針の5区分（通常参照／目的限定／
  明示許可／禁止／公開可）のいずれか。`purposes` は
  目的限定 のときだけ必須で、それ以外では持てない。
  `public_distribution` は 公開可 でのみ到達可能で、
  目的限定 の purposes にも、明示許可の内側にも置けない
  （G3-01、C22）。
- `explicit_permission`（明示許可のときだけ持てる）は
  `granted_by` が `owner` 固定、`purposes` が必須で、所有者の
  直接決定への参照 `decision_reference` を完備しなければ
  ならない。参照は形式（`<store>:<locator>`、store は
  review／state／note／log）だけを検証し、参照先の存在は
  スキーマでは証明しない（人手の照合手続きの担当）。
- `access` の無いレコードは有効で、意味は UNDETERMINED
  （未判定）である。

## 12. チェックポイントフィールド（4.0-g1 で追加）

- 役割の正本は分類軸 `checkpoint_role` で、レコード最上位に
  役割フィールドは置かない。フィールドの契約は
  `docs/specs/checkpoint_field_contract.md` に切り出した。
- 形は2つだけが合法である：チェックポイントの印を一切
  持たない通常レコードか、印を完備した完全形か。中間は
  拒否し、明示的な `checkpoint: null` も拒否する。
  チェックポイントを持つレコードは stored 本文＋正本性 B
  が必須。
- 制約の番号対応：フィールド契約の CC-9〜CC-15 は、
  `schema_v2.json` ではアクセスの制約が CC-9 を占めるため
  CC-10〜CC-16 として宣言してある（順序と内容は不変）。
