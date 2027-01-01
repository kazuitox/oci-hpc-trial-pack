# Controller の Grok Build でクラスタを点検する

管理者が主 Controller で採取した制限付き JSON を使い、同じ Controller 上の Grok Build に日本語で質問できます。`oci-hpc-health` スキルは Slurm のトポロジーや Autoscaling の作成・削除ログを照合し、`READY`、`BLOCKED`、`UNKNOWN` の判定と根拠、次の確認・修復案を返します。修復操作は管理者が行います。

## 有効化

1. テナンシで **Chicago（`us-chicago-1`）** をサブスクライブ済みであることを OCI コンソールで確認します。Controller の配置リージョンにかかわらず、Generative AI Project と推論は Chicago を使います。
2. Resource Manager の変数画面で「AI によるクラスタメンテナンスを有効にする」を選択します。Slurm とクラスタの自動構成が必要です。設定には既存の Controller、接続方法、クラスタのコンパートメントを使います。
3. Plan で Generative AI Project、IAM Policy、Controller への Ansible 配備の変更を確認して Apply します。既存スタックを使う場合は、そのスタックの構成 ZIP を更新します。OCI Provider は 9.9.0 です。既存リソースの置換が計画されていないか確認してください。Ansible が `config.toml`、API キー、`grok` コマンド、`oci-hpc-health` を設定します。Apply 中は管理者（Oracle Linux の既定は `opc`）のログイン環境で `grok` とスキルの検出を確認し、IAM の反映後に同じ管理者の `grok` で短い疎通確認用の推論リクエストを送ります。この疎通確認にもトークン料金がかかります。

入力・キャッシュ済み入力・出力のトークン使用量に応じた OCI Generative AI 料金が別途かかります。プロンプトと分析対象の JSON は推論リクエストに含まれ、OCI Generative AI を経由して xAI に渡ります。送信前に JSON の内容を確認してください。[Grok 4.7 モデルと課金](https://docs.oracle.com/en-us/iaas/Content/generative-ai/x-ai-grok-4-7.htm) · [推論リクエストの経路](https://docs.oracle.com/en-us/iaas/Content/generative-ai/xai-grok-regions.htm)

## Controller 上で診断する

既存の接続手順で主 Controller にログインし、管理者が診断 JSON を採取します。Bubblewrap と Slurm のトポロジー設定を使います。終了コード 2 や `UNKNOWN` の場合は JSON の理由を確認します。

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

## 無効化・後片付け

無効化または Destroy の前に、Terraform 出力 `ai_maintenance_api_key_id` の値を記録します。Controller が作成した API キーを削除する場合は、Chicago の Generative AI API キー画面で OCID と名前を照合して削除します。無効化の Apply ではこの機能が作成した Project と IAM Policy が削除されます。既存 Controller に配備された Grok Build、診断コマンド、セッションファイルは Controller 上に残ります。

## 日本語で相談する

主 Controller の管理者が `grok` を起動します。アプリ担当者は症状を普段の言葉で伝えられます。管理者アカウントの共有は不要です。説明や切り分けの相談は JSON なしでも始められます。実機の状態を確かめるには、上記の採取と配置が必要です。キー、個人情報、実データ、ログ全文を送らないでください。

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
