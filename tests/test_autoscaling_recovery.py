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

    def pending_verification(self):
        self.mark_build()
        Path('inventory').unlink()
        Path('terraform.tfstate').unlink()
        Path('.pool-job').write_text('1')
        Path('.pool-generation').write_text('a' * 32)
        Path('.pool-started').write_text('1767225600')
        Path('.before-configure').touch()
        Path('.cleanup-failure').write_text('listing failed')
        self.scan()
        self.assertFalse(Path('currently_building').exists())
        self.assertTrue(Path(self.r.VERIFY).exists())
        self.assertTrue(Path('.cleanup-failure').exists())
        self.m.subprocess.Popen.assert_not_called()

    def test_changed_or_missing_pool_job_never_releases_reservation(self):
        self.pending_verification()
        record = json.loads(Path(self.r.VERIFY).read_text())
        self.m.runSlurm.return_value = 'SwitchName=inactive-batch-q-cpu-x'
        job = Path('.pool-job')
        for value in ('888', '', None):
            with self.subTest(value=value), mock.patch('autoscaling_pool_check.main', return_value=0) as lookup, \
                    mock.patch.object(self.r.time, 'time', return_value=record['after'] + 1):
                if value is None:
                    job.unlink()
                else:
                    job.write_text(value)
                self.scan()
                lookup.assert_not_called()
                self.assertTrue(self.folder.exists())
                self.assertEqual(json.loads(Path(self.r.VERIFY).read_text()), record)
                self.m.subprocess.Popen.assert_not_called()

    def test_build_transition_during_slurm_snapshot_defers_only_affected_type(self):
        self.kind.update(max_cluster_count=3, max_number_nodes=2)
        self.config.append(dict(name='other', instance_types=[self.kind]))
        self.m.getJobs = lambda *args: [row('101'), row('909').replace('batch-q', 'other')]
        marker = self.folder / 'currently_building'

        def dispatched():
            self.m.subprocess.Popen.reset_mock()
            requests, _, _, _, _, used, current, building = self.m.getstatus_slurm()
            self.m.launchRequests(requests, self.config, used, current, building)
            return [call.args[0][7] for call in self.m.subprocess.Popen.call_args_list]

        for mode in ('gone', 'replace', 'during-read', 'workspace-gone'):
            with self.subTest(mode=mode):
                marker.write_text('2 standard batch-q')
                def clusters():
                    if mode == 'gone':
                        marker.unlink()
                    elif mode == 'replace':
                        temp = self.folder / '.building.tmp'
                        temp.write_text('1 standard batch-q')
                        temp.replace(marker)
                    elif mode == 'workspace-gone':
                        self.folder.rename(self.folder.parent / '.archived')
                    return []

                original = Path.read_text
                def read(path, *args, **kwargs):
                    if mode == 'during-read' and path == marker:
                        path.unlink()
                    return original(path, *args, **kwargs)

                self.m.getClusters = clusters
                try:
                    with mock.patch.object(Path, 'read_text', read):
                        self.assertEqual(dispatched(), ['909'])
                finally:
                    if mode == 'workspace-gone':
                        (self.folder.parent / '.archived').rename(self.folder)
                self.m.getClusters = lambda: []
                self.assertEqual(dispatched(), ['101', '909'] if not marker.exists()
                                 or mode == 'replace' else ['909'])

    def test_in_place_rewrite_with_identical_metadata_blocks_dispatch(self):
        # R5-01: a coarse filesystem clock can give both writes the same ctime.
        self.kind.update(max_cluster_count=2, max_number_nodes=2)
        self.config.append(dict(name='other', instance_types=[self.kind]))
        self.m.getJobs = lambda *args: [row('101'), row('909').replace('batch-q', 'other')]
        marker = self.folder / 'currently_building'
        marker.write_text('2 standard batch-q')
        version = self.m.buildMarkerVersion(marker)

        def rewrite():
            marker.write_text('1 standard batch-q')
            return []

        def dispatch():
            self.m.subprocess.Popen.reset_mock()
            requests, _, _, _, _, used, current, building = self.m.getstatus_slurm()
            self.m.launchRequests(requests, self.config, used, current, building)
            return [call.args[0][7] for call in self.m.subprocess.Popen.call_args_list]

        with mock.patch.object(self.m, 'buildMarkerVersion', return_value=version):
            self.m.getClusters = rewrite
            self.assertEqual(dispatch(), ['909'])
            self.m.getClusters = lambda: []
            self.assertEqual(dispatch(), ['101', '909'])

    def test_corrupt_build_marker_blocks_only_affected_capacity(self):
        self.kind.update(max_cluster_count=3, max_number_nodes=2)
        self.m.getClusters = lambda: []
        self.m.getJobs = lambda *args: [row('2')]
        marker = Path('currently_building')
        for bad in ('NaN standard batch-q', '0 standard batch-q', '-1 standard batch-q',
                    '2 unknown batch-q', '2 standard other', '2 standard', '', '1 standard batch-q extra'):
            with self.subTest(marker=bad):
                marker.write_text(bad)
                requests, _, _, _, _, used, current, building = self.m.getstatus_slurm()
                self.m.launchRequests(requests, self.config, used, current, building)
                self.m.subprocess.Popen.assert_not_called()
        self.config.append(dict(name='other', instance_types=[self.kind]))
        self.m.getJobs = lambda *args: [row('2'), row('3').replace('batch-q', 'other')]
        self.assertEqual([r[3] for r in self.m.getstatus_slurm()[0]], ['3'])
        self.m.getJobs = lambda *args: [row('2')]
        marker.write_text('1 standard batch-q')
        requests, _, _, _, _, used, current, building = self.m.getstatus_slurm()
        self.m.launchRequests(requests, self.config, used, current, building)
        self.m.subprocess.Popen.assert_called_once()

    def test_no_state_read_only_retry_and_other_job(self):
        self.pending_verification()
        self.kind['max_cluster_count'] = 2
        self.m.getClusters = lambda: []
        self.m.getJobs = lambda *args: [row('1'), row('2')]
        requests, _, _, builds, _, used, current, building = self.m.getstatus_slurm()
        self.assertEqual([r[3] for r in requests], ['2'])
        self.assertEqual(builds, [])
        self.assertEqual(building['batch-q']['standard'], 1)
        self.m.launchRequests(requests, self.config, used, current, building)
        self.assertEqual(self.m.subprocess.Popen.call_args.args[0][4], 'batch-q-2-cpu-x')
        self.m.subprocess.Popen.reset_mock()
        self.m.runSlurm.return_value = 'SwitchName=inactive-batch-q-cpu-x'
        with mock.patch('autoscaling_pool_check.main', side_effect=[1, 0]) as lookup:
            self.scan()
            lookup.assert_not_called()
            for _ in range(2):
                after = json.loads(Path(self.r.VERIFY).read_text())['after']
                with mock.patch.object(self.r.time, 'time', return_value=after):
                    self.scan()
            self.assertEqual(lookup.call_count, 2)
        self.assertFalse(self.folder.exists())
        self.assertEqual(len(list(self.folder.parent.glob('.verified-*/.cleanup-failure'))), 1)
        self.m.subprocess.Popen.assert_not_called()

    def test_no_state_retries_bounded_and_generation_fenced(self):
        self.pending_verification()
        with mock.patch('autoscaling_pool_check.main', return_value=1) as lookup:
            Path('.pool-generation').write_text('b' * 32)
            with mock.patch.object(self.r.time, 'time', return_value=10**12):
                self.scan()
            lookup.assert_not_called()
            Path('.pool-generation').write_text('a' * 32)
            for _ in range(5):
                after = json.loads(Path(self.r.VERIFY).read_text())['after']
                with mock.patch.object(self.r.time, 'time', return_value=after):
                    self.scan()
            self.assertEqual(lookup.call_count, 3)
        self.assertTrue(Path('.cleanup-failure').exists())
        self.m.subprocess.Popen.assert_not_called()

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

    def setup_slurm_cleanup(self, snapshot='DOWN+DRAIN'):
        self.r.begin(self.folder, [NODE], normal_delete=True)
        self.m.getNodeSnapshot.return_value = state(snapshot)
        self.switch = NAME
        def control(args):
            if 'topology' in args:
                return 'SwitchName={} Nodes={}'.format(self.switch, NODE)
            if 'hostnames' in args:
                return args[-1]
            if 'update' in args:
                self.m.getNodeSnapshot.return_value = state('FUTURE')
            if 'reconfigure' in args:
                self.switch = 'inactive-batch-q-cpu-x'
        self.m.runSlurm.side_effect = control

    def finish_slurm(self):
        self.m.checkRecovery('--finish-slurm', NAME, 'AUTO', self.config)

    def test_finish_after_pool_restart_and_successful_ansible_is_read_only(self):
        # results9: by the time --finish-slurm ran, Ansible had already
        # returned the node and its topology after OCI restarted the member.
        self.setup_slurm_cleanup('FUTURE')
        self.switch = 'inactive-batch-q-cpu-x'
        self.finish_slurm()
        self.m.subprocess.run.assert_not_called()
        self.assertFalse(any('update' in c.args[0] or 'reconfigure' in c.args[0]
                             for c in self.m.runSlurm.call_args_list))

    def test_unresponsive_drained_member_can_be_returned_without_restart(self):
        self.setup_slurm_cleanup('IDLE+DRAIN+NOT_RESPONDING')
        self.finish_slurm()
        self.m.ensureNoJobs.assert_called_once_with([NODE])
        self.assertEqual(self.switch, 'inactive-batch-q-cpu-x')
        self.assertEqual(self.m.getNodeSnapshot.return_value['State'], 'FUTURE')
        self.assertEqual(self.m.subprocess.run.call_args.args[0][:5], ['ansible-playbook', '-i', 'localhost,', '-c', 'local'])

    def test_restarted_member_that_lost_drain_cannot_be_reclaimed(self):
        self.setup_slurm_cleanup('IDLE+DRAIN+NOT_RESPONDING')
        # A fresh registration without the deletion fence must abort cleanup.
        self.m.getNodeSnapshot.return_value = state('IDLE+NOT_RESPONDING')
        with self.assertRaisesRegex(self.m.SafetyCheckError, 'fence lost'):
            self.finish_slurm()
        self.m.subprocess.run.assert_not_called()
        self.assertFalse(any('update' in c.args[0] for c in self.m.runSlurm.call_args_list))
        self.assertTrue(Path(self.r.JOURNAL).is_file())

    def test_stopped_compute_cleanup_needs_no_compute_ssh(self):
        self.setup_slurm_cleanup()
        plays = []
        def capture(cmd, **kw):
            plays.append(json.loads(Path(cmd[-1]).read_text()))
        self.m.subprocess.run.side_effect = capture
        self.finish_slurm()
        self.m.ensureNoJobs.assert_called_once_with([NODE])
        args = self.m.subprocess.run.call_args.args[0]
        self.assertFalse(Path(args[-1]).exists())
        self.assertEqual(args[:5], ['ansible-playbook', '-i', 'localhost,', '-c', 'local'])
        self.assertEqual(plays[0][0]['tasks'][0]['slurm_topology'], dict(path='/etc/slurm/topology.conf',
            action='remove', cluster=NAME, inactive='inactive-batch-q-cpu-x', nodes=[NODE]))
        self.finish_slurm()
        self.assertEqual(self.m.subprocess.run.call_count, 1)

    def test_topology_failure_after_future_can_retry(self):
        self.setup_slurm_cleanup()
        self.m.subprocess.run.side_effect = subprocess.CalledProcessError(4, 'ansible-playbook')
        with self.assertRaises(subprocess.CalledProcessError):
            self.finish_slurm()
        self.assertEqual(self.switch, NAME)
        self.assertEqual(self.m.getNodeSnapshot.return_value['State'], 'FUTURE')
        self.assertTrue(Path(self.r.JOURNAL).is_file())
        self.assertFalse(Path(self.m.subprocess.run.call_args.args[0][-1]).exists())
        self.m.subprocess.run.side_effect = None
        self.finish_slurm()
        self.assertEqual(self.switch, 'inactive-batch-q-cpu-x')
        self.assertEqual(sum('update' in c.args[0] for c in self.m.runSlurm.call_args_list), 1)

    @unittest.skipUnless(shutil.which('ansible-playbook'), 'Ansible CLI required')
    def test_controller_only_recovery_with_real_topology_module(self):
        self.setup_slurm_cleanup()
        topology = self.root / 'topology.conf'
        topology.write_text('SwitchName=inactive-batch-q-cpu-x Nodes=batch-q-cpu-x-node-1\n'
                            'SwitchName=' + NAME + ' Nodes=' + NODE + '\n'
                            'SwitchName=' + NAME + '-other Nodes=batch-q-cpu-x-node-7\n')
        control = self.root / 'scontrol'
        control.write_text("""#!/bin/bash
case "$2" in
  hostname) echo "$3" | tr ',' '\n' ;;
  hostlistsorted) echo "$3" ;;
  *) exit 1 ;;
esac
""")
        control.chmod(0o700)
        def execute(cmd, **kw):
            # Exercise the same local playbook without sudo or /etc.
            self.assertEqual(cmd[0], 'ansible-playbook')
            cmd.remove('-b')
            path = Path(cmd[-1])
            play, = json.loads(path.read_text())
            self.assertEqual(play['hosts'], 'localhost')
            self.assertFalse(play['gather_facts'])
            play['tasks'][0]['slurm_topology']['path'] = str(topology)
            path.write_text(json.dumps([play]))
            cmd.extend(['-e', 'ansible_python_interpreter=' + sys.executable])
            return subprocess.run(cmd, env=dict(os.environ,
                PATH=str(self.root) + os.pathsep + os.environ['PATH']), **kw)
        self.m.script_path = str(ROOT / 'bin')
        self.m.subprocess.run.side_effect = execute
        self.finish_slurm()
        self.assertEqual(topology.read_text(),
                         'SwitchName=inactive-batch-q-cpu-x Nodes=batch-q-cpu-x-node-1,' + NODE +
                         '\nSwitchName=' + NAME + '-other Nodes=batch-q-cpu-x-node-7\n')

    def test_future_node_with_stale_switch_is_repaired(self):
        self.setup_slurm_cleanup('FUTURE')
        self.finish_slurm()
        self.assertFalse(any('update' in c.args[0] for c in self.m.runSlurm.call_args_list))
        self.assertEqual(self.switch, 'inactive-batch-q-cpu-x')

    def test_cleanup_rejects_busy_unfenced_and_foreign_nodes(self):
        for value in ('ALLOCATED+DRAIN', 'IDLE', 'COMPLETING+DRAIN'):
            self.setup_slurm_cleanup(value)
            with self.assertRaises(self.m.SafetyCheckError):
                self.finish_slurm()
        self.setup_slurm_cleanup()
        self.switch = NAME + '-other'
        with self.assertRaises(self.m.SafetyCheckError):
            self.finish_slurm()
        self.switch = NAME
        self.m.ensureNoJobs.side_effect = self.m.SafetyCheckError('suspended')
        with self.assertRaises(self.m.SafetyCheckError):
            self.finish_slurm()
        self.m.subprocess.run.assert_not_called()
        self.assertFalse(any('update' in c.args[0] for c in self.m.runSlurm.call_args_list))

    def test_cleanup_rejects_replaced_generation_or_inventory(self):
        self.setup_slurm_cleanup()
        self.terraform(lineage='replaced')
        with self.assertRaises(ValueError):
            self.finish_slurm()
        self.terraform()
        p = Path('inventory')
        p.write_text(p.read_text().replace('10.0.0.5', '10.0.0.6'))
        with self.assertRaises(self.m.SafetyCheckError):
            self.finish_slurm()
        self.m.runSlurm.assert_not_called()

    def test_failed_local_topology_keeps_journal(self):
        self.setup_slurm_cleanup()
        self.m.subprocess.run.side_effect = subprocess.CalledProcessError(2, 'ansible')
        with self.assertRaises(subprocess.CalledProcessError):
            self.finish_slurm()
        self.assertTrue(Path(self.r.JOURNAL).is_file())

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
        for helper in ('initial_configure_state.py', 'autoscaling_recovery.py', 'autoscaling_requests.py'):
            shutil.copy(ROOT / 'bin' / helper, tools)
        (tools / 'resize.py').write_text('raise SystemExit(0)\n')
        script = tools / 'delete_cluster.sh'
        script.write_text((ROOT / 'bin/delete_cluster.sh').read_text()
                          .replace('if [ $EUID -eq 0 ]', 'if false')
                          .replace('/opt/oci-hpc/bin/', str(tools) + '/'))
        for name, body in {
                'flock': 'exit 0',
                'sleep': 'exit 0',
                'cleanup.sh': 'touch cleaned',
                'sudo': 'exit 1',
                'squeue': 'exit 0',
                'scontrol': """case "$*" in
                    *'show topology'*) if [ -f cleaned ]; then echo 'SwitchName=inactive-batch-q-cpu-x Nodes=batch-q-cpu-x-node-6'; elif [ -f inventory ]; then echo 'SwitchName=batch-q-1-cpu-x Nodes=batch-q-cpu-x-node-6'; fi ;;
                    *'show hostnames'*) echo batch-q-cpu-x-node-6 ;;
                    *'show node '*) if [ -f inventory ] && [ -f cleaned ]; then FAKE_STATE=FUTURE; fi; echo "NodeName=batch-q-cpu-x-node-6 State=$FAKE_STATE CPUAlloc=0 LastBusyTime=2020-01-01T00:00:00" ;;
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
        # Simulate SSH failure and a failed local state update. No cloud
        # destroy is allowed, and the journal remains eligible for retry.
        cleanup = tools / 'cleanup.sh'
        success = cleanup.read_text()
        cleanup.write_text('#!/bin/bash\nexit 4\n')
        result = execute('AUTO', NODE)
        self.assertIn('Slurm cleanup unverified', result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'calls').exists())
        self.assertTrue(Path('inventory').exists())
        saved = json.loads(Path(self.r.JOURNAL).read_text())
        saved['after'] = 0
        self.r.save(self.folder, saved)
        cleanup.write_text(success)
        result = execute('RETRY', saved['token'])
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
