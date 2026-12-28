"""Run the production scheduler and failed-create gates without OCI or Slurm."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'autoscaling/crontab/autoscale_slurm_disable-resize.sh'
DEFS, MAIN = SCRIPT.read_text().split('\nautoscaling = getAutoscaling()\n', 1)
NAME = 'batch-q-1-cpu-x'
NODE = 'batch-q-cpu-x-node-6'


def job(reason='Resources', job_id='5', queue='batch-q', dependency='(null)'):
    return 'PENDING;{};(null);2;{};alice;{};{}'.format(job_id, queue, dependency, reason)


def snapshot(state='IDLE', reason=''):
    return dict(State=state, CPUAlloc='0', Reason=reason, LastBusyTime='2020-01-01T00:00:00')


class SchedulerSafety(unittest.TestCase):
    def setUp(self):
        self.m = types.ModuleType('scheduler')
        exec(compile(DEFS, str(SCRIPT), 'exec'), self.m.__dict__)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cluster = self.root / 'clusters' / NAME
        self.cluster.mkdir(parents=True)
        (self.cluster / 'cluster_options').write_text('standard batch-q\n')
        self.m.clusters_path = str(self.root / 'clusters')
        self.m.lockfile = str(self.root / 'scheduler.lock')
        self.instance = dict(name='standard', instance_keyword='cpu-x', permanent=False,
                             default=True, shape='VM', cluster_network=False,
                             max_cluster_size=8, max_number_nodes=16, max_cluster_count=4)
        self.m.config = [dict(name='batch-q', instance_types=[self.instance])]
        self.m.getClusters = mock.Mock(return_value=[NODE])
        self.m.getNodeDetails = mock.Mock(return_value='VM,standard batch-q')
        self.m.getClusterName = mock.Mock(return_value=NAME)
        self.m.getTopology = mock.Mock(return_value=[NODE])
        self.m.getNodeSnapshot = mock.Mock(return_value=snapshot())
        self.m.getJobs = mock.Mock(return_value=[])
        self.m.runSlurm = mock.Mock(return_value='')
        self.m.ensureNoJobs = mock.Mock()

    def requests(self, *rows):
        return self.m.creationRequests(rows, self.m.config)

    def test_both_schedulers_skip_permanent_unknown_and_changed_constraints(self):
        fixed = dict(self.instance, name='permanent', permanent=True, default=False,
                     instance_keyword='fixed')
        self.m.config[0]['instance_types'].insert(0, fixed)
        for script in (SCRIPT, SCRIPT.with_name('autoscale_slurm.sh')):
            mod = types.ModuleType('scheduler')
            exec(compile(script.read_text().split('\nautoscaling = getAutoscaling()')[0],
                         str(script), 'exec'), mod.__dict__)
            mod.clusters_path = str(self.root / 'clusters')
            mod.config = self.m.config
            mod.getClusters = lambda: []
            for feature in ('permanent', 'missing', 'VM&permanent', 'VM', 'standard&VM', 'missing|VM'):
                line = job(job_id='42_1').replace('(null)', feature, 1)
                mod.getJobs = lambda *a: [line]
                requests = mod.getstatus_slurm()[0]
                if feature in ('permanent', 'missing', 'VM&permanent'):
                    self.assertEqual(requests, [])
                else:
                    self.assertEqual(requests[0][1], 'standard')
                    self.assertTrue(mod.stillPending(requests[0], mod.config))
                    mod.getJobs = lambda *a: [job(job_id='42_1')]
                    self.assertFalse(mod.stillPending(requests[0], mod.config))
        with mock.patch.object(self.m.subprocess, 'Popen') as launch:
            self.m.launchRequests([[1, 'permanent', 'batch-q', '5', 'alice']], self.m.config, {}, {}, {})
            launch.assert_not_called()

    def test_only_unregistered_members_reserve_capacity(self):
        (self.cluster / 'currently_building').write_text('2 standard batch-q')
        for registered in range(3):
            self.m.getClusters.return_value = [NODE + str(i) for i in range(registered)]
            _, _, _, builds, _, _, current, building = self.m.getstatus_slurm()
            self.assertEqual(builds, [[2, 'standard', 'batch-q']])
            self.assertEqual(building['batch-q']['standard'], 2 - registered)
        self.m.getClusterName.return_value = 'batch-q-2-cpu-x'
        self.assertEqual(self.m.getstatus_slurm()[-1]['batch-q']['standard'], 2)

    def test_ready_pool_covers_registration_gap_but_expires(self):
        (self.cluster / '.pool-job').write_text('4')
        ready = self.cluster / '.pool-ready'
        ready.write_text('2 standard batch-q')
        self.m.getJobs.return_value = [job(job_id='4'), job(job_id='7')]
        for n in (0, 1, 2):
            self.m.getClusters.return_value = [NODE + str(i) for i in range(n)]
            requests, _, _, builds, _, _, _, building = self.m.getstatus_slurm()
            self.assertEqual(building['batch-q']['standard'], 2 - n)
            self.assertEqual([r[3] for r in self.m.uncoveredRequests(requests, builds)], ['7'])
        self.m.getClusters.return_value = []
        os.utime(ready, (1, 1))
        requests, _, _, builds, _, _, _, building = self.m.getstatus_slurm()
        self.assertEqual(building, {})
        self.assertEqual(self.m.uncoveredRequests(requests, builds), requests)
        self.assertEqual(len(requests), 2)

    def test_success_publishes_reservation_before_build_marker_removal(self):
        source = (ROOT / 'bin/create_cluster.sh').read_text()
        block = source[source.index('    # Hand off the reservation'):source.index('    if [ -f $monitoring_folder/activated ]', source.index('    # Hand off the reservation'))]
        for mode, automatic in [('network', '1'), ('pool', '0'), ('pool', '1')]:
            marker = self.cluster / 'currently_building'
            marker.write_text('2 standard batch-q')
            subprocess.run(['bash', '-c', block], cwd=self.cluster, check=True,
                           env=dict(os.environ, failure_mode=mode, OCI_HPC_AUTOMATIC_CREATE=automatic))
            self.assertFalse(marker.exists())
            self.assertEqual((self.cluster / '.pool-ready').exists(), mode == 'pool' and automatic == '1')
        self.assertEqual((self.cluster / '.pool-ready').read_text(), '2 standard batch-q')

    def test_registered_pool_covers_its_pending_job_after_build_marker_removed(self):
        # results8: the pool completed at :00, cron ran at :01, job started at :02.
        (self.cluster / '.pool-job').write_text('4\n')
        self.m.getClusters.return_value = [NODE, NODE + '2']
        self.m.getJobs.return_value = [job('ReqNodeNotAvail', '4')]
        self.m.getNodeSnapshot.return_value = dict(snapshot(), LastBusyTime='Unknown')
        with mock.patch.object(self.m.subprocess, 'Popen') as launch, mock.patch.object(self.m.time, 'sleep'):
            for _ in range(2):
                requests, _, _, _, _, used, current, building = self.m.getstatus_slurm()
                self.assertEqual(current['batch-q']['standard'], 2)
                self.assertEqual(building, {})
                self.m.launchRequests(requests, self.m.config, used, current, building)
            launch.assert_not_called()

    def test_pool_reservation_is_job_specific_across_registration(self):
        (self.cluster / '.pool-job').write_text('4_2')
        marker = self.cluster / 'currently_building'
        marker.write_text('2 standard batch-q')
        self.m.getJobs.return_value = [job(job_id='4_1'), job(job_id='4_2')]
        self.m.getClusters.return_value = []
        requests, _, _, builds, *_ = self.m.getstatus_slurm()
        self.assertEqual([r[3] for r in self.m.uncoveredRequests(requests, builds)], ['4_1'])
        marker.unlink()
        self.m.getClusters.return_value = [NODE, NODE + '2']
        self.assertEqual([r[3] for r in self.m.getstatus_slurm()[0]], ['4_1'])
        (self.cluster / '.pool-job').write_text('9')
        self.assertEqual(len(self.m.getstatus_slurm()[0]), 2)

    def test_no_stale_reservation_for_busy_or_insufficient_pool(self):
        (self.cluster / '.pool-job').write_text('5')
        self.m.getJobs.return_value = [job()]
        self.assertEqual(len(self.m.getstatus_slurm()[0]), 1)
        self.m.getClusters.return_value = [NODE, NODE + '2']
        self.m.getNodeSnapshot.return_value = dict(snapshot('MIXED'), CPUAlloc='1')
        self.assertEqual(len(self.m.getstatus_slurm()[0]), 1)

    def test_legacy_build_reserves_only_one_matching_request(self):
        requests = self.requests(job(job_id='4'), job(job_id='5'))
        self.assertEqual(self.m.uncoveredRequests(requests, [[2, 'standard', 'batch-q']]), requests[1:])

    def test_only_resource_and_scheduling_reasons_create(self):
        for reason in ('Resources', 'ReqNodeNotAvail', 'ReqNodeNotAvail, UnavailableNodes:n1', 'Priority'):
            self.assertEqual(self.requests(job(reason)), [[2, 'standard', 'batch-q', '5', 'alice']])
        for reason in ('JobHeldUser', 'JobHeldAdmin', 'BeginTime', 'Dependency', 'Licenses',
                       'QOSMaxJobsPerUserLimit', 'JobArrayTaskLimit', 'None', '', 'unknown'):
            self.assertEqual(self.requests(job(reason)), [])
        self.assertEqual(self.requests(job(dependency='afterok:1')), [])

    def test_constraint_array_and_heterogeneous_ids_are_preserved(self):
        self.m.config[0]['instance_types'].append(dict(self.instance, name='large', default=False))
        for jid in ('123_4', '123+0'):
            self.assertEqual(self.requests(job(job_id=jid).replace(';(null);2;', ';VM&large;2;')),
                             [[2, 'large', 'batch-q', jid, 'alice']])

    def test_constraints_require_a_satisfying_type_and_preserve_siblings(self):
        self.m.config[0]['instance_types'].append(dict(self.instance, name='large', shape='BM', default=False))
        for constraint in ('absent-feature', 'standard&absent', 'VM&large', 'absent|unknown',
                           'VM|', '[VM|BM]', 'VM&standard|large'):
            with self.subTest(constraint=constraint):
                bad = job().replace('(null)', constraint, 1)
                self.assertEqual(self.requests(bad, job(job_id='6')),
                                 [[2, 'standard', 'batch-q', '6', 'alice']])
        for constraint, expected in [('BM', 'large'), ('BM&large', 'large'),
                                     ('absent|large', 'large'), ('BM|VM', 'standard')]:
            self.assertEqual(self.requests(job().replace('(null)', constraint, 1))[0][1], expected)

    def test_bad_rows_do_not_block_other_jobs_or_idle_deletion(self):
        self.m.getJobs.return_value = [job(), 'PENDING;bad;row', job(queue='missing'),
                                       job(job_id='bad'), job().replace(';2;', ';bad;'),
                                       job(job_id='6')]
        create, delete = self.m.getstatus_slurm()[:2]
        self.assertEqual([row[3] for row in create], ['5', '6'])
        self.assertEqual(delete, [[NAME, [NODE]]])

    def test_failed_job_listing_does_not_disable_independent_delete_checks(self):
        self.m.getJobs.side_effect = self.m.SafetyCheckError('timeout')
        self.assertEqual(self.m.getstatus_slurm()[:2], ([], [[NAME, [NODE]]]))

    def test_permanent_unknown_mixed_or_inconsistent_members_are_protected(self):
        for value in (True, None, 'false'):
            self.instance['permanent'] = value
            self.assertEqual(self.m.getstatus_slurm()[1], [])
        self.instance['permanent'] = False
        self.m.getNodeDetails.return_value = 'VM,other batch-q'
        self.assertEqual(self.m.getstatus_slurm()[1], [])
        self.m.getClusters.return_value = [NODE, 'node2']
        self.m.getNodeDetails.side_effect = ['VM,standard batch-q', 'VM,other batch-q']
        self.assertEqual(self.m.getstatus_slurm()[1], [])
        self.assertFalse(self.m.managedDynamicCluster(self.m.config, 'batch-q-1-other', 'batch-q', 'standard'))

    def test_permanent_cannot_masquerade_as_another_valid_dynamic_type(self):
        self.m.config[0]['instance_types'].append(dict(self.instance, name='fixed',
                                                       instance_keyword='always', permanent=True))
        self.m.getClusterName.return_value = 'batch-q-1-always'
        self.assertEqual(self.m.getstatus_slurm()[1], [])

    def test_options_and_topology_must_match(self):
        self.m.getTopology = mock.Mock(return_value=[NODE, 'new-node'])
        self.assertFalse(self.m.deleteClusterSafely(NAME, [NODE]))
        self.m.runSlurm.assert_not_called()
        options = self.cluster / 'cluster_options'
        options.write_text('standard wrong')
        self.assertEqual(self.m.getstatus_slurm()[1], [])
        options.unlink()
        self.assertEqual(self.m.getstatus_slurm()[1], [])

    def test_exited_owner_and_live_owner(self):
        guard = types.SimpleNamespace(scheduler_creation_requests=lambda rows: rows)
        self.m.getQueueConf = mock.Mock(return_value=self.m.config)
        self.m.getJobs.return_value = [job()]
        self.m.getClusters.return_value = []
        self.m.autoscaling = 'true'
        self.m.time = mock.Mock()
        self.m.subprocess = mock.Mock()
        main = compile(MAIN, str(SCRIPT), 'exec')
        with mock.patch.dict(sys.modules, autoscaling_guard=guard), \
             mock.patch.object(sys, 'path', [str(ROOT / 'bin')] + sys.path), \
             mock.patch.object(sys, 'argv', [str(self.root / 'crontab' / 'scheduler')]), \
             contextlib.redirect_stdout(io.StringIO()):
            with open(self.m.lockfile, 'w') as owner:
                self.m.fcntl.flock(owner, self.m.fcntl.LOCK_EX)
                with self.assertRaises(SystemExit):
                    exec(main, self.m.__dict__)
                self.m.getJobs.assert_not_called()
            subprocess.run([sys.executable, '-c',
                            'import os,fcntl,sys; f=open(sys.argv[1],"a+"); '
                            'fcntl.flock(f,fcntl.LOCK_EX); os._exit(0)', self.m.lockfile], check=True)
            exec(main, self.m.__dict__)
            self.m.subprocess.Popen.assert_called_once()
            self.assertEqual(self.m.subprocess.Popen.call_args.args[0][-2], '5')

    def inventory(self):
        (self.cluster / 'inventory').write_text(
            '[compute_to_add]\n[compute_configured]\n'
            'alias ansible_host=10.0.0.5 oci_instance_id=ocid1.instance.region.id\n'
            '[all:vars]\nprivate_subnet=10.0.0.0/24\nqueue=batch-q\n'
            'instance_type=standard\ncluster_name = ' + NAME + '\nslurm = true\n')

    def fence(self, retry=False, count=1):
        self.inventory()
        with mock.patch.object(sys, 'path', [str(ROOT / 'bin')] + sys.path), \
             contextlib.chdir(self.cluster):
            self.m.fenceFailedBuild(NAME, count, self.m.config, retry=retry)

    def test_failed_creation_busy_unknown_and_partial_inventory(self):
        for state in ('ALLOCATED', 'COMPLETING', 'MIXED', 'POWERING_UP'):
            self.m.getNodeSnapshot.return_value = snapshot(state)
            with self.assertRaises(self.m.SafetyCheckError):
                self.fence()
        with self.assertRaises(self.m.SafetyCheckError):
            self.fence(count=2)
        self.m.getNodeSnapshot.side_effect = self.m.SafetyCheckError('timeout')
        with self.assertRaises(self.m.SafetyCheckError):
            self.fence()
        self.m.runSlurm.assert_not_called()

    def test_failed_creation_suspended_and_late_job_undo_own_drain(self):
        self.m.ensureNoJobs.side_effect = self.m.SafetyCheckError('SUSPENDED')
        with self.assertRaises(self.m.SafetyCheckError):
            self.fence()
        self.m.runSlurm.assert_not_called()
        self.m.ensureNoJobs.side_effect = [None, self.m.SafetyCheckError('late job')]
        drained = snapshot('IDLE+DRAIN', 'autoscale-delete-test')
        self.m.getNodeSnapshot.side_effect = [snapshot(), drained, drained]
        with mock.patch.object(self.m.uuid, 'uuid4', return_value=types.SimpleNamespace(hex='test')):
            with self.assertRaises(self.m.SafetyCheckError):
                self.fence()
        self.assertEqual([c.args[0][3] for c in self.m.runSlurm.call_args_list],
                         ['State=DRAIN', 'State=UNDRAIN'])

    def test_failed_creation_idle_uses_two_checks_even_before_idle_timeout(self):
        self.m.getNodeSnapshot.side_effect = [snapshot(), snapshot('IDLE+DRAIN')]
        self.m.idle_time = 10**12
        self.fence()
        self.assertEqual(self.m.ensureNoJobs.call_args_list, [mock.call([NODE]), mock.call([NODE])])
        self.assertEqual(self.m.runSlurm.call_args.args[0][3], 'State=DRAIN')

    def test_unregistered_nodes_allow_ad_retry_but_registration_stops_it(self):
        self.m.getNodeSnapshot.return_value = snapshot('FUTURE')
        self.fence(retry=True)
        self.fence()
        self.m.getNodeSnapshot.return_value = snapshot()
        with self.assertRaises(self.m.SafetyCheckError):
            self.fence(retry=True)
        self.m.getNodeSnapshot.side_effect = [snapshot('FUTURE'), snapshot()]
        with self.assertRaises(self.m.SafetyCheckError):
            self.fence()
        self.m.runSlurm.assert_not_called()

    def test_shell_gate_blocks_cleanup_before_marker_and_terraform(self):
        self.inventory()
        shell = (ROOT / 'bin/delete_cluster.sh').read_text()
        gate = shell[shell.index('  # Before inventory'):shell.index('  flock -u 9', shell.index('  # Before inventory'))]
        harness = 'python3() { echo "$@" >&2; return 1; }\n' + gate
        marker = self.cluster / 'currently_destroying'
        for auto, inventory in ((True, True), (False, True), (True, False)):
            if not inventory:
                (self.cluster / 'inventory').unlink()
            env = dict(os.environ, OCI_HPC_FAILED_BUILD_COUNT='1' if auto else '')
            result = subprocess.run(['bash', '-c', harness, 'test', NAME, 'FORCE'],
                                    env=env, cwd=self.cluster, capture_output=True, text=True)
            if auto and inventory:
                self.assertIn('--fence-failed-build', result.stderr)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(marker.exists())
            else:
                self.assertEqual(result.returncode, 0)
                self.assertTrue(marker.exists())
                marker.unlink()
        self.assertIn('OCI_HPC_FAILED_BUILD_COUNT="$1"', (ROOT / 'bin/create_cluster.sh').read_text())

    def test_shell_and_python_gate_with_actual_inventory_and_slurm_output(self):
        self.inventory()
        cron = self.root / 'crontab'
        cron.mkdir()
        queues = self.root / 'queues.conf'
        queues.write_text(self.m.yaml.safe_dump({'queues': self.m.config}))
        (cron / SCRIPT.name).write_text(SCRIPT.read_text()
            .replace('/opt/oci-hpc/conf/queues.conf', str(queues))
            .replace('/opt/oci-hpc/bin', str(ROOT / 'bin')))
        for name, body in {
            'scontrol': """case "$*" in
                *'show topology'*) echo 'SwitchName=batch-q-1-cpu-x Nodes=batch-q-cpu-x-node-6' ;;
                *'show hostnames'*) echo batch-q-cpu-x-node-6 ;;
                *'show node '*) echo "NodeName=batch-q-cpu-x-node-6 State=$FAKE_STATE CPUAlloc=0" ;;
                *) exit 2 ;;
            esac""",
            'squeue': 'echo "$FAKE_JOB"',
        }.items():
            cmd = self.root / name
            cmd.write_text('#!/bin/bash\n' + body + '\n')
            cmd.chmod(0o700)
        shell = (ROOT / 'bin/delete_cluster.sh').read_text()
        gate = shell[shell.index('  # Before inventory'):shell.index('  flock -u 9', shell.index('  # Before inventory'))]
        for state, job_line, ok in [('FUTURE', '', True), ('IDLE+DRAIN', '', True),
                                    ('ALLOCATED', '', False), ('IDLE+DRAIN', '42|SUSPENDED|n1', False)]:
            env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                       autoscaling_folder=str(self.root), OCI_HPC_FAILED_BUILD_COUNT='1',
                       FAKE_STATE=state, FAKE_JOB=job_line)
            result = subprocess.run(['bash', '-c', gate, 'test', NAME, 'FORCE'],
                                    env=env, cwd=self.cluster, capture_output=True, text=True)
            self.assertEqual(result.returncode == 0, ok, result.stderr)
            marker = self.cluster / 'currently_destroying'
            self.assertEqual(marker.exists(), ok)
            if ok:
                marker.unlink()

    def test_job_query_and_timeout(self):
        module = types.ModuleType('scheduler_query')
        exec(compile(DEFS, str(SCRIPT), 'exec'), module.__dict__)
        with mock.patch.object(module.subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, job() + '\n', '')
            self.assertEqual(self.requests(*module.getJobs())[0][3], '5')
            args = run.call_args.args[0]
            self.assertIn('--format=%T;%i;%f;%D;%P;%u;%E;%r', args)
            self.assertIn('--array', args)
            self.assertEqual(run.call_args.kwargs['timeout'], 20)
            run.side_effect = subprocess.TimeoutExpired('squeue', 20)
            with self.assertRaises(module.SafetyCheckError):
                module.getJobs()
