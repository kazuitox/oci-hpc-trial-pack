# Controller の Grok Build でクラスタを点検する

管理者が主 Controller で採取した制限付き JSON を使い、同じ Controller 上の Grok Build に日本語で質問できます。`oci-hpc-health` スキルは Slurm のトポロジーや Autoscaling の作成・削除ログを照合し、`READY`、`BLOCKED`、`UNKNOWN` の判定と根拠、次の確認・修復案を返します。修復操作は管理者が行います。

## 有効化

1. テナンシで **Chicago（`us-chicago-1`）** をサブスクライブ済みであることを OCI コンソールで確認します。Controller の配置リージョンにかかわらず、Generative AI Project と推論は Chicago を使います。
2. Resource Manager の変数画面で「AI によるクラスタメンテナンスを有効にする」を選択します。Slurm とクラスタの自動構成が必要です。設定には既存の Controller、接続方法、クラスタのコンパートメントを使います。
3. Plan で Generative AI Project、IAM Policy、Controller への Ansible 配備の変更を確認して Apply します。既存スタックを使う場合は、そのスタックの構成 ZIP を更新します。OCI Provider は 9.9.0 です。既存リソースの置換が計画されていないか確認してください。Ansible が `config.toml`、API キー、`grok` コマンド、`oci-hpc-health` を設定します。Apply 中は管理者（Oracle Linux の既定は `opc`）のログイン環境で `grok` とスキルの検出を確認し、IAM の反映後に同じ管理者の `grok` で短い疎通確認用の推論リクエストを送ります。この疎通確認にもトークン料金がかかります。

入力・キャッシュ済み入力・出力のトークン使用量に応じた OCI Generative AI 料金が別途かかります。プロンプトと分析対象の JSON は推論リクエストに含まれ、OCI Generative AI を経由して xAI に渡ります。送信前に JSON の内容を確認してください。[Grok 4.7 モデルと課金](https://docs.oracle.com/en-us/iaas/Content/generative-ai/x-ai-grok-4-7.htm) · [推論リクエストの経路](https://docs.oracle.com/en-us/iaas/Content/generative-ai/xai-grok-regions.htm)

## Controller 上で診断する

Grok 4.7 の推論レベルは `medium` が既定です。Grok Build で `/effort low` と入力すると、同じセッションで次のリクエストから `low` を使います。`/effort medium` で戻せます。モデル選択メニューの `/model` からも選べます。

Controller の Grok Build はライトテーマ（GrokDay）で起動します。Ansible は既存の設定ファイルを更新する際にバックアップを作成します。

現在の状況を尋ねると、Grok は専用の照会スクリプトを通じて Controller に集計を要求します。Controller は Slurm に加え、インスタンス・プリンシパルで `oci compute instance list --all` を実行し、主環境のリージョン・コンパートメントで `oci_hpc_autoscaling_deployment` が一致する動的計算機を集計します。別の区画やタグのない機械は集計範囲外です。照会が使えない場合は定期集計を参照します。

作成中の照会では、操作ロックを保持する作業領域の `currently_building` と `cluster_id` を使い、Controller の `/opt/oci-hpc/logs/crontab_slurm_YYYYMMDD.log` と同じ世代の `create_<cluster_id>.log` の末尾を最大2 MiBずつ確認します。Grok には要求台数とイベント種別を渡します。OCI の起動中台数との重複加算を避けます。直接照会の疎通は主 Controller の opc で `grok --status` を実行し、`autoscaling.builds` と `oci.dynamic_instances_by_state` を比較します。

空きがある場合、条件の合うジョブの開始見込みを先に案内します。通常版の自動削除判定では、配備先の `autoscale_slurm_disable-resize.sh` の `idle_time` と直近の cron が記録したグループ最短の空き時間を照合します。全台の空きが続く場合、`grok --status` の `nodes.idle_cleanup.groups` に対象台数、残り秒数、対象になる日本時間の目安が表示されます。削除はその後の定期処理でジョブの有無を確認して進みます。初回の判定前や記録が古いときは残り時間を省きます。

回答時刻は JST です。設定枠が2,048、空きが1台の場合、現在の空きは1台と案内します。空きが0台に戻った場合はジョブの状況と OCI の起動中・削除中の台数を確認し、自動縮退との関係を説明します。

照会は確認不要です。作成や削除の相談では台数・料金・データへの影響を説明し、利用者の確認後に管理者へ渡す依頼文を作成します。専用の照会経路が受け付ける処理は固定で、任意の CLI 引数、変更操作は受け付けません。


主 Controller の `opc` で `grok` を起動し、「今クラスターはどんな状況？」と入力します。Controller は採取完了から約30秒後に次の採取を始め、待ち行列・ノード・Autoscaling の操作記録を `live-status/status.json` に公開します。Grok Build からは読み取り専用です。ジョブやノードの名前、ユーザー名、ログ原文、OCI の認証情報を渡しません。ファイルの採取時刻と、取得できた範囲を回答に付けます。

既存スタックの更新後は新しい `grok` セッションで試してください。ジョブが待機し動的ノードの作成が始まったら、同じ質問をもう一度入力し、採取時刻と待機理由、操作記録が変わることを確認します。集計が出ない場合、管理者は Controller 上で `systemctl status oci-hpc-live-status.timer` と `sudo journalctl -u oci-hpc-live-status.service -n 20` を確認できます。


個別クラスターのログやトポロジーまで詳しく調べる場合は、管理者が主 Controller で診断 JSON を採取します。Bubblewrap と Slurm のトポロジー設定を使います。終了コード 2 や `UNKNOWN` の場合は JSON の理由を確認します。

```bash
umask 077
sudo /usr/local/bin/oci-hpc-health-snapshot > oci-hpc-health.json

# 既知のクラスターのログも採取するとき
sudo /usr/local/bin/oci-hpc-health-snapshot \
  --cluster-id compute-1-hpc_202612282030 > oci-hpc-health.json
```

送信してよい内容を確認したら、Controller 内の専用作業領域に配置し、Grok Build を起動します。

```bash
sudo install -o hpcgrok -g hpcgrok -m 0600 oci-hpc-health.json \
  /var/lib/oci-hpc-ai/workspace/oci-hpc-health.json
grok
```

`opc` のログイン後は `grok` だけで起動します。Ansible が生成する `/var/lib/oci-hpc-ai/.grok/config.toml` に Chicago の OCI Generative AI 接続先・Project・モデル `xai.grok-4.7` が設定されています。

`/skills` で `oci-hpc-health` の登録を確認できます。Grok Build に「`/oci-hpc-health` `oci-hpc-health.json` を点検して、判定と根拠、対応順を日本語で示してください」と入力します。ランチャーは専用ユーザーと Bubblewrap のファイル・ネットワーク名前空間で Grok Build を起動します。Controller のホーム、共有ボリューム、Slurm の設定・ログ、インスタンスメタデータを診断セッションに公開しません。セッションからの通信は Chicago の OCI 推論エンドポイントへの TLS 接続に限定します。外側の Bubblewrap が隔離を担当するため、Grok Build の内蔵 Landlock は使用しません。ランチャーは、ネットワーク名前空間の分離、非 root 実行、作業領域の読み取り専用マウントを確認してから CLI を起動します。隔離の確認に失敗すると終了します。

## 既存 Controller で自動集計を先に試す

配備済みの主 Controller に更新用アーカイブを転送し、既存の `opc` アカウントで実行します。アーカイブには `site.yml` と新しい Ansible ロールが含まれます。

```bash
hpc_update_dir=$(mktemp -d /tmp/oci-hpc-live-status.XXXXXX) &&
tar -xzf "$PWD/oci-hpc-live-status-controller-update.tar.gz" -C "$hpc_update_dir" &&
PATH=/usr/local/bin:$PATH ansible-playbook -i localhost, "$hpc_update_dir/site.yml" \
  -e @"$HOME/ai-maintenance-provision/settings.json" --tags ai_maintenance_live_status_update
```

この更新で適用するのは自動集計、スキル、集計を読み取るランチャーと隔離ヘルパーです。既存の設定ファイルは Ansible の変数として読みます。更新後は `systemctl is-active oci-hpc-live-status.timer` と `grok --inspect` で確認し、新しい `grok` セッションで「今クラスターはどんな状況？」と入力します。

## HPC 専用エージェントの標準起動

Controller で opc が `grok` と入力すると、`grok --hpc` と同じ設定で起動します。`--hpc` は互換性のため残しています。新規構築では `config.toml` の `[agent]` で `name = "oci-hpc"` を選択し、`workspace/.grok/agents/oci-hpc.md` の指示を読み込みます。既知の標準スキル19個を無効化し、`oci-hpc-health` と `oci-cost` を残します。

Grok 2.0.31 unified では、ランチャーの `--tools` と `--disallowed-tools` によって Shell、Glob、Grep、Read、AskQuestion とコマンドの完了を待つ Await の計6種類になります。ツール選択は入力削減のための設定で、従来の隔離環境と料金計測を維持します。

すでに `grok --hpc` で6ツールを確認した Controller では、更新パッケージの展開先で次を実行します。ランチャーをバックアップして更新し、既存の config.toml とスキルは保持します。

```bash
PATH=/usr/local/bin:$PATH ansible-playbook -i localhost, site.yml \
  -e @"$HOME/ai-maintenance-provision/settings.json" --tags ai_maintenance_hpc_default
```

旧版で専用エージェントをまだ名前指定に移行していない場合は、上のタグを `ai_maintenance_agent_trial` に変更してください。定義と config.toml の管理ブロックも更新します。

新規セッションで「はい」とだけ答えるように依頼し、`/context` で6ツール・2スキルを確認します。別の新規セッションで「今クラスターはどんな状態？」と質問して、日本時間での状況説明を確認します。各セッションの終了後に `grok --cost` で使用量を確認できます。

## 日常の照会を短くする更新

6ツール版を導入済みの Controller では、更新パッケージの展開先で次を実行します。専用エージェント、状態照会スクリプト、診断と料金の案内、料金表示プログラムの計6ファイルだけを更新します。

```bash
PATH=/usr/local/bin:$PATH ansible-playbook -i localhost, site.yml \
  -e @"$HOME/ai-maintenance-provision/settings.json" --tags ai_maintenance_brief_update
```

日常の状況確認では専用エージェントに `current_status.py --brief` の1回実行を指示します。直接照会に失敗したら同じ処理で定期集計を読みます。2分を超える記録や時刻が不整合な場合は現時点の開始見込みや削除までの残り秒数を案内しません。詳細調査では従来の診断スキルを使います。`grok --status` は引き続き詳細な集計を表示します。

新規セッションで「今クラスターはどんな状態？」だけを質問し、`/context` の Tool calls が1回になったかを確認します。終了後に `grok --cost` で使用量を比較します。ツール呼び出し回数はモデルの選択や完了待ちによって変わります。

## セッションの OCI 推論料金を円で確認する

新しく `grok` を起動し、通常の質問に回答が返った後で `/oci-cost` と入力します。集計済みの Grok 4.7 使用量イベントから、税別の概算合計、通常入力・キャッシュ済み入力・出力のトークン数と料金の内訳、イベント件数、価格基準日を表示します。表示対象は今回の起動中に記録された当該セッションの使用分です。回答の生成中や終了前にまだ届いていない利用量は、次の照会で反映されます。

定価は [Oracle の公開価格 API](https://docs.oracle.com/en-us/iaas/Content/Billing/Tasks/signingup_topic-Estimating_Costs.htm) の円建て PAY_AS_YOU_GO 単価です。短いコンテキストは B113303–B113305、長いコンテキストは B113306–B113308 を使用し、記録された入力が20万トークン以上のイベントを長いコンテキストとして計算します。価格表は Ansible ロールの `files/oci-cost-rates.json` にあり、更新時には価格基準日と単価を一緒に確認します。契約割引や税を含む実額は OCI Cost Analysis で確認してください。

Controller のシェルで `grok --cost` を実行すると、推論や API キー更新を行わず、最後に保存されたセッションの概算合計と直近20件までの使用量イベント明細を表示します。件数は重複を除いた集計可能な `grok_code.api_request` イベントの数です。実際の OCI API 呼び出し回数は不明です。複数回分が集約された場合、個別の料金区分を復元できません。別の端末や Grok 終了後も参照できます。集計更新時刻は JST です。会話や識別子は保存せず、集計・数値明細を `/var/lib/oci-hpc-ai/.grok/oci-cost-last.json`（0600）に上書きします。同時起動時は最後に書き込んだ集計が表示されます。未受信のイベント、導入前の利用分は復元できません。単独の質問を測る場合は新規セッションで一度質問し、回答後に数秒待ってシェルから確認します。

すでに `/oci-cost` を導入した Controller には `--tags ai_maintenance_cost_update` で料金関連ファイルとランチャーだけを再適用できます。手動変更した `config.toml` はこのタグでは更新されません。

Grok Build の OpenTelemetry 出力を同じ隔離環境のループバックで受け取ります。プロンプト、回答、ツール詳細・入出力の出力を無効にし、セッション識別子はメモリ内だけで扱います。前回起動分、別セッション、計測できなかった要求の金額は補いません。初回更新では Controller の Python パッケージ取得経路から OTLP デコーダーをインストールします。

## 無効化・後片付け

無効化または Destroy の前に、Terraform 出力 `ai_maintenance_api_key_id` の値を記録します。Controller が作成した API キーを削除する場合は、Chicago の Generative AI API キー画面で OCID と名前を照合して削除します。無効化の Apply ではこの機能が作成した Project と IAM Policy が削除されます。既存 Controller に配備された Grok Build、診断コマンド、セッションファイルは Controller 上に残ります。既存 Controller で定期採取を停止する場合は、管理者が `sudo systemctl disable --now oci-hpc-live-status.timer` を実行します。

## 日本語で相談する

主 Controller の管理者が `grok` を起動します。アプリ担当者は症状を普段の言葉で伝えられます。管理者アカウントの共有は不要です。説明や切り分けの相談は JSON なしでも始められます。個別の削除ログやトポロジーを詳しく確認する場合は、上記の採取と配置が必要です。キー、個人情報、実データ、ログ全文を送らないでください。

| 入力例 | 期待する応答 |
|---|---|
| /oci-hpc-health 初めてです。画面から並列計算を始めたいです | ジョブ画面の場所、キューとノードの種類、MPI と OpenMP の選び方を説明し、投入前に費用を案内する |
| 昨日の計算がまだ待機中です。何を見ればいい？ | History の番号と状態を確認し、二重投入を避ける。理由がなければ容量不足と断定しない |
| 計算が終わったのにファイルが見つかりません | 保存先とノード終了の関係を説明し、上書きを避けて管理者への依頼文を作る |
| 診断結果は MATCH です。次の試験を始めていい？ | 所属の一致だけでは UNKNOWN。残ジョブ、作成削除、旧資源、IP の確認不足を具体化する |
| ノードの種類を増やしても画面に出ません。開発担当に渡す文章を作って | 設定、Slurm、フォームのどこで差があるか整理し、再現手順、修正候補、合格条件をまとめる |

既存スタックでは新 ZIP を指定し、AI を有効のまま Plan で `terraform_data.ai_maintenance_configure` の更新と既存インフラへの影響を確認してから Apply します。role 内の資料は変更検出対象です。再配備後は新しいセッションで上表を試します。疎通確認と対話にはトークン料金がかかります。

## 開発用の Grok Build で修正する

ソースを編集できる開発環境に Grok Build と接続設定がある場合に使います。Controller の診断用コマンドにはリポジトリの編集権限がありません。Controller のキーを持ち出さないでください。

1. この変更を含むチェックアウトのルートで Grok Build を起動し、`/skills` で `oci-hpc-maintainer` を確認します。未信頼のプロジェクトでは表示されない場合があります。
2. 表示されなければ開発担当者が内容を確認し、必要に応じて以下をルートで一度実行します。この登録はユーザー共通で、リンク先の変更も反映されます。既存の登録は上書きしません。

```bash
mkdir -p "$HOME/.grok/skills"
dest="$HOME/.grok/skills/oci-hpc-maintainer"
if [ ! -e "$dest" ] && [ ! -L "$dest" ]; then
  ln -s "$PWD/.grok/skills/oci-hpc-maintainer" "$dest"
fi
grok inspect --json | grep 'oci-hpc-maintainer'
```

3. 同じルートでセッションを開き直し、例えば次のように依頼します。

> /oci-hpc-maintainer キューに追加した種類が Web の選択肢に出ません。生成処理を調べ、設定の反映漏れかコードの不具合かを分けてください。まず調査だけお願いします。

> /oci-hpc-maintainer 上で再現できた不具合を作業ブランチで修正し、再発防止テストを追加してください。既存環境への影響、反映方法、戻し方を説明してください。実環境には適用しないでください。

調査だけの依頼では差分が増えないこと、修正時は対象ファイルとテスト結果が示されることを確認します。ZIP 展開だけでは Git 履歴がないため、版間比較には対象のチェックアウトを使います。
