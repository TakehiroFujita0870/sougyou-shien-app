# Founder Graph データモデル正本

本書は保存単位、意味関係、改訂、根拠、削除、検索の契約を定める。製品体験は[製品方針](founder-graph-pivot.md)、検証範囲は[現況](../operations/nebula-current-status.json)と現行コードを参照する。人が読む新規レポートは Markdown を正本とし、旧形式の章本文も保持する。

対象の系列と個別の版を区別し、根拠のある事業上の関係を、保存や版管理のための接続と分ける。ChatGPT には明示した共有範囲だけを返す。

<a id="r-schema"></a>

## R　現行の保存構造と、用途別の表に移す設計

**設計段階。** 現在も PostgreSQL を使っている。以下の新しい表はまだ存在しない。新たな保存契約はこの節、採否・作業順・切替条件は[全体計画の R](nebula-implementation-master-plan.md#r-roadmap)を正本とする。後段の v2 は旧形式の読解と互換性確認に使う。旧ラベルは作成すべき表の一覧ではない。

### 現行の棚卸しと移し先

| 今動いている仕組み | 何を正として読むか | 移行時の扱い |
| --- | --- | --- |
| `nebula_graph.nodes / relationships` | 移行時の原行と解析用データ。本文内の `payload_json` がさらに文字列の場合がある | 原行は無変更で保全。旧内部番号をアプリの ID に使わない |
| `runtime_nodes / runtime_relationships / aggregate_snapshots` | クラウド稼働後の追加と既存記録の差替え | 同じ時点の `base_nodes / read_nodes / read_relationships` で有効な重なりを解決。原行と差替え履歴も別に照合 |
| `import_chunks / schema_definitions` | 移行単位、整合性、旧制約の記録 | 復旧用に保持。創業知識や現用の制約に数えない |
| `runtime_receipts`、旧監査、履歴、処理待ち、ロック | 再送の結果、変更経緯、実行状態、排他制御 | 受付結果は継続。履歴・処理は専用表へ。旧ロックは稼働権限として復活させない |
| `search_documents / search_index_queue / search_source_generation / audit_projection` | 日本語検索と監査の派生データ、保留中の更新 | 検索方式と更新待ちを維持。本文の正本にしない。新旧の世代・有効期限を混ぜない |
| `nebula_migration`、`nebula_feasibility`、`nebula_search_extensions` | 暗号化した保全資料、試験用の表、検索拡張 | 復旧経路と拡張を保護。試験領域を取り込まない。別アプリの `public` には手を触れない |

**四つの母集団を分ける。** 全版・運用記録を含む物理行、本人が現在使える業務記録、ChatGPT に共有できる投影、星空が表示する範囲は異なる。さらに検索索引は検索用文章がある対象に限る。件数比較は同じ本人・時点・版・共有範囲・重複排除規則・ページ条件で行う。実測値や本文を公開するテストデータにはしない。

### 新しい表の読み方

- 同じ `nebula_graph` 内に追加する。別サービス、別プロジェクト、別のグラフ専用データベースは作らない。表名は案。下記の `id` と参照列は既存文字列をそのまま使う。すべての主キー・外部キー・一意制約・検索用索引の先頭に `owner_id` を含める（表内は省略）。時刻はタイムゾーン付き、版・順序・文字位置は整数、確信度は未設定または 0〜1。
- `record_versions` は識別子・版・権限だけの台帳。業務本文・自由な属性袋・汎用の線は置かない。個別表と同一 ID で一対一に結び、種別定数と複合外部キーで誤接続を拒否する。対象種別に必要な個別行の欠落は確定時に拒否する。履歴を連鎖削除しない。
- 版ごとの `id` と同一対象を追う `family_id` を分ける。既存の系列識別子を優先し、ない場合は検証済みの前版系列の先頭 ID を使う。単発は自分自身。系列不明なら保留。初版が 0 の記録は 0 のまま。版番号がない不変記録だけ内部順序を別途持ち、外部に架空の版番号を返さない。
- 本文に版番号のない旧資産は、外側の初版 0 と前版なしを保全する。既存の初版判定に合う場合だけ、現在の読取と同じ初版 1 として扱う。原行の 0 を全種別で一律加算しない。
- 同じ種別・系列・版は一意。前版は同じ種別と系列に制限し、分岐・循環を拒否。系列ごとに現行印のある行を部分一意索引で最大一つにし、確定時に一つあることを検査。アーカイブも現行印を持ち、除外した後に過去版を繰り上げない。更新時は現行行をロックし、期待した ID と版を比較して、新版追加・現行印切替・受付結果・履歴・検索更新予約を同時確定する。版本文は不変。

| 表案 | 一行の単位と主要列 | 結合条件・整合性 |
| --- | --- | --- |
| `record_versions` | 識別できる業務記録の一版。`id, kind, family_id, revision, prev_id, is_head, status, egress_policy, created_at, updated_at, provenance` | 主キー `id`、一意 `(kind,id)`。`(kind,family_id,revision)` と前版・現行印は上記の規則。来歴は送信可否を独立検査 |
| `ideas` | 案の一版。`id, title, summary, description, source_text, tags` | 旧 Idea の各版。本文と入力原文を分け、調査済み表示は現行の判定規則から導出 |
| `assets` | 資産の一版。`id, name, asset_kind, home_category, description, details` | 詳細種別と三つの表示区分を維持。追加順は系列の初回作成時刻と ID。旧区分欠落は表示時だけ補う |
| `reports` | 一つの IdeaBriefVersion。`id, idea_version_id, origin, research_state, markdown, body_hash, legacy_sections, summary` | 案の正確な版を参照。レポート系列は案の系列と別管理。現行案に旧版しかない場合は旧版と示し、現行根拠へ付替えない |
| `report_sections` | 一章の索引。`report_id, section_no, start_pos, end_pos, facts, owner_decisions, ai_inferences, unconfirmed` | 主キー `(report_id,section_no)`、章 0〜7。新規は Markdown 本文一つ。位置は再計算可。章別本文しかない旧版は元配列を保持。下書きと空章を勝手に完成扱いしない |
| `section_claims / section_evidence` | 章ごとの主張または根拠。`report_id, section_no, position, claim_id / evidence_id` | 各表の主キーは章キー＋順序。章と対象への外部キー。元の参照順を保ち、URLだけの出典は Markdown から別途表示 |
| `sources` | 出典の系列。`id, title, source_kind, locator, current_version_id` | 現行版への参照は同じ出典に限定。初回は出典と初版の両方を作成してから整合性を確定 |
| `source_versions` | 取得した一版。`id, source_id, locator, retrieved_at, content, content_hash` | 一意 `(source_id,id)`。同じ出典の現行印と出典側の現行版 ID を照合。古い版も原文のまま保持 |
| `passages` | 取得版の一範囲。`id, source_version_id, ordinal, start_pos, end_pos, text_hash, excerpt_or_locator` | 一意 `(source_version_id,ordinal)` と `(source_version_id,id)`。原文内の位置・内容を検査。非共有本文の所在を外部へ返さない |
| `claims` | 検証できる一主張。`id, text, claim_type, classification, confidence` | 事実・本人判断・AI推論・未確認を区別。旧主張側の根拠列は有無・順序を保全し、根拠側の参照と照合 |
| `evidence` | 一つの根拠。`id, claim_id, source_version_id, passage_id, material_id, start_pos, end_pos, content_hash, locator, polarity, confidence` | 主張・版・範囲は旧形式に限り下記の条件で未設定を許す。支持・反証・中立を保持。旧抜粋は権限付きで保全し、通常の共有投影に混ぜない |
| `facets` | 再利用する分類語。`id, namespace, value, normalized_value` | 分野と正規化値で検索。同名を理由に自動統合しない。分類語そのものと分類を付けた判断は別 |
| `relations` | 根拠付き関係の一版。`id, from_kind, from_id, predicate, to_kind, to_id, basis, report_id, report_revision, section_no, quote_start, quote_end, confidence, valid_from, expires_at` | 両端の種別＋IDを台帳で検査。関係系列は旧 `assertion_family_id` を維持。根拠版と章、期間、自己参照、状態を検査。前向き・逆向き索引を付ける |
| `relation_evidence` | 関係の裏付け一件。`relation_id, evidence_id, position` | 主キーは両 ID、関係内の順序は一意。外部根拠なら該当章の根拠集合と突合。複数根拠があっても事業上の線は重ねない |
| `campaigns / research_runs / decisions` | 許諾の目的・範囲・上限・期限・対象案、試行ごとの許諾 ID・時刻・結果、個別判断の文と参照先 | 各 `id` は台帳を参照。試行と許諾を対応付ける。旧許諾内容・参照配列は版付きで保存。過去調査を新たな外部調査の許可に転用しない |

**根拠の移行規則**　[保存時の検証](../../backend/nebula/founder_graph.py)と[現在の関係を読める条件](../../backend/nebula/founder_graph_read.py)を分ける。

- 引用範囲付きは主張・取得版が両方必須。同一版の範囲への複合外部キーを張り、位置の対、内容の照合値、原文の来歴を検証する。旧資料 ID や抜粋との併用を拒否する。
- 旧資料 ID を使う経路は、主張か取得版の少なくとも一方を持ち、引用範囲を持たない。主張なし・位置なしでも旧版の記録と関係からの参照を失わない。どちらの形式にも合わない原行は別に保全し自動補完しない。
- 旧 `chunk_id` から資料の範囲と取得版をたどれても、引用の開始・終了が保存されていない例がある。`content_chunk_id` への単純な改名や全文引用への置換をしない。旧根拠の ID、元の参照先と関係側の参照順を本人限定で保全し、検証済み根拠や検索用の原文に昇格させない。共有できる主張自体は独立に検索する。
- 関係から根拠への参照は主張を経由しない。参照を残すことと ChatGPT への開示は別判定。現行の正式な外部根拠としては、有効な主張・範囲・現行出典版・各接続の一意性を含む既存検査を引き継ぐ。旧資料を移しただけで有効扱いにしない。旧形式の線が欠けたときは出典を保存できても、根拠の検証を通過したことにはしない。

### 運用・保全と移行時だけの表

| 表案 | 記録単位 | 保つ条件 |
| --- | --- | --- |
| `graph_jobs` | `job_id, report_id, report_hash, state, candidate_manifest, attempts, next_attempt_at, lease_token, lease_until, error_code` | レポート版と処理の識別子で再送を排除。未提出と空配列を区別。候補に本文を複製しない |
| `events` と既存 `runtime_receipts` | 変更ごとの操作・対象・旧版・新版・時刻・理由、受付キーごとの入力指紋・応答 | 本人＋受付キーを一意にする。同じ内容なら既存結果、内容違いなら競合。旧監査と履歴は外側の履歴 ID と対象 ID を区別。新しいログに原文を出さない |
| `migration_map`（移行期間） | 世代、旧種別・内部キー、移し先、正規化前後の照合値、判定・理由 | 旧行ごとに移行、運用記録、保全のみ、要確認のどれか一つを記録。複数の旧表から同じ関係を二重作成しない |
| `change_journal`（切替・復帰期間） | 同一取引で採番する変更、前後の版と復帰に必要な差分、受付キー、反映記録 | 本人用保全領域に限定。別経路へ同時書込しない。再生は確定順・冪等に行い、差分をログや外部へ送らない |
| 既存検索・監査表 | 検索文と埋め込み、更新待ち、世代、閲覧許可別の集計 | 再生成できる派生物を業務台帳に入れない。切替時に世代を変更。個人用・共有用を分離し、期限到来や非共有化でも即時に無効化 |

JSON は再利用する固定構造の補足・外部応答・旧版保全に限る。検索、照合、結合に使う ID・種別・版・状態・期間・共有区分を JSON の解析に依存させない。移行時は既知の全フィールドを列・補足・保全のいずれかへ対応付ける。対応不明は切替を止め、欠落を既定値で埋めない。

<a id="r-ontology"></a>

## R　オントロジーと読み取り規則

オントロジーは「何を同じものと数えるか、どんな言葉で結べるか、何を根拠にできるか」を決める小さな辞書とする。専用の推論サーバーは置かない。書込口、整理処理、検索、監査、画面で同じ規則を使う。

### 概念の区別

- **案**は一つの事業仮説。書き直しは同じ案の別版、独立して評価する派生事業は別の案。**レポート**はその時点の理解。章・引用を別の事業案として増やさない。
- **強み・経験**は使える資産、**弱み・迷い**は行動を妨げる条件、**判断基準**は選択を繰り返すときの物差し。**判断**は特定の案で実際に選んだこと。ある案での判断から本人全般の原則を推定しない。
- **出典 → 取得版 → 引用範囲**は資料の来歴。**主張 ← 根拠 → 引用範囲**は検証経路。主張の性質、資料の支持方向、関係の確からしさは別々に保持する。出典 URL があるだけで事実認定しない。
- **分類**は複数付与できる。初期候補は「顧客」「課題」「提供価値」「事業形態」「業界」「地域」。既存の分類と原語を保ち、未分類も許す。顧客名・市場規模・顧客の困りごとの主張を一つの分類語で代用しない。業界は人脈の強さを表さない。
- **人・組織**と**調査許諾・試行**は別概念。未実装の人脈登録画面や新たな本人情報の収集は今回の移行に含めない。現在の棚卸しに Person / Organization の実体行はない。実行前に再走査し、人物・組織の実体や未対応の端点を見つけた場合、非公開で原行を保全して切替を止める。連絡先を分離した専用表と権限試験を追加するまで進めない。

### 関係の辞書

以下は `save_idea_brief` が受け取る候補に対する範囲。現行の [候補検証](../../backend/nebula/relation_candidate_manifest.py)と[接続可能な種別](../../backend/nebula/founder_graph.py)の積集合を使う。どちらかの端は保存対象の案でなければならない。辞書の全組合せを新しい入力経路として公開しない。

| 意味 | 向き・既存の語彙 | 採用条件・反例 |
| --- | --- | --- |
| 活用する | 案 → 強み・経験 / 別の案　`REUSES` | 何を使うかを示す。似た文章だけでは採らない |
| 判断に用いる | 案 → 判断基準　`REUSES` | 実際に選択の根拠にした記述が必要。表示名だけを区別し、旧関係を別の語へ書き替えない |
| 能力が必要 | 案 → 能力を表す資産　`REQUIRES_CAPABILITY` | 判断基準・弱みへの使用は禁止。必要性と既に活用していることを区別 |
| 課題に応える | 案 → 主張　`ADDRESSES` | 解こうとする課題が特定できること。資料への単なる言及は対象外 |
| 派生した | 新しい案 → 元の案　`DERIVED_FROM` | 別案を生んだ経緯が必要。改訂は前版参照で表す |
| 分類する | 案 → 分類語　`CLASSIFIED_AS` | 対象と分類を支える箇所を検査。共通の分類から事業間の関係を自動確定しない |
| 調査で評価した | 案 → 調査許諾単位　`EVALUATED_BY` | 判断基準への関係に流用しない。通常の会話から架空の許諾を作らない |
| 顧客に提供する・競合する | 案 → 人 / 組織　`SERVES`、案 → 案 / 組織　`COMPETES_WITH` | 既存の本人範囲内で相手を特定できる場合だけ。未対応の人物登録は開放しない |
| 成立に依存する | 案 → 案 / 資産　`DEPENDS_ON` | 成立に必要な前提を示す。単なる懸念に付けない |
| 統合する | 同種間　`MERGED_INTO` | この入口では案同士。本人確認なしの確定・統合は禁止。統合履歴を新しい事業上の類似性に数えない |

弱みを無理に結ぶ語は増やさない。明示された阻害条件を発見できた場合は「阻害する」の新設を別途検討し、現段階では未解決として残す。逆向き検索は同じ一行を逆にたどる。対称関係の逆辺や、推移的に作った辺を追加しない。

**架空の例**　共同配送案が「既存店で先に試す」という基準をレポートで用い、配車経験を必要とする場合、後者は「能力が必要」、前者は「判断に用いる」。同じ基準を使う別案は検索で発見できるが、両案が提携しているとは記録しない。記事が実証費用に異論を唱えた場合は、費用の主張への反証として残す。

### 採否・可視性・検索

1. 候補の受付結果と本文を先に確定する。既存の二段階保存を保ち、候補エラーで本文を失わない。候補キー、同一端点・語彙、系列と最新版を照合し、旧手動登録も重複させない。未提出、明示的空配列、処理済み、失敗は別扱い。
2. `brief_hypothesis` は仮説。現行の案とレポート版・本文指紋・一意な引用位置または章を確認し、提案として扱う。`external_evidence` は同じ章の有効な根拠と出典の版を検査する。引用は保存時の文字列の Unicode 文字位置で始点を含み終点を含まない。章の曖昧さ、引用不一致、古い版を推測で直さない。 旧関係の参照版番号は任意であり、欠落だけを無効理由にしない。保存されていれば版一致を検査する。
3. 提案・推論・確認済みの区別を返す。拒否・撤回・失効・置換済み、無効な根拠、将来開始、期限到来、削除済み端点は現行から除く。判定は取得時刻にも行い、古いキャッシュや前版へ抜け道を作らない。数値の確信度だけで自動確定しない。
4. 画面用の本人範囲と ChatGPT 用の共有範囲を分ける。所有者、状態、項目ごとの送信許可、参照先の有効性を先に判定する。非公開の端点・関係・件数・引用・保留理由・カーソルが共有範囲の結果へ影響しないことを対照試験する。資料本文が非公開でも既に共有可の出典情報だけ返せる場合がある。
5. 監査は意味・根拠・管理を別集計する。現行互換の結果を確立した後、次版では共有可の主張と根拠、および根拠と取得版の対応を、**保存済みの参照から**一回ずつ導く。主張側の逆引き配列が空でも、根拠側の明示参照を検証する。非空の相互参照が矛盾する場合は保留。関係自体の公開可否も検査し、非公開の引用範囲の ID・本文は経路に含めない。
6. 入出次数ともゼロを孤立とし、別に「意味関係がない案・資産」を数える。現行関係は種類・向き・両端で重複排除し、根拠件数や内部の関係レコードを加算しない。連結成分は向きを無視する。本人・投影版・世代・期限に結び付くカーソルで走査し、変更時は混在させず再開方法を返す。
7. 日本語の文字一致と意味検索を併用して候補を集め、許された関係を前後にたどり、根拠付きで再順位付けする。分類から候補を絞っても直接一致を落とさない。所有者・種別・状態・現在版、両端、根拠の逆引き、待機期限の索引を使う。全版の本文展開を通常検索や星空の初回表示で行わない。

### 実装上の境界

- `nebula_graph` を外部のデータ API に公開しない。匿名・一般ログインへの権限を付与しない。表ごとの行制限、実行者の権限を使うビュー、所有者付きの外部キー、用途別の最小権限を併用。管理者権限の接続を通常処理に使わず、監査・整理・試験データの削除権限を区別する。
- 既存の検索語と共有可の検索用文章だけを許諾範囲で Cloudflare の検索モデルへ送る。索引更新前の再検証、モデル停止時の文字検索、書込直後の対象更新、期限付き再試行を残す。無断の全件再送は行わない。
- 移行前の[監査処理](../../backend/nebula/graph_admin_audit.py)、[クラウドの受付口](../../cloud/python-domain-spike/src/mcp_routes.py)、[バックアップ](../../backend/nebula/founder_graph_postgres_backup.py)を比較基準にする。旧形式のバックアップを新しい表の復元証拠として扱わない。
- 制約と権限の参考は [PostgreSQL の制約](https://www.postgresql.org/docs/current/ddl-constraints.html)と [Supabase の行制限](https://supabase.com/docs/guides/database/postgres/row-level-security)。

## 旧形式と継続する論理契約

以下のノード、ローカル保管、Neo4j の物理構成は旧版の用語を含む。クラウドでの所在は[現行の棚卸し](#r-schema)を参照し、モデル化・改訂・根拠・共有の規則を引き継ぐ。

新規の題名・要約・主張・分類語・事業評価は日本語を基本とする。資料の原題、固有名詞、URL、引用は原文を保持する。Neo4jの型名・関係識別子は安定した保存契約として維持し、利用者向け画面では日本語の名称へ投影する。既存本文の一括翻訳は行わない。
## モデル化の判定規則

情報を新しいノードにする条件は次のいずれかである。

1. 独立したIDとライフサイクルを持つ。
2. 二つ以上の対象から参照される。
3. 根拠、送信区分、訂正履歴を単独で持つ。
4. Graph traversalの始点または終点になる。
5. 引用、判断、実験、レポートからIDで参照される。

上記を満たさず、一つのrevisionに従属するscalar、短い文字列、順序付き小配列はpropertyにする。binary、長文原本、秘密情報はNeo4j propertyへ複製せず、local content storeへ置いてhashとlocatorだけをGraphへ保存する。

## schema v2のノード単位

### 安定anchor

安定anchorは同一物を表し、訂正でIDを変更しない。表示内容はCURRENT_REVISION先から取得する。

| Label | 一ノードの単位 | 安定ID | 主な索引field |
| --- | --- | --- | --- |
| OwnerProfile | 本人一人 | `owner_<uuid>` | owner_id |
| Idea | 一つの事業着想または派生案 | `idea_<uuid>` | owner_id, status, current_revision_id |
| Asset | 本人の知識・経験、創業をためらわせる弱み・迷い、または再利用する判断基準一件 | `asset_<uuid>` | owner_id, asset_kind, home_category, status |
| Person | 同一人物候補の確認後に確定した一人 | `person_<uuid>` | owner_id, status, dedupe fingerprint |
| Organization | 一つの法人、団体、個人事業、非公式チーム | `org_<uuid>` | owner_id, status, normalized_name_hash |
| Source | 一つの原本系列 | `source_<uuid>` | owner_id, source_kind, locator_hash, status |
| ResearchCampaign | 一回許諾した目的、範囲、試行予算 | `campaign_<uuid>` | owner_id, status, authorization_revision |
| Decision | 一つの判断論点 | `decision_<uuid>` | owner_id, status, decided_at |
| Experiment | 一つの可逆な検証 | `experiment_<uuid>` | owner_id, status, deadline |
| InstructionArtifact | 一つのAGENTS.mdまたはSKILL.mdのpath | `instruction_<uuid>` | owner_id, path_hash, status |
| Facet | 再利用する分類語彙 | `facet_<uuid>` | owner_id, namespace, normalized_value |

`Capability`は初期schemaで独立Labelにしない。`Asset.asset_kind=capability`として保存し、Person、OwnerProfile、IdeaからRelationAssertionで参照する。MarketとProductも初期schemaではClaimまたはFacetとして保存し、独立ライフサイクルが必要になった時点でmigration ADRを作る。

アセット画面の分類は`Asset.home_category`の`strength`（強み・経験）、`barrier`（弱み・迷い）、`criterion`（判断基準）を正本とする。既存記録でこの項目がなければ、旧`asset_kind=barrier`だけを`barrier`、他を`strength`として表示する。過去データを一括変更せず、既存の詳細な`asset_kind`を分類変更で失わない。判断基準は再利用する選択の物差しであり、個別案について下した`Decision`とは異なる。弱み・迷いを強みとして`REUSES`へ結び付けない。判断基準を実際に使った案には根拠付きの`REUSES`候補を付けられるが、能力や強みとして表示しない。ChatGPTへ返すのは明示的に共有可能とした短い記述だけで、機微な詳細の既定値は非共有とする。

### 不変ノード

不変ノードは作成後に本文を更新しない。訂正は新しいノードとSUPERSEDESで表す。

| Label | 一ノードの単位 | 必須field |
| --- | --- | --- |
| EntityRevision | anchor一件の一版 | id, entity_id, entity_type, revision, payload_schema, public_payload_json, local_content_ref, content_hash, created_at, provenance_id |
| SourceRevision | Source一件の一取得版または一編集版 | id, source_id, revision, locator, content_hash, captured_at, egress_policy |
| ContentChunk | SourceRevision内の引用可能な一範囲 | id, source_revision_id, ordinal, char_start, char_end, text_hash, textまたはcontent locator |
| Claim | 一つの主語・述語・目的語または一つの数値仮説 | id, claim_type, text, confidence, status, created_at |
| Evidence | 一つのClaimと一つの保存済みContentChunkの対応 | id, polarity, source_revision_id, content_chunk_id, char_start, char_end, content_hash, confidence, egress_policy |
| RelationAssertion | sourceとtarget間の意味関係一件 | id, owner_id, assertion_family_id, revision, predicate, basis, status, confidence, valid_from, expires_at, supersedes_id, provenance_id, egress_policy |
| CampaignAuthorizationSnapshot | Campaignで本人が許諾した目的、範囲、送信field、試行予算の一版 | id, campaign_id, revision, purpose, scope_hash, field_categories, run_budget, expires_at, authorized_at |
| ResearchRun | 一回の独立調査 | id, campaign_id, input_snapshot_hash, model_snapshot, status, started_at, completed_at |
| ReportVersion | 一回確定した8章レポート | id, campaign_id, parent_report_id, status, created_at |
| ReportSection | ReportVersion内の一章 | id, report_version_id, section_id 0-7, content_hash |
| AuditEvent | 一つのwrite command結果 | id, operation, actor, target_id, idempotency_key, payload_fingerprint, occurred_at |
| Attachment | local content store内の一blob | id, sha256, media_type, size_bytes, relative_locator, encryption_state |

ContentChunkは原文の構造境界を優先し、目標1,200〜2,400 Unicode文字、上限4,000文字とする。表、見出し、段落を途中で切らない。各chunkはchar offsetとhashを持ち、原本を変更した場合は既存chunkを更新せず、新SourceRevision配下へ再生成する。

## Sourceの粒度

Source一件は「同じlocatorで更新される原本系列」とする。

| 入力 | Source単位 | SourceRevision単位 |
| --- | --- | --- |
| ChatGPT会話 | 保存対象となった一発言または選択範囲 | 原則一版。訂正保存時だけ次版 |
| 名刺 | 一枚の名刺画像または一件のCSV row | OCR、手修正ごとに新しい版 |
| ファイル | 一つの論理path | content hashが変わるごとに新しい版 |
| Web | 一つのcanonical URL | 取得content hashが変わるごとに新しい版 |
| AGENTS.md / SKILL.md | 一つの絶対pathとscope | hashが変わるごとに新しい版 |
| 手入力メモ | 一つのメモ | 保存確定ごとに新しい版 |

会話thread全体を一つの巨大SourceRevisionにしない。conversation IDとmessage IDはmetadataとして保持し、保存対象発言だけを独立Sourceへする。

## revision契約

1. anchor IDは変えない。
2. EntityRevisionは`(owner_id, entity_id, revision)`で一意にする。
3. 版番号の起点は型に従い、既存番号を維持し、後続版を順番に追加する。
4. 新revision作成とCURRENT_REVISION差し替えを一transactionで行う。
5. 過去revisionを更新しない。
6. Correctionは旧revision ID、新revision ID、理由、actor、時刻をAuditEventへ記録する。
7. Claim、RelationAssertion、ResearchRun、ReportVersionは不変とし、訂正時はSUPERSEDES chainを作る。
8. current pointerが二件、欠落、別ownerを指す場合はwriteをrollbackする。

## IdeaBriefとMarkdown読取projection

`IdeaBriefVersion.report_markdown`がある版では、それを人が読むレポート本文の正本とする。新しい調査済み保存は本文をMarkdownで検証し、`sections`には章ごとのfacts、inferences、unconfirmed、owner_decisions、Claim ID、Evidence IDを保持する。章本文を`sections[].content`へ重複入力する必要はなく、互換のため受け取った場合も新しい保存版には残さない。

read adapterはMarkdown本文を変更せず、T-3a parserが返す文字offsetから必要な章本文を読み取り時に導出する。derived bodyは既存APIの`sections[].content`形状を維持するための応答値であり、別の保存正本ではない。Markdownがない既存Briefは、旧`sections[].content`をそのまま返す。

正規見出しが重複・順不同でprojectionがambiguousの場合、Markdown由来の章本文を空にし、URLの章対応とその版を根拠とするrelation pathを返さない。公開URLは`citation_metadata`で検証したURL-onlyリンクとしてEvidence citationsと別に投影する。Evidence citationsは既存`evidence_ids`から所有者、状態、shareability、現行Source系譜を検証したものだけを返す。見出しやURLが存在するだけではClaim・Evidenceを生成しない。

## RelationAssertion契約

業務上の意味関係は、根拠と状態を持つ RelationAssertion の各版を正本とする。

RelationAssertionは次の構造edgeを持つ。

- `ASSERTS_FROM` → source anchorまたはClaim。
- `ASSERTS_TO` → target anchor、Claim、Facet。
- `EVIDENCED_BY` → Evidenceを0件以上。inferred、confirmedは1件以上を必須にする。
- `SUPERSEDES` → 直前のRelationAssertion。状態変更時に使用する。

`basis=external_evidence`はsource-grounded Evidenceを必須とする。`basis=brief_hypothesis`はIdeaBrief由来の未確定な`proposed`関係であり、ownerが明示した事実・判断とは区別し、Ideaと正確な最新IdeaBriefを参照する。内部candidate-manifest validatorは、最新BriefのID・revision・Markdown fingerprintに結び付くbounded候補だけを受け入れ、T-3a投影による一意な可視引用または曖昧でない正規章を根拠位置として解決する。`brief_hypothesis`候補はEvidenceを持たず、`external_evidence`候補は選択章へ登録済みのactiveかつsource-groundedなEvidenceだけを参照できる。候補IDは同じBrief版・根拠位置・関係内容から決定的に生成し、再送時に変わらない。T-5 MCP入口は3つのBrief保存ツールで任意の`relation_candidate_manifest`を受け付ける。raw inputは`{version: 1, idea_id, candidates}`で、呼出し側はサーバー生成Brief ID、revision、Markdown hashを指定しない。入口は保存対象Ideaとの一致と64 KiB上限を確認し、validatorは保存後の正確なBrief ID・revision・Markdown fingerprintへ候補を結び付ける。

`REUSES`はIdeaからAsset、または別のIdeaへ向けられる。Idea→Ideaの`REUSES`は過去の案を新しい案の中で再利用することを表し、再利用する要素が別Assetノードとして登録されていない場合にも使える。`DERIVED_FROM`は案の由来・派生元を表し、既存案を材料として再利用することとは区別する。その他のendpoint組み合わせは各predicateのdomain allowlistに従う。

同じ保存呼出しのPhase 1ではBrief、write receipt、pending GraphJobを原子的に保存し、レポート本文を候補エラーで失わない。commit後のPhase 2は対象jobだけをclaimし、最新Idea/Brief/Evidenceを検証した候補payloadを`persist_candidate_manifest`で永続化してからRelationAssertion適用へ進む。payloadは候補ID、node ID/kind、predicate、basis、Evidence ID、Brief binding、根拠offset/章indexだけを保存し、quoteやレポート本文を複製しない。`relation_candidate_manifest`省略時はjobを未評価の`pending`として残し、`candidates: []`は候補なしを明示レビューした結果として完了させる。receiptはGraphJobの`pending`/`leased`/`succeeded`/`failed`/`superseded`状態（または状態を取得できない場合の`unavailable`）を示し、候補適用済み件数を推測して表示しない。候補検証・適用が失敗してもBriefとreceiptは残し、GraphJobの状態とsafe error codeを真実どおり返す。

Given: 3つのBrief保存ツールにboundedな候補manifestが同じIdea IDで渡される。When: Markdown付きBriefを保存する。Then: Briefとpending GraphJobはPhase 1で保存され、対象jobのPhase 2で検証済みかつquoteを含まないpayloadが保存され、receiptは適用完了を主張しない。

Given: 候補manifestのvalidationまたは適用が失敗する。When: Brief保存呼出しが完了する。Then: 保存済みレポートとwrite receiptは残り、GraphJobはpending、failed、superseded、または状態を取得できない場合のunavailableを返す。

下書きと`prior_research_import`ではCampaign Runを要求・捏造せず、外部事実とBrief由来の仮説は別basisとして読み手にも示す。

RelationAssertionは支持箇所のlocatorとして任意の`based_on_brief_revision`、`based_on_brief_quote_start`、`based_on_brief_quote_end`を保持できる。offsetは当該BriefのMarkdownにおけるUnicode文字位置の半開区間で、引用本文はRelationAssertionへ複製しない。読取時はowner・現行Idea・最新かつ共有可能なBriefとrevisionを再検査する。quoteはoffsetが一意で可視、章対応が曖昧でない場合だけMarkdownから短く復元し、失敗時は返さない。旧payloadでlocatorがないものも読み取り可能とし、保存時にquoteを推測しない。

IdeaBriefが新しい版へ進んだ場合、旧版を参照するRelationAssertionは削除せず、検索・読取から隠す。新しい関係は現行Ideaと最新IdeaBriefだけを参照する。

`assertion_family_id`は同じ主語、predicate、目的語の訂正系列を表す。訂正時は旧assertionを書き換えず、同familyでrevisionを一つ増やし、SUPERSEDESで直前版に接続する。

predicate allowlistの初期値は次とする。

- REUSES
- ADDRESSES
- DERIVED_FROM
- WORKS_AT
- HAS_CAPABILITY
- REQUIRES_CAPABILITY
- CAN_CONTRIBUTE_TO
- INTRODUCED_BY
- CLASSIFIED_AS
- EVALUATED_BY
- BASED_ON
- SERVES
- COMPETES_WITH
- DEPENDS_ON
- MERGED_INTO

Lunaはpredicate候補を生成できるが、allowlist外の値を保存できない。CAN_CONTRIBUTE_TO、INTRODUCED_BY、MERGED_INTOは本人確認前にconfirmedへできない。

## 構造edge

構造edgeはアプリが決定的に作成し、Lunaへ選択させない。

| Edge | From | To | 制約 |
| --- | --- | --- | --- |
| OWNS | OwnerProfile | 全owner node | 同じownerのみ |
| HAS_REVISION | anchor | EntityRevision | 同じentity_idのみ |
| CURRENT_REVISION | anchor | EntityRevision | anchorごとに一件 |
| HAS_SOURCE_REVISION | Source | SourceRevision | revision連番 |
| CURRENT_SOURCE_REVISION | Source | SourceRevision | Sourceごとに一件 |
| HAS_CHUNK | SourceRevision | ContentChunk | ordinal一意 |
| EVIDENCE_FROM | Evidence | SourceRevision / ContentChunk | 一つ以上 |
| HAS_AUTHORIZATION | ResearchCampaign | CampaignAuthorizationSnapshot | 有効なcurrent許諾は一件 |
| HAS_RUN | ResearchCampaign | ResearchRun | 同じauthorization系列 |
| USES_SOURCE | ResearchRun | SourceRevision | input snapshotに含まれる版のみ |
| PRODUCED | ResearchRun | ReportVersion | ReportVersion.campaign_idとRun.campaign_idが一致 |
| HAS_SECTION | ReportVersion | ReportSection | section_id 0-7を各一件 |
| REFERENCES_CLAIM | ReportSection | Claim | 章で使用したClaimのみ |
| CITES | ReportSection | Evidence | 章の引用対応があるEvidenceのみ |
| GOVERNED_BY | OwnerProfile | InstructionArtifact | 有効なcurrent revisionのみ |
| HAS_ATTACHMENT | SourceRevision | Attachment | hash一致 |

`claim_ids`、`evidence_ids`、`run_ids`、`sources`の配列はschema v1互換のread projectionに限定する。schema v2の正本は構造edgeとし、互換配列とedgeが一致しないwriteを拒否する。

schema v1の`ResearchMaterial`は新規writeに使わない。独立した資料はSource + SourceRevisionへ、引用範囲はContentChunkへ変換し、旧IDはmigration mappingに残す。

## 名寄せとmerge

PersonとOrganizationの自然キーをIDにしない。氏名、会社名、メール、電話は変更または共有されるためである。

名寄せは次の二段階にする。

1. 決定的候補生成: 正規化メールhash、E.164電話hash、名刺content hash、同一locatorを使用する。
2. Luna候補順位付け: 氏名、所属、役職、会話文脈のshareable projectionだけを使用する。

自動mergeは禁止する。本人がmergeを確定した場合、勝者anchorを残し、敗者anchorをarchivedへ変更し、confirmedのMERGED_INTO assertionを作る。旧ID、revision、関係、根拠は削除しない。検索と新規relationは勝者へredirectする。

## privacyと保存場所

| データ | 保存場所 | 検索 | MCP投影 |
| --- | --- | --- | --- |
| anchor ID、status、kind | Neo4j property | 対象 | policy適用後に可 |
| revisionの短い表示field | Neo4j property / payload | 対象 | allowlist fieldだけ |
| 長文原本、binary | local content store | local index経由 | explicit許諾時だけ |
| email、電話、住所、private note | encrypted local contentまたはlocal_only revision | hash候補生成だけ | 既定で禁止 |
| content hash、locator hash | Neo4j property | 対象 |本文を含めず可 |
| model prompt原文 | 保存しない | 対象外 | 禁止 |
| prompt version、model snapshot | AuditEvent / provenance | 対象 |必要最小限 |

fieldにpolicyがない場合はlocal_onlyとして扱う。node単位policyだけで外部投影を決めず、field allowlistを必須にする。

## Graph RAG検索契約

クラウドでは日本語の全文検索と多言語の意味検索を合わせ、現行の意味関係と根拠経路を付けて順位を整える。モデルと取得件数の設定は現行コードを正本とする。

owner、現行状態、削除状態、共有区分で候補と返却項目を制限する。直接一致と関係経路を失わず、改訂・監査用の構造edgeを事業上の関連性に数えない。原文や非公開連絡先は共有可能な投影へ混ぜない。embeddingは再生成できる派生索引であり、正本の内容や根拠を置き換えない。

## 削除契約

- 通常操作はsoft deleteだけを公開する。
- deleted anchorとそのcurrent revisionは通常検索、MCP、現行レポート生成から除外する。
- 過去ReportVersionは削除せず、参照元を`unavailable`としてhash、取得時刻、削除時刻を表示する。
- Attachmentの物理削除は、参照countが0、backup policyを満たす、impact previewを本人が確認した場合だけ別commandで実行する。
- 物理削除commandをMCPへ公開しない。

設計に至る経緯と完了した検査の詳細はGit・PR履歴を参照する。旧fixture件数、未実施扱いのタスク表、旧モデルを使う検索案は現行契約に含めない。
