# Changelog

このファイルには、OCI HPC Trial Pack の主な変更を記録します。

## [Unreleased]

## [v1.7.3] - 2027-01-02

### Fixed

- Controller の Grok Build が Slurm、OCI のインスタンス状態、増設ログを照合し、ジョブの進捗や空きノードの自動削除の目安を日本時間で案内するようにしました。
- ノードの一部を使用中でも追加ジョブを実行できる場合を考慮し、待機理由が不明なときの内部コード表示を抑えました。
- `grok` の既定を HPC 専用のライトモードに変更し、現況確認で読み込む情報とツール呼び出しを削減しました。
- `/oci-cost` と `grok --cost` で記録済みのトークン使用量に基づく OCI 推論料金の概算を円で確認できるようにしました。

## [v1.7.2] - 2027-01-02

### Fixed

- Slurm Autoscaling の cron ログを実行単位で空行で区切り、診断や状態の出力に先立って実行時刻を記録するようにしました。
- Autoscaling の削除確認で、OCI CLI のインスタンス・プールまたはインスタンス構成の一覧取得が正常終了して何も出力しない場合に、空の一覧として扱うようにしました。一覧取得で異常が発生した場合は、削除完了の判定を保留します。

## [v1.7.1] - 2027-01-01

### Added

- Controller の診断スキルに症状別の案内と開発者への引き継ぎ手順を追加し、開発用の Grok Build で調査・修正・テストを行う `oci-hpc-maintainer` を同梱しました。

- Resource Manager に AI クラスタメンテナンスのチェックボックスを追加しました。既定は無効です。有効にすると、主 Controller に Grok Build と `oci-hpc-health` を配備し、Chicago の OCI Generative AI Grok 4.7 で診断 JSON を分析できます。[利用手順](docs/ai-cluster-maintenance.md)
- Generative AI Project と API キーメタデータを扱うため、ルートの OCI Provider を 9.9.0 に更新しました。

### Fixed

- SIMPLE モードで Oracle Linux 9 を選ぶと、Controller と計算ノードに OL9 を使用します。計算ノード用の別イメージを指定しない場合は、初期構築と Autoscaling の計算ノードに Controller と同じ Marketplace イメージを使用します。既存の SIMPLE OL9 スタックでは、適用前に Controller の置き換えが発生するか Plan で確認してください。

- Ansible が Controller に `grok` コマンドと Chicago の Grok 4.7 の `config.toml` を配備し、管理者（Oracle Linux では `opc`）のログイン環境で起動、スキル検出、推論を確認します。

- Controller 上の Grok Build の疎通確認で、利用中のバックグラウンドサービスが受け付けない `shell_environment_policy` を生成しないようにしました。Controller 側の Bubblewrap がファイルとネットワークの隔離を担当します。
- Linux で Grok Build のバックグラウンドサービスが使う `/bin/sh` と補助コマンドを、隔離環境内で読み取り専用に公開するようにしました。

## [v1.6.0] - 2026-10-24

### Added

- Autoscaling の連続作成失敗による新規作成停止と、`status` / `resume` による状態確認・手動再開を追加しました。全キュー共通で既定3回、`0` で無効です。実行中ジョブ・開始済みの作成・既存クラスターの安全な削除は継続します。
- 停止時と失敗後の作成成功時に、既存の管理者通知設定・Topic・再送処理で停止・復旧を通知します。通常の作成成功は通知せず、手動再開後は次の作成成功で復旧と判定します。
- 日本語の状態表示と、試行ID・終了コード・失敗回数の変化を追える英語の診断ログを追加しました。

### Fixed

- `create_cluster.sh` の作成失敗が、通知や後始末の成功によって正常終了扱いになる問題を修正しました。
- 停止中の定期実行で作成予定を表示する問題を修正し、見送り件数を英語ログに表示します。

### 更新時の注意

- 既定で3回の連続失敗後に自動作成が停止し、原因解消後に手動再開が必要です。保存済みの値が `0` の場合は無効のままです。HA の状態は Controller ごとに管理します。更新手順と確認範囲は [v1.6.0 リリースノート](docs/releases/v1.6.0.md)を参照してください。

### 検証

- ローカル回帰テスト674件、失敗0件・スキップ3件。Terraform 構成・書式、Shell / Python 構文を確認しました。最終版の OCI / Slurm 上での実環境確認は未実施です。

## [v1.5.0] - 2026-10-19

### Fixed

- 残存監視が `LC_ALL=C` を設定し、Python 3.6 の OCI CLI / Click が ASCII ロケールとして API 呼び出し前に停止する不具合を修正しました。監視・作成失敗通知の OCI 参照と送信で `C.UTF-8` を明示し、出力も UTF-8 で読み取ります。

- 残存監視の失敗時に例外名しか表示されなかった診断を改善しました。失敗段階・コマンドの種類・終了コード・機密情報を除いたエラー内容を表示し、監視不能通知にもコマンド失敗の診断を含めます。

- FilesのZIPなし保存で、ポップアップを閉じた後に画面左上へ完了・中止メッセージを表示する処理を削除しました。空のメッセージ欄も隠します。

- Open OnDemandのフォルダ容量確認のタイムアウトを既定で300秒に延長しました。ZIPなし保存では標準の容量・制限確認を選択した最上位フォルダで1回だけ行い、子フォルダでの重複した走査を省きます。配下の一覧取得・権限確認とファイルごとの制限は維持します。時間設定は従来のZIP操作にも適用されます。

- FilesのZIPなしダウンロードの進捗表示をポップアップ内へ分離し、長いファイル名でボタンの位置が動く問題を修正しました。ファイル名に代えて「1/100ファイル」の形式と平均転送レートを表示します。

- Filesの「Download（ZIPなし）」が反応しない不具合を修正しました。公開URL `/public/files-direct-download.js` に対応する `/var/www/ood/public/` へスクリプトを配置します。読み込み完了までボタンを無効にし、一覧の初期化エラーも画面に表示します。

- 新規デプロイの OpenComposer History で、キャンセルされた Slurm ジョブを `Completed` と表示する問題を修正しました。`Canceled` を独立した状態として保存・表示し、状態の絞り込み・並べ替え・終了済み判定に対応します。過去履歴の移行・補正は含みません。

### Added

- Resource Manager の既存の作成失敗通知設定を「Autoscaling 管理者メール通知」にまとめ、「管理者へのメール通知を有効化」の1項目で作成失敗通知と残存監視を同時に有効化します。既存の変数名・既定値・通知リソースと作成失敗時の送信処理は維持します。

- Controller 上で OCI・Slurm・inventory を照合する残存計算インスタンス監視を追加しました。作成・削除の停滞、未登録・障害ノード、非永久クラスターのアイドル残存を猶予付きで通知します。監視不能、送信失敗時の再試行、継続・解消通知に対応します。管理者通知の既定は無効で、管理者向け作成失敗通知 Topic を共用します。既存の管理者通知が有効なスタックでは、この版の適用で残存監視も追加されます。新規 Autoscaling ノードにはデプロイ識別タグを付け、既存のタグなし・管理情報なしの野良インスタンスは管理者による明示登録で対象にできます。

- FilesのZIPなし保存は、単一・複数選択とも同じポップアップで容量計算・名前の確認・保存先選択・転送進捗・完了を表示します。計算中は回転するアイコンを表示して名前欄を隠し、計算後に合計サイズ・ファイル数と名前欄を表示します。キャンセルは計算中から転送中まで利用できます。単一フォルダの初期名は元の名前とし、同名がある場合は連番で保存します。

- Open OnDemand 4.2.5のFilesに「Download（ZIPなし）」を追加しました。対応ブラウザで複数ファイルやフォルダを階層ごと保存し、進捗と中止操作を利用できます。既存のダウンロード制限と従来の操作を維持します。通常のファイル領域が対象で、シンボリックリンクは対象外です。

### Changed

- Open OnDemand の Files のアップロード・単一ファイル／フォルダのダウンロード上限を50 GB（50,000,000,000バイト）に変更しました。Nginx の容量制限と Files 配下の Apache 設定も調整し、設定変更時だけ OOD Web プロセスを再起動します。大容量転送の個別シナリオについては、確認結果の内訳を記録していません。

### 検証

- 各ブランチでの動作確認と、統合版の Resource Manager デプロイ成功が利用者から報告されています。マージ後の個別機能の再テストは省略しました。ローカル回帰テストは641件、失敗0件・スキップ4件でした。更新時の注意点は [v1.5.0 リリースノート](docs/releases/v1.5.0.md)を参照してください。

## [v1.4.4] - 2026-10-12

### Fixed

- Autoscaling 作成失敗通知だけを有効にした構成で、通知用 Dynamic Group をデプロイ先リージョンに作成しようとして `403-NotAllowed` になる不具合を修正しました。通知が有効な場合もホームリージョンを取得し、Dynamic Group と IAM Policy をそこに作成します。Topic と EMAIL Subscription の作成先は変更しません。

- 軽量版の Autoscaling 用 playbook でも timezone ロールを実行し、新規計算ノードに controller と同じ `timezone` 設定を適用するよう修正しました。既存環境は controller 上の playbook 更新が必要です。稼働中の計算ノードには自動適用されません。

- Autoscaling 作成失敗通知の冒頭に `Failure phase` を追加し、ログの根拠から「インスタンス作成」「セットアップ」を表示します。判定できない失敗は明示し、セットアップ失敗時は Work Request 欄を省略します。

- Autoscaling の Ansible セットアップ失敗通知から、無関係な「失敗 Work Request を特定できませんでした」の欄を除きました。Ansible 失敗を検出した場合は Work Request の情報取得も省略し、インスタンス作成失敗時の診断は維持します。

- Cluster Network 作成失敗通知で、OCI が内部に作成する Instance Pool の失敗 Work Request を取り逃していた不具合を修正しました。特定した Cluster Network の詳細から所属 Pool の OCID を取得し、その Pool の operation・error・log を削除前に収集します。Terraform state に独立した Pool がない場合も対象とし、同名の別 Pool は採用しません。

- Autoscaling 作成失敗通知は PATH に OCI CLI がない場合も Controller ユーザーの `.local/bin`・`bin` と `/usr/local/bin`・`/usr/bin` を探索します。再送 cron の PATH にユーザーの配置先を追加し、情報取得失敗の理由をメールにも記載します。Terraform の接頭辞を除いて Ansible の失敗タスク名と複数行の理由を抽出し、末尾の重複表示を避けます。

- Autoscaling 作成失敗通知の OCI 情報取得・メール送信を Python 3.6 対応の subprocess 引数に変更しました。Oracle Linux 8 の Controller で `capture_output` の TypeError により原因保存・通知前に停止する不具合を修正しました。Python 3.6 相当の呼び出し制約で、情報取得失敗時の診断保存と送信失敗後の再送を検証します。

### Added

- Autoscaling の計算ノード作成失敗を、Slurm ジョブ通知から独立した OCI Notifications Topic / EMAIL Subscription で管理者へ通知できるようにしました。Terraform / Ansible と OCI Work Request の診断を後始末前に保存し、送信失敗時は Controller 上で再試行します。初期設定は無効です。

### Changed

- OL8 のインポート用 Custom Image の既定 URL と表示名を v1.3 から v1.4 に更新しました。SIMPLE / ADVANCED と Resource Manager の既定値を揃えています。既存スタックでは構成 ZIP と保存済み入力値を確認し、Plan でイメージ・ノードの置換対象を確認してください。

### Compatibility / 検証

- Ubuntu のデプロイエラー修正後、利用者から現状の動作確認完了報告を受けています。構成・個別シナリオの内訳は未確認です。通知の初期設定は無効のまま維持し、既存環境の更新方法とローカル検証の範囲は [v1.4.4 リリースノート](docs/releases/v1.4.4.md)に記載しています。

## [v1.4.1] - 2026-10-11

### Fixed

- OpenComposer の MPI プロファイルで、`VM (TCP)` と `BM Standard (TCP)` の Intel MPI オプションに `-genv I_MPI_COLL_EXTERNAL 0` を追加しました。既存環境は Open OnDemand role の再適用が必要です。

- OpenComposer History の Start Time・End Time を Submission Time と同じ `YYYY-MM-DD HH:MM:SS` 形式に揃え、日付と時刻の区切りを空白にしました。

### Changed

- OpenComposer のメニュー名を「04 OpenComposer」から「03 ジョブ管理」に変更します。「Slurmジョブ」と「History」は同じメニュー内に表示します。

- Open OnDemand の Project Manager と Module Browser をヘッダーメニューと「All Apps」から非表示にします。項目がなくなった親メニューも表示せず、同じ親メニューの他の項目とアプリ本体・既存データは保持します。

- Open OnDemand のジョブ投入・確認メニューを OpenComposer に統一します。標準の「ジョブ投入」と「Active Jobs」をトップ画面、ヘッダーメニュー、「All Apps」の一覧から非表示にし、OpenComposer の「Slurmジョブ」「History」を表示します。標準アプリと既存データは保持し、manifest の変更後もダッシュボードの再起動を要求します。

### Added

- OpenComposer の History 表に Start Time・End Time・Elapsed Time・CPU Time を追加しました。Slurm の会計情報を表示し、Refresh ボタンで現在の検索条件・並び順・ページと残っている行の選択を保持して履歴結果だけを更新します。更新失敗時は元の表を保持します。既存環境は Open OnDemand role の再適用が必要です。

### Compatibility / 検証

- 利用者から、今回の変更を含む `master` のテスト完了報告を受けています。既存環境には Open OnDemand role の再適用が必要です。更新方法と確認範囲は [v1.4.1 リリースノート](docs/releases/v1.4.1.md)を参照してください。

## [v1.4.0] - 2026-10-11

### Security / Fixed

- Ubuntu 24.04 の `bc_desktop` で Xfce の起動スクリプト全体を専用 D-Bus セッション内で実行し、既存セッションとの競合を防ぎます。SAFE_PATH と他のデスクトップの `source` 方式を保持し、異常終了が末尾のログ出力で正常終了に変わらないよう終了コードを返します。Ubuntu の VNC 計算ノードには `dbus-daemon` を導入します。Oracle Linux 8 は変更しません。

- Oracle Linux 8 の新規構築で Node.js の有効ストリームがない場合に、確認コマンドの終了コード1で停止する不具合を修正しました。全ストリームを取得して22の有効状態を判定し、未有効・旧版有効・無効状態から22へ切り替えます。取得自体の失敗では停止します。

- Open OnDemand を 4.2.5、Dex を 2.45.1 に固定し、新規構築と既存環境の更新に対応しました。4.2 系リポジトリと Node.js 22 を使用し、ファイル転送の脆弱性 GHSA-frjp-qp79-hc3g の修正版を導入します。
- OIDC 暗号用秘密値をコントローラ上で生成・保存して再利用し、認証設定を root のみが読めるようにしました。ポータル生成の失敗を Apache の起動・再読み込みで無視しません。
- 標準 `ood_app.rb` の旧版コピーによる上書きを廃止し、日本語のホームディレクトリ表示を翻訳設定へ移しました。OpenComposer の再実行で管理対象の変更を保持し、Ubuntu の導入タスクと Slurm パスも対応しました。
- 更新後は NGINX アプリ設定と PUN を更新し、最後に完了記録を保存します。途中失敗後の再実行でも更新完了処理を省略しません。[OOD 専用 playbook と更新・復旧手順](docs/openondemand-4.2.5-upgrade.md)、秘密値の永続化・同時実行・認証設定の回帰テストを追加しました。利用者から OOD 関連修正の動作確認完了報告を受けています。すべての更新経路・独自アプリの互換性確認を示すものではありません。

### Fixed

- localdisk ロールを Ansible の LVM・filesystem・mount モジュールによる構成へ置き換えました。RAID1 / RAID10 作成成功時の `--nosync` 警告を独自 Python スクリプトがエラー扱いし、XFS 作成・マウント前に止まる経路を解消します。デバイス選別・容量計算はロール内のフィルターへ分離し、参照実装のテストを取り込みました。既存 LV のサイズ・RAID 形式は変更せず再利用します。

- Ubuntu の通常版・軽量版 Autoscaling ノード作成時に `fix_ldap` が既存コントローラの SSSD を毎回再起動し、並行作成で systemd の起動回数制限に達する問題を修正しました。LDAP サービスの再起動対象を新規計算ノードに限定します。

- 初回デプロイで `systemctl reset-failed slurmctld` が「unit は未読み込み」と返し、Slurm の起動前に停止する不具合を修正しました。終了コード 1 と対象 unit の所定のメッセージが一致する場合だけ起動へ進みます。権限エラー・タイムアウト・その他の失敗は引き続き停止し、unit の欠落や実際の起動失敗も後続処理で検出します。課金タグを無効にしたデプロイログで確認されたエラーへの対応です。

### Added

- 初回デプロイ時に課金タグ全体を選択できる `cost_tags_enabled`（既定値 `true`）を追加しました。Resource Manager の SIMPLE / ADVANCED 両モードで選択できます。無効時は `hpc-cost.User` の定義作成・初期ノードと Autoscaling ノードへの付与・Slurm 利用者による更新を行わず、ノード複製でも既存の課金タグを変更しません。所有権・一時 Block Volume の管理タグは維持します。
- 課金タグ・IAM 自動作成・Slurm 通知がすべて無効の場合は、テナンシ／ホームリージョンの参照を省略します。既存のタグ定義の state アドレスは `moved` で引き継ぎ、`prevent_destroy` で削除を保護します。定義を含む既存スタックの無効化・destroy は保護の解除または管理元の引継ぎが必要です。更新だけを止める場合は、従来の `slurm_user_tags_enabled=false` を使用します。

### Compatibility / 検証

- 統合後の全件回帰テスト565件と localdisk 関連42件は失敗0件でした。スキップはそれぞれ21件、3件です。利用者から統合対象の動作確認完了報告を受けています。既存環境への影響と確認範囲は [v1.4.0 リリースノート](docs/releases/v1.4.0.md)を参照してください。

## [v1.3.3] - 2026-10-05

### Fixed

- Autoscaling の監視再同期などで使う `resize.sh` の実行ユーザー判定を実効 UID とユーザー名に基づく判定へ変更しました。`USER` が未設定・空・不一致・空白入りでも許可された `ubuntu` / `opc` は実行でき、root・許可外・ユーザー特定失敗時は非ゼロで停止します。`create_cluster.sh` の root 拒否も非ゼロ終了に修正しました。
- Resource Manager の初回構成で、SlurmDBD が DB 初期化を終える前に slurmctld を起動し、TRES 取得失敗で停止する競合を修正しました。cpu・mem TRES の取得後に起動し、サービスの active 状態に加えて scontrol ping の応答も待ちます。準備確認にはコマンド単位・全体の時間上限を設け、失敗時は理由を示して構成を停止します。
- 同じ slurm.conf が残る失敗後の再構成でもサービス起動と準備確認を行います。HA バックアップは backup としての応答を確認し、通常版・軽量版の reconfigure もローカルクラスターの応答確認後に実行します。子プロセスの SLURM_CLUSTERS を除外し、既存の設定パス・DB 接続先・キュー・topology・状態ファイルを保持します。実行順と失敗時停止の Ansible スタブテスト、適用・実機確認手順を追加しました。
- Autoscaling の topology 更新で `SLURM_CLUSTERS` に空文字を設定していた不具合を修正しました。Slurm が空のクラスター名を検索して作成・削除に失敗するため、子プロセスの環境からこの変数を除外します。`SLURM_CONF` などの設定は保持し、空値・別クラスター名の継承を検出する回帰テストを追加しました。
- Autoscaling の標準版・軽量版・ラック対応版の作成／削除と到達不能ノード回収で、Switch 名を完全一致で扱います。`e5` と `e5-lite` の混同を防ぎ、必要な Switch の欠落・重複・Slurm コマンド失敗時に空一覧で topology を上書きしないようにしました。
- topology 更新を共通の Ansible モジュールにまとめ、展開・圧縮を検証後、ロックを保持して原子的に置き換えます。既存のキーワード・名前・設定形式を維持します。既存環境では変更タスクと `playbooks/library/slurm_topology.py` を同時に配布してください。[調査・更新手順](docs/autoscaling-topology-identity.md)と共存・失敗時の回帰テストを追加しました。

### Compatibility / 検証

- v1.3.2 に `fix/resize-user-check`、`fix/slurm-startup-readiness`、`fix/autoscaling-exact-keyword` を統合したパッチです。Terraform・IAM・provider・既存のキュー設定や識別子は変更していません。
- 統合後のローカル全件テストは543件、失敗0件、スキップ3件でした。利用者から動作確認完了の報告を受けています。確認したOS・構成・操作の詳細は未記録のため、HA・ラック対応など全構成の検証完了を示すものではありません。配布手順と検証範囲は[リリースノート](docs/releases/v1.3.3.md)を参照してください。

## [v1.3.2] - 2026-09-20

### Fixed

- Resource Manager 用のルート構成で Terraform バージョンを `~> 1.5.0, < 1.6` と明示し、Oracle のバージョン系列判定用の指定形式に合わせました。ルート構成は 1.5.x が対象です。コントローラ上で実行する Autoscaling 用構成の `>= 1.5.0` と provider バージョンは変更していません。手動フォルダ／ZIP アップロード時の確認手順と回帰テストを追加しました。
- Autoscaling の新規ノード作成で、OS ホスト名の設定直後に OCI インスタンス・Primary VNIC 表示名と DNS・inventory を同期し、成功してから残りの構築と Slurm 起動へ進むようにしました。通常版・軽量版の両方で、ジョブ開始によるコストタグ更新と表示名更新が重なる機会を減らします。
- 新規構築の再開段階をインスタンス OCID・IP とともに記録し、同期失敗後に残りの構築を飛ばして成功扱いにしないようにしました。後半の構築や監視更新の失敗時は該当段階から再開し、対象ノードが置換されていれば停止します。従来版の名前同期ジャーナルの復旧動作は維持します。
- インスタンス表示名の更新で「現在変更中」を示す `409 Conflict` が返った場合のみ、同一リクエストを最大 8 回・追加試行の開始期限 60 秒で再試行します。その他のエラーは再試行対象を広げず、部分失敗の記録を保持します。

## [v1.3.1] - 2026-09-19

### Fixed

- 通常のAutoscalingでクラスターを削除する直前に、Slurm topology・ノード状態・全状態のジョブを確認し、DRAIN後にも再確認するようにしました。RUNNING・SUSPENDED・COMPLETINGのジョブや、確認中の状態変化がある場合は削除を見送ります。
- アイドル時間を`LastBusyTime`と`SlurmdStartTime`から判定し、時刻不明のノードに架空の過去時刻を設定する処理を廃止しました。割当のない障害ノードは、同じ削除前確認を経て回収します。
- 削除プロセスの受付を`currently_destroying`で確認します。起動失敗・受付前終了時はこの実行が設定したDRAINだけを解除するよう試み、受付結果が不明な場合はDRAINを維持します。
- 安全確認のSlurmコマンドにタイムアウトを設定し、出力フィルターとなる環境変数を除外します。非root実行時のノード状態更新には`sudo -n`を使用します。

### Compatibility / 運用

- v1.3.0に`fix/autoscale-safe-node-removal`だけを統合したパッチです。実装変更は通常のAutoscalingスクリプトで、Terraform・IAM・キュー変数・計算ノード構成は変更していません。
- 既存コントローラーではAutoscalingの実行状況を確認して修正版スクリプトを配布してください。DRAINが残る場合の確認・復旧と切り戻し手順は[リリースノート](docs/releases/v1.3.1.md)を参照してください。
- Compute Clusterのフラグ解釈の変更は含みません。引き続き`cluster_network: true`と`compute_cluster: true`を使用します。

## [v1.3.0] - 2026-09-19

### Added

- Instance Pool・Cluster Network・Compute Clusterで、Ansible適用後の実OSホスト名へOCIインスタンス名とPrimary VNIC表示名を同期します。DNS・inventory・監視情報を整合させ、部分失敗時は未完了の再構成を再開します。
- Slurmの利用者をOCI Definedタグ`hpc-cost.User`へ非同期反映します。ノード作成時・アイドル時は`Management`、ジョブ実行中はユーザー名とし、複数ユーザー共有時は対象キーを除去します。再試行・排他制御・Slurm割当との照合に対応します。

### Fixed

- 対応するAMD VMのInstance Poolで、`hyperthreading`をOCI起動時の構成へ反映します。初期ノードとAutoscalingノードを同じ方式で制御します。
- ベアメタルのOS側HT制御が`0-1`などのCPU範囲表記に対応し、CPU状態の変更失敗をエラーとして扱います。
- コントローラーと動的作成ノードのユーザータグ状態保存先を統一し、新規ノードに複製元の実行中ユーザーを引き継がないようにしました。
- ホスト名同期とコストタグの統合テストを、新しいノード作成関数・Primary VNICの取得方式に対応させました。

### Compatibility / 更新時の注意

- Autoscaling側もTerraform 1.5.0以上が必要です。Instance Configurationは新しい構成を作成してから旧構成を削除します。既存VMのHT設定は構成更新だけでは変わらず、新規作成時に反映されます。
- Intel VMのHT Offは対象外です。`hyperthreading=false`などの非対応・不正なキュー設定はSlurm設定反映前に拒否します。VMではOS側のCPUオフライン化を行いません。旧サービスでCPUをオフライン化した既存VMは、ジョブ終了後に適切な設定で再作成してください。
- 既存クラスターの名前・DNS移行は`resize.sh --cluster_name <cluster_name> reconfigure`で行います。通常のAutoscalingは引き続きクラスター単位の作成・削除です。
- freeformタグ`user`からDefinedタグ`hpc-cost.User`へ移行します。機能フラグやIAM自動作成が無効でもタグ定義の作成・テナンシ／ホームリージョン参照の権限が必要です。既存の同名タグ定義とTerraform stateの管理元を確認してください。
- 詳細は[リリースノート](docs/releases/v1.3.0.md)と[コストタグの移行手順](docs/slurm-user-cost-tags.md)を参照してください。
- `fix/autoscale-safe-node-removal`は含みません。独立した後続リリースで扱います。

## v1.2.0までの既公開変更（累積記録）

以下は旧`Unreleased`に残っていた、v1.0.0以降からv1.2.0までの既公開変更です。v1.3.0の新規変更には含まれません。各版の公開内容は[GitHub Releases](https://github.com/kazuitox/oci-hpc-trial-pack/releases)を参照してください。

### Added

- Open OnDemandに「04 OpenComposer」メニューを追加し、「Slurmジョブ」と「History」をOpen OnDemandのヘッダー内で利用できるようにしました。
- OpenComposerの実行プロファイルを非MPI、MPI、OpenMPで切り替えられるようにし、Platform MPI v9.xとプロファイル別のCPU・タスク数指定を追加しました。
- Slurmの`BEGIN` / `END` / `FAIL`イベントをOCI Notifications経由でメール送信する機能を追加しました。
- OpenComposerのジョブフォームにメール通知の有効化と通知タイミングの選択項目を追加しました。
- LDAPユーザーの追加・削除と連動してNotifications Topic / Subscriptionおよび通知レジストリを管理できるようにしました。

### Changed

- 計算ノードのFlex ShapeごとにOCPU数の入力上限を切り替え、E5/E6 Shapeで最大126 OCPUを指定できるようにしました。
- Slurmジョブ通知メールの本文を、既存項目を維持した固定幅のテキスト表に変更しました。
- Open OnDemandダッシュボードのOpenComposerリンクから、Slurmジョブ投入フォームを直接開くようにしました。
- Open OnDemandのAmazon DCV連携とNVIDIA A10 GPUデスクトップを独立したオプションに分離しました。
- Amazon DCVをCPU shapeで利用できるようにし、CPUノードでのGUI導入とGPUノードでのDCV-GL構成をAnsibleで分岐しました。
- Amazon DCVの検証用途、自動評価ライセンスの有効期間、継続利用時のライセンス責任をUIとドキュメントに明記しました。

### Fixed

- OpenComposerをデプロイ時にPassengerアプリとして事前登録し、Open OnDemand統合画面がJavaScriptエラー時にも白画面にならないようにしました。

## [v1.0.0] - 2026-08-23

### Added

- `oci-hpc-trial-pack` として最初の正式リリースを作成しました。
- Semantic Versioningに基づく新しいバージョン系列を開始しました。

### Changed

- リポジトリ名を `oci-hpc-v2.10` から `oci-hpc-trial-pack` に変更しました。
- OCI Resource ManagerのデプロイURLを新しいリポジトリ名に更新しました。

### Compatibility

- このリリースは `oci-hpc v2.10.6.23` をベースとしています。
- 既存の `v2.10.x` タグは旧系列の履歴として保持します。
- Object Storage上のカスタムイメージ名と実行環境の `/opt/oci-hpc` パスは変更していません。

[v1.0.0]: https://github.com/kazuitox/oci-hpc-trial-pack/releases/tag/v1.0.0

[v1.3.0]: https://github.com/kazuitox/oci-hpc-trial-pack/releases/tag/v1.3.0

[v1.3.1]: https://github.com/kazuitox/oci-hpc-trial-pack/releases/tag/v1.3.1

[v1.4.0]: https://github.com/kazuitox/oci-hpc-trial-pack/releases/tag/v1.4.0
[v1.3.3]: https://github.com/kazuitox/oci-hpc-trial-pack/releases/tag/v1.3.3
