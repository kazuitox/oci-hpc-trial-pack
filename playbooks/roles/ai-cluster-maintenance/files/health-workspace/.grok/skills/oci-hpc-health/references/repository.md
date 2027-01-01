# OCI HPC Trial Pack の修正箇所を探す

左から右へ入力、処理、結果を追う。パスはリポジトリのルート基準。対象版で照合するまでは調査候補として扱う。Controller の診断セッションではこの表を引き継ぎに使う。ソースの直接確認とテストは開発環境で行う。

| 症状・要望 | 調査する経路と確認点 | 関連する回帰テスト |
|---|---|---|
| Resource Manager の項目がない・既定値が違う | `schema.yaml` のグループ・表示条件（SIMPLE / ADVANCED）→ `variables.tf` または機能別 tf の宣言 → `locals.tf` → 対象資源。非表示時・既存スタックの値も比較 | `tests/test_instance_pool_flex_ocpus.py` |
| 構築途中で失敗 | `versions.tf` と ZIP 直下 → `controller.tf`、`user_data.tf`、`configure.tpl` → `bin/configure.sh` → `playbooks/site.yml` → 失敗 role。OS と再実行経路を分ける | `tests/test_resource_manager_terraform_version.py`、`tests/test_ol9_controller.py` |
| キュー・型の変更が反映されない | `queues.conf` と配備済み /opt/oci-hpc/conf/queues.conf の差 → `bin/validate_queues.py` → `bin/slurm_config.sh` → `playbooks/slurm_config.yml`、`playbooks/roles/slurm`。FUTURE と登録後の Features、Web の候補を比較 | `tests/test_slurm_config_validation.py` |
| 初期起動・再構成で停止 | `playbooks/roles/slurm/files/slurm_readiness.py` と同 role の tasks。DBD、TRES 取得、主系応答、再構成、HA 副系の順に準備完了を確認 | `tests/test_slurm_startup_readiness.py` |
| 増設されない | `bin/install_autoscaling_scheduler.sh` で使用する `autoscaling/crontab/autoscale_slurm_disable-resize.sh` または `autoscaling/crontab/autoscale_slurm.sh` を特定 → `bin/autoscaling_guard.py` → `bin/create_cluster.sh` → `autoscaling/tf_init` → `bin/configure_as.sh` | `tests/test_autoscaling_scheduler_safety.py`、`tests/test_autoscaling_guard.py`、`tests/test_autoscaling_create_diagnostics.py` |
| ノード名不一致・途中失敗後の復旧 | `bin/initial_configure_state.py`、`playbooks/new_nodes_hostname.yml`、`playbooks/new_nodes.yml`、`playbooks/lite_new_nodes.yml`、`bin/resize.py`。名前・DNS・登録先と世代を確認 | `tests/test_initial_configure_state.py`、`tests/test_configure_as_early_name_sync.py` |
| 削除保留・残存通知 | `bin/delete_cluster.sh`、`bin/autoscaling_recovery.py`、`bin/autoscaling_instance_monitor.py`。実行中ジョブ保護、所有者、世代、削除記録、監視の猶予を照合。復旧条件は `docs/autoscaling-recovery.md` | `tests/test_autoscale_safe_delete.py`、`tests/test_autoscaling_recovery.py`、`tests/test_autoscaling_instance_monitor.py` |
| ログイン・共有領域・一時領域 | `playbooks/roles/openldap`、`playbooks/roles/home_nfs`、`playbooks/roles/fss-home`、`playbooks/roles/localdisk`。認証とマウントと所有権を分ける | `tests/test_ol9_ldap.py`、`tests/test_openondemand_user_mapping.py`。実際のマウントと永続性は別途確認 |
| Web 画面・MPI・履歴・転送 | `playbooks/openondemand.yml` → `playbooks/roles/openondemand` 内のフォーム、生成スクリプト、履歴、転送設定。既存ジョブと新規生成分を区別 | `tests/test_opencomposer_execution_profiles.py`、`tests/test_opencomposer_history.py`、`tests/test_bc_desktop_session.py`、`tests/test_ood_files_direct_download.py` |
| 通知・費用 | `notifications.tf`、`autoscaling-failure-notifications.tf`、`bin/autoscaling_failure_notify.py`、`cost-tags.tf`。ジョブ通知・増設失敗通知・課金タグを区別 | `tests/test_slurm_oci_notifications.py`、`tests/test_autoscaling_failure_notification.py`、`tests/test_slurm_oci_user_tags.py` |
| Grok の配備・認証・スキル | `ai-maintenance.tf` → `ai-maintenance-provisioning.tf` → `playbooks/ai-cluster-maintenance.yml` → `playbooks/roles/ai-cluster-maintenance/tasks/grok.yml`、`playbooks/roles/ai-cluster-maintenance/templates/hpc-grok.py.j2`。配備、起動前のキー取得、推論を分ける | `tests/test_ai_cluster_maintenance.py`、`tests/test_grok_skills.py` |
