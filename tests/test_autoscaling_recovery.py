"""Scheduler regression tests. All cloud, Terraform and Slurm calls stay local."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CRON = ROOT / 'autoscaling/crontab/autoscale_slurm_disable-resize.sh'
NAME = 'batch-q-1-cpu-x'
NODE = 'batch-q-cpu-x-node-6'
NODE_REASON = ('Nodes required for job are DOWN, DRAINED or reserved for jobs '
               'in higher priority partitions')
GEN = NAME + '_202612231020'


def row(job='1', count=1, reason='Resources'):
    return 'PENDING;{};(null);{};batch-q;alice;(null);{}'.format(job, count, reason)


def state(value):
    return dict(State=value, CPUAlloc='0', Reason='', LastBusyTime='2020-01-01T00:00:00')


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(mock.patch.object(sys, 'path', [str(ROOT / 'bin')] + sys.path))
        import autoscaling_recovery
        self.r = autoscaling_recovery
        self.folder = self.root / 'autoscaling/clusters' / NAME
        self.folder.mkdir(parents=True)
        stack.enter_context(contextlib.chdir(self.folder))
        self.m = m = types.ModuleType('scheduler')
        exec(compile(CRON.read_text().split('\nautoscaling = getAutoscaling()')[0],
                     str(CRON), 'exec'), m.__dict__)
        self.kind = dict(name='standard', instance_keyword='cpu-x', permanent=False,
                         default=True, shape='VM', cluster_network=False,
                         max_cluster_size=2, max_number_nodes=4, max_cluster_count=1)
        self.config = [dict(name='batch-q', instance_types=[self.kind])]
        m.config = self.config
        m.clusters_path = str(self.folder.parent)
        m.time = mock.Mock()
        m.subprocess = mock.Mock()
        m.getTopology = mock.Mock(return_value=[NODE])
        m.getNodeSnapshot = mock.Mock(return_value=state('FUTURE'))
        m.ensureNoJobs = mock.Mock()
        m.runSlurm = mock.Mock()
        Path(self.r.LOCK).touch()
        Path('cluster_options').write_text('standard batch-q')
        Path('cluster_id').write_text(GEN)
        Path('variables.tf').write_text('variable "cluster_name" {default = "' + NAME + '" }')
        Path('inventory').write_text(
            '[compute_to_add]\n[compute_configured]\nalias ansible_host=10.0.0.5 '
            'oci_instance_id=ocid1.instance.region.id\n[all:vars]\nprivate_subnet=10.0.0.0/24\n'
            'queue=batch-q\ninstance_type=standard\ncluster_name=' + NAME + '\nslurm = true\n')
        self.terraform()
        self.used = {}
        self.current = {}

    def terraform(self, lineage='test', oid='pool-1'):
        resources = [dict(mode='managed', type='oci_core_instance_pool',
                          instances=[dict(attributes=dict(display_name=NAME, id=oid))])] if oid else []
        Path('terraform.tfstate').write_text(json.dumps(dict(lineage=lineage, resources=resources)))

    def launch(self, initial, responses, building=None):
        m = self.m
        m.getJobs = mock.Mock(side_effect=responses)
        requests = m.creationRequests(initial, self.config, include_constraint=True)
        m.launchRequests(requests, self.config, self.used, self.current, building or {})
        return [c.args[0][4:8] for c in m.subprocess.Popen.call_args_list]

    def test_controller_node_description_reaches_guard_after_recheck(self):
        self.config[0]['name'] = 'compute'
        self.kind.update(name='hpc-default', instance_keyword='hpc')
        line = 'PENDING;1;(null);1;compute;opc;(null);' + NODE_REASON
        self.assertEqual(self.launch([line], [[line]]), [['compute-1-hpc', 'hpc-default', 'compute', '1']])
        self.m.getJobs.assert_called_once_with('1')

    def test_node_description_does_not_override_hold_or_dependency(self):
        pending = row(reason=NODE_REASON)
        self.assertEqual(self.launch([pending], [[row(reason='JobHeldUser')]]), [])
        self.m.getJobs.assert_called_once_with('1')
        dependent = pending.replace(';alice;(null);', ';alice;afterok:2;')
        self.assertEqual(self.launch([dependent, pending + ' (unknown)'], []), [])
        self.m.getJobs.assert_not_called()

    def test_rejected_size_never_consumes_last_slot(self):
        self.assertEqual(self.launch([row('1', 3), row('2')], [[row('2')]]),
                         [[NAME, 'standard', 'batch-q', '2']])
        self.assertEqual(self.used, {'batch-q': {'standard': [1]}})
        self.m.getJobs.assert_called_once_with('2')
        self.assertEqual(self.m.subprocess.Popen.call_args.kwargs['env']['OCI_HPC_AUTOMATIC_CREATE'], '1')

    def test_total_includes_building_without_consuming_slot(self):
        result = self.launch([row('1', 2), row('2')], [[row('2')]], {'batch-q': {'standard': 3}})
        self.assertEqual(result[0][-1], '2')
        self.assertEqual(self.current['batch-q']['standard'], 1)

    def test_existing_and_new_indices_respect_both_limits(self):
        self.kind['max_cluster_count'] = 3
        self.used = {'batch-q': {'standard': [1, 3]}}
        result = self.launch([row(), row('2')], [[row()]])
        self.assertEqual([item[0] for item in result], ['batch-q-2-cpu-x'])
        self.assertEqual(self.used['batch-q']['standard'], [1, 3, 2])

    def test_dispatch_error_does_not_reserve_slot(self):
        self.m.subprocess.Popen.side_effect = [OSError('busy'), mock.Mock()]
        result = self.launch([row(), row('2')], [[row()], [row('2')]])
        self.assertEqual([item[0] for item in result], [NAME, NAME])
        self.assertEqual(self.current['batch-q']['standard'], 1)

    def test_job_is_rechecked_after_previous_launch_and_sleep(self):
        self.kind['max_cluster_count'] = 4
        self.assertEqual(len(self.launch([row(), row('2')], [[row()], []])), 1)
        self.m.time.sleep.assert_called_once_with(5)
        self.assertEqual(self.m.getJobs.call_args_list, [mock.call('1'), mock.call('2')])

    def test_no_dispatch_if_cancelled_held_changed_or_unreadable(self):
        rows = [[], [row().replace(';(null);1;', ';VM&other;1;')], [row(reason='JobHeldUser')], [row().replace('PENDING', 'RUNNING')],
                [row(count=2)], [row().replace('alice', 'bob')], [row().replace('batch-q', 'other')],
                [row().replace(';(null);Resources', ';afterok:8;Resources')], [row(), row()],
                self.m.SafetyCheckError('timeout')]
        self.assertEqual(self.launch([row()] * len(rows), rows), [])
        self.assertFalse(self.used)
        self.assertFalse(self.current)

    def test_exact_array_task_and_component_with_valid_sibling(self):
        self.kind['max_cluster_count'] = 3
        jobs = [row('8_1'), row('8_2'), row('8+0')]
        result = self.launch(jobs, [[jobs[1]], jobs, jobs])
        self.assertEqual([item[-1] for item in result], ['8_2', '8+0'])

    def mark_build(self):
        Path(self.r.BUILD).write_text(GEN)
        Path('currently_building').write_text('1 standard batch-q')

    def due(self):
        with mock.patch.object(self.m, 'getNodeSnapshot', return_value=state('IDLE+DRAIN')), \
                mock.patch.object(self.m, 'getTopology', return_value=[NODE]):
            self.m.checkRecovery('--begin-delete', NAME, NODE, self.config)
        record = json.loads(Path(self.r.JOURNAL).read_text())
        record['after'] = 0
        self.r.save(self.folder, record)
        return record

    def scan(self):
        self.m.recoverWorkspaces(self.config)

    def test_live_operation_resize_and_terraform_block_recovery(self):
        self.mark_build()
        for filename in (self.r.LOCK, '.oci-hpc-resize.lock', 'terraform.tfstate'):
            with open(filename, 'a+') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                self.scan()
        self.m.subprocess.Popen.assert_not_called()
        self.assertTrue(Path('currently_building').exists())

    def test_legacy_or_permanent_marker_never_authorizes_delete(self):
        self.mark_build()
        Path(self.r.LOCK).unlink()
        self.scan()
        Path(self.r.LOCK).touch()
        self.kind['permanent'] = True
        self.scan()
        self.m.subprocess.Popen.assert_not_called()
        self.assertTrue(Path('currently_building').exists())

    def test_interrupted_before_apply_quarantines_without_destroy(self):
        self.mark_build()
        Path('.before-first-apply').touch()
        Path('inventory').unlink()
        Path('terraform.tfstate').unlink()
        self.scan()
        self.assertFalse(self.folder.exists())
        self.assertEqual(len(list(self.folder.parent.glob('.interrupted-*'))), 1)
        self.m.subprocess.Popen.assert_not_called()

    def test_registered_build_rejoins_normal_idle_checks_without_force(self):
        self.mark_build()
        self.m.getNodeSnapshot.return_value = state('ALLOCATED')
        self.scan()
        self.m.subprocess.Popen.assert_not_called()
        self.assertFalse(Path('currently_building').exists())

    def test_unregistered_build_rechecked_under_lock(self):
        self.mark_build()
        self.scan()
        self.assertEqual(self.m.subprocess.Popen.call_args.args[0][1:], [NAME, 'ABANDONED', GEN])
        self.m.getNodeSnapshot.return_value = state('ALLOCATED')
        with self.assertRaises(self.m.SafetyCheckError):
            self.m.checkRecovery('--recover-build', NAME, GEN, self.config)
        self.assertFalse(Path(self.r.JOURNAL).exists())

    def test_destroy_retry_after_topology_and_inventory_disappear(self):
        record = self.due()
        Path('inventory').unlink()
        Path('currently_destroying').touch()
        self.terraform(oid=None)
        self.scan()
        self.assertEqual(self.m.subprocess.Popen.call_args.args[0][1:], [NAME, 'RETRY', record['token']])
        self.m.checkRecovery('--resume-delete', NAME, record['token'], self.config)
        self.m.getTopology.assert_not_called()
        self.assertEqual(self.m.getNodeSnapshot.call_count, 2)
        self.assertIsNone(self.r.read_due(self.folder))

    def test_retry_refuses_wrong_token_new_resources_or_generation(self):
        record = self.due()
        with self.assertRaises(ValueError):
            self.r.read_due(self.folder, 'wrong')
        self.terraform(lineage='other')
        self.scan()
        self.terraform(oid='replacement')
        self.scan()
        self.terraform()
        Path('cluster_id').write_text(NAME + '_202612241020')
        self.scan()
        self.m.subprocess.Popen.assert_not_called()
        self.assertTrue(Path(self.r.JOURNAL).exists())

    def test_retry_protects_jobs_and_changed_membership(self):
        record = self.due()
        for value in ('ALLOCATED', 'COMPLETING', 'MIXED'):
            self.m.getNodeSnapshot.return_value = state(value)
            with self.assertRaises(self.m.SafetyCheckError):
                self.m.checkRecovery('--resume-delete', NAME, record['token'], self.config)
        self.m.getNodeSnapshot.return_value = state('IDLE+DRAIN')
        self.m.ensureNoJobs.side_effect = self.m.SafetyCheckError('SUSPENDED')
        with self.assertRaises(self.m.SafetyCheckError):
            self.m.checkRecovery('--resume-delete', NAME, record['token'], self.config)
        self.assertEqual(self.r.read_due(self.folder)['attempts'], 0)

    def test_retry_is_bounded_and_backed_off(self):
        record = self.due()
        with mock.patch.object(self.r.time, 'time', return_value=1000):
            self.m.checkRecovery('--resume-delete', NAME, record['token'], self.config)
            self.scan()
            saved = json.loads(Path(self.r.JOURNAL).read_text())
            self.assertEqual(saved['after'], 1600)
            saved.update(attempts=3, after=0)
            self.r.save(self.folder, saved)
            self.scan()
        self.m.subprocess.Popen.assert_not_called()

    def test_missing_inventory_only_before_configure(self):
        self.mark_build()
        Path('inventory').unlink()
        self.m.runSlurm.return_value = 'SwitchName=inactive-batch-q-cpu-x Nodes=n[1-5]'
        self.scan()
        self.m.subprocess.Popen.assert_not_called()
        Path('.before-configure').touch()
        self.scan()
        self.m.subprocess.Popen.assert_called_once()
        Path('.before-configure').rename('.slurm-configure-started')
        with self.assertRaises(self.m.SafetyCheckError):
            self.m.checkRecovery('--recover-build', NAME, GEN, self.config)

    def test_no_automatic_destroy_after_loss_of_drain(self):
        self.m.getNodeSnapshot.return_value = state('IDLE')
        with self.assertRaises(self.m.SafetyCheckError):
            self.m.checkRecovery('--begin-delete', NAME, NODE, self.config)
        self.assertFalse(Path(self.r.JOURNAL).exists())

    def test_shell_destroy_failure_is_retried_even_after_slurm_and_inventory_loss(self):
        # Execute the real deletion flow against a private tree. Neither the
        # real Terraform binary nor any external controller script is invoked.
        tools = self.root / 'bin'
        tools.mkdir()
        (self.root / 'logs').mkdir()
        cron = self.root / 'autoscaling/crontab'
        cron.mkdir()
        queues = self.root / 'queues.conf'
        queues.write_text(self.m.yaml.safe_dump({'queues': self.config}))
        (cron / CRON.name).write_text(CRON.read_text()
            .replace('/opt/oci-hpc/conf/queues.conf', str(queues))
            .replace('/opt/oci-hpc/bin', str(tools)))
        for helper in ('initial_configure_state.py', 'autoscaling_recovery.py'):
            shutil.copy(ROOT / 'bin' / helper, tools)
        (tools / 'resize.py').write_text('raise SystemExit(0)\n')
        script = tools / 'delete_cluster.sh'
        script.write_text((ROOT / 'bin/delete_cluster.sh').read_text()
                          .replace('if [ $EUID -eq 0 ]', 'if false')
                          .replace('/opt/oci-hpc/bin/', str(tools) + '/'))
        for name, body in {
                'flock': 'exit 0',
                'sleep': 'exit 0',
                'cleanup.sh': 'exit 0',
                'squeue': 'exit 0',
                'scontrol': """case "$*" in
                    *'show topology'*) if [ -f inventory ]; then echo 'SwitchName=batch-q-1-cpu-x Nodes=batch-q-cpu-x-node-6'; fi ;;
                    *'show hostnames'*) echo batch-q-cpu-x-node-6 ;;
                    *'show node '*) echo "NodeName=batch-q-cpu-x-node-6 State=$FAKE_STATE CPUAlloc=0 LastBusyTime=2020-01-01T00:00:00" ;;
                    *) exit 2 ;;
                esac""",
                'terraform': """if [ "$1" == destroy ]; then
                    echo destroy >> "$TEST_ROOT/calls"
                    rm -f inventory
                    exit "$FAIL_DESTROY"
                fi
                exit 0""",
        }.items():
            exe = tools / name
            exe.write_text('#!/bin/bash\n' + body + '\n')
            exe.chmod(0o700)
        env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'],
                   TEST_ROOT=str(self.root), HOME=str(self.root), FAIL_DESTROY='1',
                   FAKE_STATE='IDLE+DRAIN')
        def execute(mode, arg):
            return subprocess.run(['bash', str(script), NAME, mode, arg], cwd=self.root, env=env,
                                  text=True, capture_output=True, timeout=25)
        result = execute('AUTO', NODE)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual((self.root / 'calls').read_text().splitlines(), ['destroy'] * 6)
        self.assertTrue(Path('currently_destroying').exists())
        self.assertFalse(Path('inventory').exists())
        saved = json.loads(Path(self.r.JOURNAL).read_text())
        saved['after'] = 0
        self.r.save(self.folder, saved)
        self.scan()
        mode, token = self.m.subprocess.Popen.call_args.args[0][-2:]
        self.assertEqual(mode, 'RETRY')
        env.update(FAIL_DESTROY='0', FAKE_STATE='ALLOCATED')
        self.assertNotEqual(execute(mode, token).returncode, 0)
        self.assertTrue(self.folder.exists())
        env.update(FAKE_STATE='FUTURE')
        os.chdir(self.root)
        result = execute(mode, token)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'calls').read_text().splitlines(), ['destroy'] * 7)
        self.assertFalse(self.folder.exists())
