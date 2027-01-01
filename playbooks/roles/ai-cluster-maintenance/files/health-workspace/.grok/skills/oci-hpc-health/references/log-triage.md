# create・delete・crontab の切り分け

対象環境で完全な `cluster_id` と、分かる場合は Job ID を確定する。現役の作業ディレクトリがあれば `/opt/oci-hpc/autoscaling/clusters/<cluster>/cluster_id`、`.pool-job`、`.pool-generation` の識別値だけを読む。回収済みなら保存済みの試験証跡を使う。表示名やIPが再利用されるため、古いログを現行クラスタに結び付けない。

採取は管理者が [アクセス制限付きハーネス](diagnostic-harness.md) で行う。ハーネスは `/opt/oci-hpc/logs` にある指定クラスタのログだけを公開する。各ファイルの末尾最大2 MiBを読み、許可したイベント名と行位置だけを JSON に返す。収集時刻は UTC、cron のヘッダーはログのローカル時刻。日付またぎや同名クラスタが再利用された場合は、確認済みのローカル時刻をハーネスの `--since` と `--until` に指定する。`check_logs.py` はハーネスの内部部品であり、Grok Build から直接呼ばない。

| ログ | 主な判断 |
|---|---|
| `crontab_slurm_YYYYMMDD.log` | 作成・削除の要求、置き換えの疑い・確定、メンバー照合保留、再試行・上限。ヘッダー時刻は直前の周期の手がかりで、個別イベントの発生時刻を保証しない。表示名または Job ID の一致は候補であり、Pool Generation を別の証跡で確認する。 |
| `create_<cluster_id>.log` | Terraform の作成開始と完了、Ansible の実行・失敗。Ansible の成功や Slurm 登録は対象ノードと実際の Slurm 照会でも確認する。 |
| `delete_<cluster_id>.log` | Controller 限定経路、Ansible・トポロジー処理の異常、Terraform の削除開始・完了。Terraform 完了は OCI 個別Get・一覧や残存確認と照合する。 |

報告には「最後に確認できた段階」「次に出るはずの証跡」「実際の失敗または保留」「ファイル・行・時刻の確度」を含める。MISSING、UNREADABLE、NO_MATCHING_EVENTS、および末尾のみの解析は区別する。たとえば、置き換え確定と `slurm_topology` の引数エラーを確認できても、destroy の開始行がない場合は「取得できた範囲では開始の証跡なし」とする。ジャーナルの `destroy_started` や Terraform プロセスなども照合してから未開始を確定する。
