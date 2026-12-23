# Autoscaling の中断と復旧

対象は通常の cron で実行する `autoscale_slurm_disable-resize.sh`。同じ Controller 上で作成・削除に使うワークスペースは `/opt/oci-hpc/autoscaling/clusters/<クラスター名>` にある。HA 構成では切り替え先から同じ管理情報が見えるかも確認する。今回の変更で Controller 間の同期は追加していない。

## 作成が中断したとき

作成・削除プロセスは処理が終わるまで `.autoscale-operation.lock` を保持する。cron はこのロックとリサイズ用のロックを取得できた場合に限り中断を検査する。ロックファイルは正常終了後も残る。ファイルの経過時間だけで処理を中止したりロックを削除したりしない。

| 確認できた状態 | 次回以降の処理 |
| --- | --- |
| 初回 Apply より前に中断し、Terraform State と inventory がない | ディレクトリを `.interrupted-<一意の値>` に退避し、クラスター番号を再利用可能にする。退避した設定ファイルも機密情報として扱う。 |
| 全ノードが Slurm に登録され、inventory と Topology が一致 | `currently_building` を解除し、通常のジョブ保護とアイドル削除に戻す。アプリケーションの構成完了を保証するものではない。 |
| 全台 FUTURE または構成開始前で inventory がまだない | 作成記録、Terraform State、Slurm を再確認する。復旧用の削除記録を保存して後片付けを開始する。 |
| 一部だけ登録済み、実行中、所有情報の不一致、常設、旧版の記録だけが残る場合 | 自動削除しない。ログと実リソースを照合する。 |

作成の復旧対象は更新後にリサイズ無効版の cron が起動した自動作成である。手動作成やデバッグ用の作成を放置された自動作成とみなさない。

## 削除に失敗したとき

通常の自動削除では Slurm からノードを外す前に `.autoscale-delete.json` を保存する。クラスターの世代、変数ファイルのハッシュ、Terraform State の lineage、管理対象の OCI リソース ID、ノード名、再試行回数を記録する。inventory が消失した後もこの記録を使える。State が読めない場合や、識別情報が変わった場合、別リソースが追加された場合は削除を進めない。

既存の `delete_cluster.sh` は Terraform Destroy の初回失敗後、最大5回再試行する。これとは別に、cron が削除スクリプトを再起動する回数は最大3回。最初の削除記録から5分、以後は再試行を受け付けてから10分、20分を最小間隔とする。処理中は間隔を過ぎても重複起動しない。Slurm の安全確認に失敗した場合は再試行回数を消費しない。作成停止中の Guard は削除の復旧を妨げない。

## 自動復旧が保留されたとき

1. 日別の `crontab_slurm_YYYYMMDD.log` で `Recovery deferred`、`Automatic deletion deferred`、`retry limit reached`、`No operation lock` を確認する。個別の `create_<cluster_id>.log` と `delete_<cluster_id>.log` で最初の失敗箇所を特定する。
2. `scontrol show topology`、`scontrol --future show node`、`squeue --all --states=all` で、ノードの再利用、稼働中や一時停止中のジョブ、DRAIN の理由を確認する。
3. `cluster_id`、`cluster_options`、inventory、対象ディレクトリでの `terraform state list`、OCI の実リソースを照合する。処理中の Terraform、リサイズ、削除がないことを確認する。旧版の孤立マーカーや破損した State は管理者が個別に判断する。マーカーの一括削除や自動での FORCE は行わない。

## 実機確認

専用の検証環境で、上限1クラスターのキューにサイズ超過の要求と正常な要求を投入する。正常な要求だけが起動することを確認する。複数ジョブの後続分をキャンセルまたは HOLD し、起動前に除外されることを確認する。

作成と削除の実行中に次の cron が重複処理しないことを確認する。構成前と Slurm 登録後でそれぞれ作成が中断した場合の動作を確認する。検証用の削除失敗後は Slurm から消えたクラスターだけが元の State に基づいて復旧し、成功時には OCI リソースと管理ディレクトリがともに消えることを確認する。常設、使用中、別世代、再試行上限到達のケースでは自動削除されないことを確認する。
