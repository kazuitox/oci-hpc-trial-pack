# 照合項目

この表は管理者が用意した許可済み要約の判断基準。Grok Build から表中のコマンドや OCI API を直接実行しない。

| 対象 | 読み取りと判断 |
|---|---|
| Controller と製品版 | hostname、対象 Controller の Instance OCID、リージョン、コンパートメント、Deployment ID を事前情報と照合する。配布元が指定した期待ハッシュがある場合は現行 SHA256 と照合する。manifest 検証は Controller の製品ディレクトリで行う。 |
| Slurm | `scontrol ping`、`squeue`、`scontrol show topology`、対象ノードの State と CPUAlloc を取得する。FUTURE ノードの割り当て確認には `squeue --local --all --noheader --array --states=all --format='%i\|%T\|%N'` を使う。端末状態のジョブと非終端ジョブを区別する。圧縮された NodeList は `scontrol show hostnames` で展開する。 |
| OCI 所有関係 | 既存の読み取り権限で Pool とメンバー、Instance Configuration、Compute、Volume、VNIC と Attachment を確認する。一覧はページ末尾まで取得する。関連づけには Instance OCID、Pool OCID、Deployment ID と Pool Generation を使う。過去終端済みの Compute が一覧に残る場合は状態を見る。Configuration は個別取得と一覧、必要なら非終端 Pool の参照で確認する。権限不足か不存在かが曖昧な 404 単独では回収完了と判断しない。 |
| Private Subnet と DNS | 対象サブネットの実際の割当一覧と予約アドレスを照合する。空き数の下限は試験要件による。旧 A レコードは対象 Private DNS ゾーンで確認し、共有ゾーンの存在とは区別する。 |
| Guard、cron、削除記録 | 製品の Guard `status`、直近の cron ログと設定間隔、クラスタ管理ディレクトリ、削除ジャーナルの必要項目だけ確認する。正常な作成・削除中、再試行待ち、再試行上限に達した状態を区別する。古いログのエラーを現在の失敗として扱わない。 |

# 判定例

- **BLOCKED** — ファイル上ではノードが inactive に戻っているが、実行時の Slurm では旧スイッチに残る。両方の実測を示し、管理者に再読込の必要性を確認してもらう。ファイル上の不足がなければ再編集を勧めない。
- **BLOCKED** — 旧Compute が TERMINATED でも、前回世代の Configuration または旧 DNS A が現在も残る。課金対象の稼働状態と試験前提の不整合を別々に伝える。
- **UNKNOWN** — 権限不足、取得失敗、取得元が異なる、または取得した時点が大きく異なる。確認済みの異常があれば全体は BLOCKED とし、未確認項目は明示する。
- **READY** — 確認目的に必要なすべての項目に証跡が揃い、矛盾がなく、試験開始時はジョブ・未完了作成削除・前回残存がなく必要なIP余力がある。これは試験開始可否の判定であり、ケースBや正式リリースの合格判定とは別に扱う。

操作案を出す場合は、根拠、対象の完全な OCID またはファイル/行、期待する確認結果を並べる。対象が確定するまで削除・回収の具体的な実行を求めない。
