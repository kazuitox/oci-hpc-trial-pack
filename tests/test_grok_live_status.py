"""Check the managed status export without Slurm or OCI credentials."""
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.test_grok_skills import HEALTH, ROLE


SPEC = spec_from_file_location("live_status", ROLE / "files/live-status.py")
status = module_from_spec(SPEC)
SPEC.loader.exec_module(status)


class LiveStatusTests(unittest.TestCase):
    def test_snapshot_counts_jobs_and_nodes_without_publishing_raw_fields(self):
        job_rows = ["RUNNING|demo-node1", "PENDING|Resources", "PENDING|(private details)"]
        node_rows = ["demo-node1|allocated", "demo-node1|allocated",
                     "demo-node2|idle~", "demo-node3|future"]
        with TemporaryDirectory() as directory:
            with patch.object(status, "OUTPUT", Path(directory)), \
                    patch.object(status, "query", side_effect=(job_rows, node_rows)), \
                    patch.object(status, "oci_instances", return_value={}), \
                    patch.object(status, "autoscaling", return_value={}):
                status.main()
            result_file = Path(directory) / "status.json"
            content = result_file.read_text()
            result = json.loads(content)
            self.assertEqual(0o640, result_file.stat().st_mode & 0o777)
        from datetime import datetime, timedelta
        expected = datetime.fromisoformat(result["collected_at_utc"]) + timedelta(hours=9)
        self.assertEqual(result["collected_at_jst"], expected.strftime("%Y-%m-%d %H:%M:%S JST"))
        self.assertEqual({"RUNNING": 1, "PENDING": 2}, result["jobs"]["by_state"])
        self.assertEqual({"Resources": 1, "OTHER": 1}, result["jobs"]["pending_by_reason"])
        self.assertEqual({"allocated": 1, "idle_powered_off": 1, "future": 1}, result["nodes"]["by_state"])
        self.assertNotIn("demo-node", content)
        self.assertNotIn("private details", content)

    def test_only_locked_workspaces_contribute_markers(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("active", "abandoned"):
                path = root / name
                path.mkdir()
                (path / ".autoscale-operation.lock").touch()
                (path / ".before-first-apply").touch()
            lock = (root / "active/.autoscale-operation.lock").stat()
            identity = f"{os.major(lock.st_dev):x}:{os.minor(lock.st_dev):x}:{lock.st_ino}"
            with patch.object(status, "WORKSPACES", root), \
                    patch.object(Path, "read_text", return_value=f"1: FLOCK ADVISORY WRITE 123 {identity} 0 EOF\n"):
                self.assertEqual(
                    {"locked_workspaces_by_marker": {"before_first_apply_started": 1}},
                    status.autoscaling(),
                )

    def test_collection_failure_is_distinct_from_an_empty_queue(self):
        with patch.object(status, "query", return_value=[]):
            self.assertEqual({"status": "OK", "by_state": {}, "pending_by_reason": {}}, status.probe(status.jobs))
        with patch.object(status, "query", side_effect=subprocess.TimeoutExpired("squeue", 7)):
            self.assertEqual({"status": "UNKNOWN", "reason": "collection_failed"}, status.probe(status.jobs))

    def test_managed_entry_points_use_the_same_read_only_status_path(self):
        self.assertIn("live-status/status.json", (HEALTH / "SKILL.md").read_text())
        self.assertIn('["--ro-bind", "/var/lib/oci-hpc-live"', (ROLE / "templates/hpc-grok.py.j2").read_text())
        self.assertIn("OnUnitInactiveSec=30s", (ROLE / "files/oci-hpc-live-status.timer").read_text())
        self.assertIn("enabled: true", (ROLE / "tasks/collector.yml").read_text())

    def test_deployment_filtered_instance_principal_list(self):
        owner = 'a' * 32
        inventory = f'''[all:vars]
slurm_notification_region="ap-tokyo-1"
slurm_notification_compartment_id="ocid1.compartment.oc1..example"
slurm_notification_local_user="opc"
slurm_notification_deployment_id="{owner}"
'''
        rows = [{"freeform-tags": {status.OWNER: tag}, "lifecycle-state": state}
                for tag, state in [(owner, "RUNNING"), (owner, "PROVISIONING"),
                                   (owner, "TERMINATED"), ("different", "RUNNING")]]
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'hosts'
            path.write_text(inventory)
            with patch.object(status, "INVENTORY", path), patch.object(os, "access", return_value=True), \
                    patch.object(subprocess, "run") as run:
                run.return_value.stdout = json.dumps({"data": rows})
                result = status.oci_instances()
                self.assertEqual(result, {"dynamic_instances_by_state": {"RUNNING": 1, "PROVISIONING": 1},
                                          "running_now": 1})
                args = run.call_args.args[0]
                self.assertIn("instance_principal", args)
                self.assertIn("--all", args)
                self.assertIn("ap-tokyo-1", args)
                self.assertEqual(args[5:8], ["compute", "instance", "list"])
                for response in ("", "{}", '{"data":null}', '{"data":[{}]}'):
                    run.return_value.stdout = response
                    self.assertEqual(status.probe(status.oci_instances)["status"], "UNKNOWN")
                run.return_value.stdout = json.dumps({"data": rows[2:]})
                self.assertEqual(status.oci_instances()["running_now"], 0)
                path.write_text('')
                run.reset_mock()
                self.assertEqual(status.probe(status.oci_instances)["status"], "UNKNOWN")
                run.assert_not_called()

    def test_idle_to_future_is_a_change_in_available_nodes_only(self):
        for idle in (1, 0):
            records = [f"node{i}|future" for i in range(2048 - idle)]
            if idle:
                records.append("node2047|idle")
            with patch.object(status, "query", return_value=records):
                result = status.nodes()
                self.assertEqual(result["autoscaling_slot_limit"], 2048)
                self.assertEqual(result["idle_now"], idle)
                self.assertNotIn("slurm_nodes", result)

    def test_current_build_logs_and_generation_filter(self):
        with TemporaryDirectory() as directory, patch.object(status, "LOGS", Path(directory).resolve()):
            root = Path(directory).resolve()
            work = root / "compute-1-hpc"
            work.mkdir()
            generation = "compute-1-hpc_202701021310"
            (work / "cluster_id").write_text(generation)
            (work / "currently_building").write_text("1 HPC compute\n")
            cron = root / "crontab_slurm_20270102.log"
            cron.write_text("2027-01-02 13:00:00\nStarted to build compute-1-hpc\n"
                            "2027-01-02 13:10:00\nStarted to build compute-11-hpc\n")
            (root / "create_compute-1-hpc_202701021300.log").write_text("Apply complete!")
            self.assertEqual(status.building_evidence(work),
                             {"requested_nodes": 1, "cron": "NO_MATCH", "create_log": "UNAVAILABLE"})
            cron.write_text("2027-01-02 13:10:00\nStarted to build compute-1-hpc\nsecret\n")
            create = root / ("create_" + generation + ".log")
            create.write_text("202701020410\noci_core_instance_pool.pool[0]: Still creating... [1m elapsed]\nsecret")
            self.assertEqual(status.building_evidence(work),
                             {"requested_nodes": 1, "cron": "BUILD_STARTED", "create_log": "CREATING"})
            cron.write_text("2027-01-02 13:11:00\n[[1, 'HPC', 'compute', '17']] cluster_building\n")
            self.assertEqual(status.building_evidence(work)["cron"], "MATCHING_BUILD_CANDIDATE")
            create.write_text("PLAY [nodes]\nTASK [setup]\n")
            self.assertEqual(status.building_evidence(work)["create_log"], "CONFIGURING")
            create.write_text("Error: unavailable\n")
            self.assertEqual(status.building_evidence(work)["create_log"], "ERROR_OBSERVED")
            create.unlink()
            create.symlink_to(cron)
            self.assertEqual(status.building_evidence(work)["create_log"], "UNAVAILABLE")
            (work / "currently_destroying").touch()
            self.assertIsNone(status.building_evidence(work))

    def test_idle_deadline_uses_current_scheduler_and_last_cycle(self):
        from datetime import datetime, timedelta
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            folder = root / "compute-1-hpc"
            folder.mkdir()
            marker = folder / "cluster_id"
            marker.touch()
            os.utime(marker, (1, 1))
            (root / "hosts").write_text("autoscaling = true\n")
            (root / "scheduler").write_text("idle_time = 300\n")
            log = root / "crontab_slurm_20270102.log"
            record = "compute-1-hpc[n1,n2] is too young to die : 93 sec\n"
            log.write_text("2027-01-02 13:17:00\n" + record)
            now = datetime(2027, 1, 2, 13, 17, 27).astimezone()
            with patch.multiple(status, INVENTORY=root / "hosts", SCHEDULER=root / "scheduler",
                                WORKSPACES=root, LOGS=root):
                idle = {"n1", "n2"}
                result = status.idle_estimates(idle, now)
                self.assertEqual(result["groups"], [{
                    "nodes": 2, "remaining_seconds": 180,
                    "eligible_at_jst": (now + timedelta(seconds=180)).astimezone(status.JST).strftime(
                        "%Y-%m-%d %H:%M:%S JST")}])
                self.assertEqual(status.idle_estimates({"n1"}, now)["groups"], [])
                self.assertEqual(status.idle_estimates(idle, now + timedelta(minutes=2))["status"],
                                 "NO_RECENT_CYCLE")
                (root / "scheduler").write_text("idle_time=100\n")
                self.assertEqual(status.idle_estimates(idle, now)["groups"][0]["remaining_seconds"], 0)
                (folder / "currently_destroying").touch()
                self.assertFalse(status.idle_estimates(idle, now)["groups"])
                (folder / "currently_destroying").unlink()
                log.write_text("2027-01-02 13:16:00\n" + record + "2027-01-02 13:17:00\n")
                self.assertFalse(status.idle_estimates(idle, now)["groups"])
                (root / "hosts").write_text("autoscaling = false\n")
                self.assertEqual(status.idle_estimates(idle, now)["status"], "NOT_ENABLED")


BRIEF_SPEC = spec_from_file_location("current_status", HEALTH / "scripts/current_status.py")
brief = module_from_spec(BRIEF_SPEC)
BRIEF_SPEC.loader.exec_module(brief)


class BriefStatusTests(unittest.TestCase):
    def setUp(self):
        self.now = brief.datetime.fromisoformat("2027-01-01T16:00:00+00:00")
        self.data = {
            "collected_at_utc": self.now.isoformat(),
            "nodes": {"status": "OK", "by_state": {"future": 2048}, "idle_now": 0,
                      "autoscaling_slot_limit": 2048},
            "jobs": {"status": "OK", "by_state": {}, "pending_by_reason": {}},
            "oci": {"status": "OK", "dynamic_instances_by_state": {}},
            "autoscaling": {"status": "OK", "locked_workspaces_by_marker": {}},
        }
        self.cloud = self.data["oci"]["dynamic_instances_by_state"]

    def summary(self, seconds=0):
        return brief.summarize(self.data, self.now + brief.timedelta(seconds=seconds))

    def idle(self):
        self.cloud["RUNNING"] = 1
        self.data["nodes"].update(
            by_state={"future": 2047, "idle": 1}, idle_now=1,
            idle_cleanup={"status": "OK", "groups": [
                {"nodes": 1, "remaining_seconds": 60, "eligible_at_jst": "2027-01-02 01:01:00 JST"}]})

    def test_running_partial_node_without_idle(self):
        self.cloud["RUNNING"] = 1
        self.data["jobs"]["by_state"] = {"RUNNING": 1}
        self.data["nodes"]["by_state"] = {"mixed": 1, "future": 2047}
        result = self.summary()
        self.assertEqual((result["実行中"], result["待機"]), (1, 0))
        self.assertEqual(result["全体が空いているノード数"], 0)
        self.assertEqual(result["その他のノード数"], {"一部を使用中": 1})
        self.assertNotIn("削除", str(result))
        self.assertNotIn("案内", result)
        self.cloud["TERMINATING"] = 1
        self.assertEqual(self.summary()["削除中"], 1)

    def test_running_with_separate_idle_node(self):
        self.idle()
        self.cloud["RUNNING"] = 2
        self.data["jobs"]["by_state"] = {"RUNNING": 1}
        self.data["nodes"]["by_state"] = {"allocated": 1, "idle": 1, "future": 2046}
        result = self.summary()
        self.assertEqual(result["その他のノード数"], {"割り当て済み": 1})
        self.assertEqual(result["最初の削除判定"]["台数"], 1)
        self.assertEqual(result["最初の削除判定"]["採取時点の残り秒"], 60)

    def test_standby_never_counts_slots_and_waits_for_startup(self):
        result = self.summary()
        self.assertEqual(result["時点"], "2027-01-02 01:00:00 JST")
        self.assertIn("起動と初期設定の完了まで待機", result["案内"])
        self.assertNotIn("2048", str(result))
        self.assertLess(len(json.dumps(result, ensure_ascii=False)), len(json.dumps(self.data)))
        self.cloud["TERMINATING"] = 1
        self.assertIn("片付け", self.summary()["案内"])
        self.cloud.clear()
        self.cloud["RUNNING"] = 1
        self.assertIn("確認できていません", self.summary()["案内"])

    def test_idle_countdown_queue_and_expiry(self):
        self.idle()
        result = self.summary()
        self.assertIn("起動待ちなし", result["案内"])
        self.assertEqual(result["最初の削除判定"]["採取時点の残り秒"], 60)
        self.assertIn("再確認", self.summary(60)["案内"])
        self.data["jobs"].update(by_state={"PENDING": 2}, pending_by_reason={"Resources": 2})
        self.assertEqual(self.summary()["確認できた待機理由"], {"計算に必要な資源の空き待ち": 2})
        self.assertNotIn("案内", self.summary())
        self.cloud["TERMINATING"] = 1
        self.assertNotIn("最初の削除判定", self.summary())

    def test_starting_not_added_to_log_evidence(self):
        self.cloud.update(PROVISIONING=1, STARTING=2)
        entry = {"requested_nodes": 4, "cron": "BUILD_STARTED", "create_log": "CONFIGURING"}
        self.data["autoscaling"]["builds"] = [entry]
        self.assertEqual(self.summary()["起動中"], 3)
        self.assertIn("3台", self.summary()["進捗"])
        self.assertEqual(self.summary()["増設状況"][0]["要求台数"], 4)
        self.data["oci"]["status"] = "UNKNOWN"
        entry["create_log"] = "ERROR_OBSERVED"
        self.assertIn("エラー", self.summary()["注意"])
        self.assertNotIn("起動中", self.summary())
        self.assertEqual(self.summary()["OCI動的ノード"], "未確認")

    def test_partial_and_stale_never_advertise_availability(self):
        self.idle()
        for age in (121, -1):
            self.assertNotIn("案内", self.summary(age))
            self.assertNotIn("最初の削除判定", self.summary(age))
        self.data["jobs"]["status"] = "UNKNOWN"
        self.assertNotIn("実行中", self.summary())
        self.assertNotIn("案内", self.summary())
        self.data["nodes"]["status"] = "UNKNOWN"
        self.assertEqual(self.summary()["全体が空いているノード数"], "未確認")

    def test_one_live_query_then_local_fallback_without_extra_commands(self):
        self.data["collected_at_utc"] = brief.datetime.now(brief.timezone.utc).isoformat()
        with patch.object(brief, "live", return_value=self.data) as live:
            self.assertNotIn("資料", brief.brief())
            live.assert_called_once()
        with TemporaryDirectory() as folder, patch.object(brief, "SAVED", Path(folder)/"status.json"), \
                patch.object(brief, "live", side_effect=OSError) as live:
            brief.SAVED.write_text(json.dumps(self.data))
            self.assertEqual(brief.brief()["資料"], "定期集計")
            live.assert_called_once()
            brief.SAVED.write_text("bad json")
            self.assertIn("未確認", brief.brief()["状態"])

    def test_started_but_not_ready_does_not_invent_pending_reason(self):
        self.cloud["RUNNING"] = 1
        self.data["jobs"].update(by_state={"PENDING": 1}, pending_by_reason={"OTHER": 1})
        self.data["autoscaling"]["builds"] = [
            {"requested_nodes": 1, "cron": "BUILD_STARTED", "create_log": "CREATING"}]
        result = self.summary()
        self.assertEqual(result["待機"], 1)
        self.assertIn("1台起動しました", result["案内"])
        self.assertIn("ジョブを受け付けるための準備", result["案内"])
        for text in ("OTHER", "cron", "作成中", "待機理由", "起動待ち"):
            self.assertNotIn(text, str(result))
        self.data["autoscaling"]["builds"][0]["create_log"] = "ERROR_OBSERVED"
        self.assertIn("エラー", self.summary()["注意"])
        self.assertNotIn("準備を進め", str(self.summary()))

    def test_partial_reasons_and_unconfirmed_build(self):
        self.data["jobs"].update(by_state={"PENDING": 2}, pending_by_reason={"OTHER": 1, "Licenses": 1})
        entry = {"requested_nodes": 1, "cron": "MATCHING_BUILD_CANDIDATE", "create_log": "NO_MATCH"}
        self.data["autoscaling"]["builds"] = [entry]
        self.assertEqual(self.summary()["確認できた待機理由"], {"ライセンスの空き待ち": 1})
        self.assertIn("未確認", self.summary()["増設状況"][0]["進み具合"])
        entry["cron"] = "BUILD_STARTED"
        self.assertIn("始まりました", self.summary()["増設状況"][0]["進み具合"])
