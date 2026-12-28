"""Offline end-to-end scheduler gates. No OCI, Slurm or Terraform commands."""
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import autoscaling_recovery as recovery
import autoscaling_pool_check as pool
import autoscaling_failure_notify as notify
import autoscaling_instance_monitor as monitor

NAME = 'batch-q-1-cpu-x'
NODE = 'batch-q-cpu-x-node-6'
OLD = 'ocid1.instance.region.old'
NEW = 'ocid1.instance.region.new'
POOL = 'ocid1.instancepool.region.test'
GEN = 'a' * 32
SCRIPT = ROOT / 'autoscaling/crontab/autoscale_slurm_disable-resize.sh'


class Replacement(unittest.TestCase):
    def patch(self, obj, name, **kwargs):
        p = mock.patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve() / NAME
        self.folder.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(str(self.folder))
        self.addCleanup(setattr, sys, 'path', sys.path[:])
        self.m = m = types.ModuleType('scheduler')
        exec(compile(SCRIPT.read_text().split('\nautoscaling = getAutoscaling()')[0], str(SCRIPT), 'exec'), m.__dict__)
        m.clusters_path = str(self.folder.parent)
        m.subprocess = mock.Mock()
        m.getTopology = mock.Mock(return_value=[NODE])
        m.getNodeSnapshot = mock.Mock(return_value=dict(State='IDLE+DRAIN', CPUAlloc='0', Reason='admin'))
        m.runSlurm = mock.Mock(return_value='')
        m.waitForDeleteAcceptance = mock.Mock()
        self.config = [dict(name='batch-q', instance_types=[dict(
            name='standard', instance_keyword='cpu-x', permanent=False)])]
        self.patch(notify, 'DEFAULT_CONFIG', new=Path('alerts.json'))
        self.patch(pool, 'DEFAULT_CONFIG', new=Path('alerts.json'))
        self.clock = self.patch(recovery.time, 'time', return_value=1000)
        Path(recovery.LOCK).touch()
        Path('cluster_options').write_text('standard batch-q')
        Path('.pool-generation').write_text(GEN)
        Path('.pool-started').write_text('100')
        Path('.pool-ready').write_text('1 standard batch-q')
        Path('.pool-job').write_text('12')
        Path('cluster_id').write_text(NAME + '_202612231020')
        Path('variables.tf').write_text('\n'.join('variable "%s" { default="%s" }' % item for item in
            [('cluster_name', NAME), ('region', 'r'), ('targetCompartment', 'comp'),
             ('slurm_notification_deployment_id', 'deploy')]))
        Path('inventory').write_text('[compute_to_add]\n[compute_configured]\na ansible_host=10.0.0.5 '
            'oci_instance_id=' + OLD + '\n[all:vars]\nprivate_subnet=10.0.0.0/24\nqueue=batch-q\n'
            'instance_type=standard\ncluster_name=' + NAME + '\nslurm = true\n')
        self.state = dict(lineage='test', resources=[
            dict(mode='managed', type='oci_core_instance_pool',
                 instances=[dict(attributes=dict(display_name=NAME, id=POOL))]),
            dict(mode='data', type='oci_core_instance', name='instance_pool_instances',
                 instances=[dict(attributes=dict(id=OLD, private_ip='10.0.0.5'))])])
        Path('terraform.tfstate').write_text(json.dumps(self.state))
        self.info = {'id': POOL, 'display-name': NAME, 'size': 1, 'compartment-id': 'comp',
                     'lifecycle-state': 'RUNNING', 'freeform-tags': {pool.OWNER: 'deploy',
                     pool.GENERATION: GEN, 'parent_cluster': NAME}}
        self.members = [{'id': NEW}]
        self.api = self.patch(pool, 'oci_json', side_effect=self.api_call)

    def api_call(self, config, *args):
        self.assertEqual(args[:2], ('compute-management', 'instance-pool'))
        self.assertIn(POOL, args)
        if args[2] == 'get':
            return self.info
        self.assertEqual(args[2], 'list-instances')
        self.assertIn('--all', args)
        return self.members

    def scan(self):
        return self.m.inspectPools(self.config)

    def gate(self, action):
        return self.m.checkRecovery(action, NAME, NODE, self.config)

    def confirm(self):
        self.assertEqual(self.scan(), ({NAME}, [], {'12'}))
        self.clock.return_value += 60
        self.assertEqual(self.scan(), ({NAME}, [[NAME, [NODE], True]], {'12'}))

    def begin(self):
        self.confirm()
        self.gate('--begin-delete')
        self.assertEqual(self.gate('--pool-cleanup'), 'CONTROLLER_ONLY')

    def test_normal_and_same_ocid_stop(self):
        self.members = [{'id': OLD, 'state': 'STOPPED'}]
        for state in ['RUNNING', 'STOPPED']:
            self.info['lifecycle-state'] = state
            self.assertEqual(self.scan(), (set(), [], set()))
        self.m.runSlurm.assert_not_called()

    def test_one_sample_does_not_authorize_or_overwrite_admin_drain(self):
        self.scan()
        self.assertFalse(self.scan()[1])
        self.m.runSlurm.assert_not_called()
        with self.assertRaises(ValueError):
            self.gate('--begin-delete')

    def test_replacement_detection_does_not_depend_on_ip(self):
        for address in ['10.0.0.5', '10.0.0.9']:
            self.members[0]['private-ip'] = address
            self.confirm()
            Path(recovery.REPLACEMENT).unlink()

    def test_protect_busy_and_suspended_jobs(self):
        self.m.getNodeSnapshot.return_value.update(State='ALLOCATED', CPUAlloc='1')
        self.confirm()
        self.assertIn('State=DRAIN', self.m.runSlurm.call_args[0][0])
        self.assertFalse(self.m.deleteClusterSafely(NAME, [NODE], True))
        self.m.getNodeSnapshot.return_value.update(State='IDLE+DRAIN', CPUAlloc='0')
        self.m.runSlurm.return_value = '22|SUSPENDED|' + NODE
        self.assertFalse(self.m.deleteClusterSafely(NAME, [NODE], True))
        self.m.subprocess.Popen.assert_not_called()

    def test_api_incomplete_or_wrong_owner(self):
        for data in [None, [], [{'id': OLD}, {'id': NEW}]]:
            self.members = data
            self.assertEqual(self.scan(), ({NAME}, [], {'12'}))
        self.members = [{'id': NEW}]
        self.info['freeform-tags'][pool.OWNER] = 'other'
        self.assertEqual(self.scan(), ({NAME}, [], {'12'}))
        self.assertFalse(Path(recovery.REPLACEMENT).exists())
        self.m.runSlurm.assert_not_called()

    def test_foreign_topology_untouched(self):
        self.m.getTopology.return_value = ['another-node']
        self.scan()
        self.m.runSlurm.assert_not_called()

    def test_bad_inventory(self):
        p = Path('inventory')
        p.write_text(p.read_text().replace(OLD, NEW))
        self.assertEqual(self.scan(), ({NAME}, [], {'12'}))
        self.api.assert_not_called()

    def test_build_in_progress(self):
        Path('currently_building').touch()
        self.scan()
        self.api.assert_not_called()

    def test_changed_again_or_reverted(self):
        self.confirm()
        self.members = [{'id': 'ocid1.instance.region.third'}]
        self.assertFalse(self.scan()[1])
        self.members = [{'id': OLD}]
        self.assertEqual(self.scan(), ({NAME}, [], {'12'}))

    def test_notification_once(self):
        Path('alerts.json').write_text(json.dumps(dict(enabled=True, topic_id='topic', spool='out')))
        self.confirm()
        message = next(Path('out').glob('*.json'))
        self.assertIn(NEW, json.loads(message.read_text())['body'])
        message.unlink()
        self.scan()
        self.assertFalse(list(Path('out').glob('*.json')))

    def test_monitor_does_not_accept_old_alias(self):
        item = dict(id=NEW, cluster=NAME, region='r', aliases={'10.0.0.5'},
                    **{'freeform-tags': {'oci:compute:instancepool': POOL}, 'lifecycle-state':'RUNNING'})
        local = {NAME:dict(generation=GEN, members={OLD:['10.0.0.5']}, markers={})}
        node = dict(NodeName=NODE, NodeAddr='10.0.0.5', State='ALLOCATED', CPUAlloc='1')
        findings = monitor.findings([item], local, self.config, [node], set(), 10, {})
        self.assertEqual(findings[NEW + ':POOL_MEMBERSHIP_MISMATCH']['reason'], 'POOL_MEMBERSHIP_MISMATCH')

    def returned(self, jobs='', switch='inactive-batch-q-cpu-x'):
        # results10 R03: after returning to inactive, --nodes exits 1.
        self.m.getNodeSnapshot.return_value.update(State='FUTURE', CPUAlloc='0')
        def slurm(args):
            if args[0] == 'squeue':
                if any(arg.startswith('--nodes') for arg in args):
                    raise self.m.SafetyCheckError('Invalid node name ' + NODE)
                self.assertIn('--states=all', args)
                self.assertIn('--all', args)
                return jobs
            if 'topology' in args:
                return 'SwitchName={} Nodes={}'.format(switch, NODE)
            if 'hostnames' in args:
                if args[-1] == 'batch-q-cpu-x-node-[5-6]':
                    return 'batch-q-cpu-x-node-5\n' + NODE
                if args[-1] == 'broken':
                    return ''
                return args[-1]
            raise AssertionError(args)
        self.m.runSlurm.side_effect = slurm

    def test_normal_future_after_ansible_and_retry(self):
        self.members = [{'id': OLD}]
        self.m.getNodeSnapshot.return_value['LastBusyTime'] = '2020-01-01T00:00:00'
        self.gate('--begin-delete')
        self.returned('13|COMPLETED|' + NODE + '\n14|RUNNING|' + NODE + '0\n15|PENDING|')
        self.gate('--finish-slurm')
        self.gate('--before-destroy')
        self.gate('--before-destroy')
        self.assertTrue(json.loads(Path(recovery.JOURNAL).read_text())['membership']['destroy_started'])

    def test_future_allocated_even_if_compressed(self):
        self.begin()
        for state in ('RUNNING', 'COMPLETING', 'SUSPENDED', 'CONFIGURING'):
            self.returned('13|' + state + '|batch-q-cpu-x-node-[5-6]')
            with self.assertRaisesRegex(self.m.SafetyCheckError, 'Job 13'):
                self.gate('--before-destroy')
        self.assertNotIn('destroy_started', json.loads(Path(recovery.JOURNAL).read_text())['membership'])

    def test_future_unknown_queue_or_topology_blocks(self):
        self.begin()
        for jobs in ('bad row', '13|RUNNING|', '13|RUNNING|broken', '13|RUNNING|??'):
            self.returned(jobs)
            with self.assertRaises(self.m.SafetyCheckError):
                self.gate('--before-destroy')
        for switch in (NAME, 'wrong'):
            self.returned(switch=switch)
            with self.assertRaises(self.m.SafetyCheckError):
                self.gate('--before-destroy')
        self.m.runSlurm.side_effect = self.m.SafetyCheckError('squeue failed')
        with self.assertRaisesRegex(self.m.SafetyCheckError, 'squeue failed'):
            self.gate('--before-destroy')

    def test_future_cpu_alloc_blocks(self):
        self.begin()
        self.returned()
        self.m.getNodeSnapshot.return_value.update(CPUAlloc='1')
        with self.assertRaisesRegex(self.m.SafetyCheckError, 'Node reused'):
            self.gate('--before-destroy')

    def test_cleanup_and_final_gate(self):
        self.begin()
        self.returned()
        self.gate('--before-destroy')
        self.gate('--before-destroy')
        self.members = [{'id': 'ocid1.instance.region.third'}]
        for action in ('--pool-cleanup', '--finish-slurm', '--before-destroy'):
            with self.assertRaises(ValueError):
                self.gate(action)

    def test_reuse_before_destroy(self):
        self.begin()
        self.returned()
        self.m.getNodeSnapshot.return_value.update(State='IDLE+DRAIN')
        with self.assertRaises(self.m.SafetyCheckError):
            self.gate('--before-destroy')

    def test_retry_rechecks_oci(self):
        self.begin()
        record = json.loads(Path(recovery.JOURNAL).read_text())
        self.clock.return_value += 400
        self.members = None
        with self.assertRaises(ValueError):
            self.m.checkRecovery('--resume-delete', NAME, record['token'], self.config)

    def test_normal_ssh_requires_original_primary_ip(self):
        self.members = [{'id': OLD}]
        self.m.getNodeSnapshot.return_value['LastBusyTime'] = '2020-01-01T00:00:00'
        self.gate('--begin-delete')
        def lookup(config, *args):
            if args[:3] == ('compute', 'instance', 'list-vnics'):
                self.assertIn(OLD, args)
                return [{'private-ip': self.ip, 'is-primary': True}]
            return self.api_call(config, *args)
        self.api.side_effect = lookup
        self.ip = '10.0.0.8'
        with self.assertRaises(ValueError):
            self.gate('--pool-cleanup')
        self.ip = '10.0.0.5'
        self.assertIsNone(self.gate('--pool-cleanup'))

    def test_mixed_pool_drains_without_deleting_then_recovers(self):
        other = 'batch-q-cpu-x-node-7'
        oid = 'ocid1.instance.region.other'
        inv = Path('inventory')
        inv.write_text(inv.read_text().replace('[all:vars]', 'b ansible_host=10.0.0.6 oci_instance_id=' + oid + '\n[all:vars]'))
        self.state['resources'][1]['instances'].append(dict(attributes=dict(id=oid, private_ip='10.0.0.6')))
        Path('terraform.tfstate').write_text(json.dumps(self.state))
        self.info['size'] = 2
        self.members.append(dict(id=oid))
        self.m.getTopology.return_value = [NODE, other]
        nodes = {NODE: dict(State='DOWN+DRAIN', CPUAlloc='0', Reason='admin'),
                 other: dict(State='MIXED+DRAIN', CPUAlloc='1', Reason='admin')}
        self.m.getNodeSnapshot.side_effect = lambda node, **kw: nodes[node]
        self.scan()
        self.clock.return_value += 60
        request = self.scan()[1][0]
        self.assertFalse(self.m.deleteClusterSafely(*request))
        self.m.subprocess.Popen.assert_not_called()
        nodes[other].update(State='IDLE+DRAIN', CPUAlloc='0')
        self.assertTrue(self.m.deleteClusterSafely(*request))
        self.m.subprocess.Popen.assert_called_once()

    def test_replacement_controller_fallback_and_inactive(self):
        self.begin()
        self.m.getNodeSnapshot.return_value.update(State='DOWN+DRAIN+NOT_RESPONDING')
        self.switch = NAME
        def slurm(args):
            if 'topology' in args:
                return 'SwitchName={} Nodes={}'.format(self.switch, NODE)
            if 'hostnames' in args:
                return NODE
            if 'update' in args:
                self.assertIn('State=FUTURE', args)
                self.m.getNodeSnapshot.return_value.update(State='FUTURE')
            if 'reconfigure' in args:
                self.switch = 'inactive-batch-q-cpu-x'
            return ''
        self.m.runSlurm.side_effect = slurm
        self.gate('--finish-slurm')
        self.assertEqual(self.m.subprocess.run.call_args[0][0][:5], ['ansible-playbook', '-i', 'localhost,', '-c', 'local'])
        self.gate('--before-destroy')

    def test_api_failure_notification_throttled(self):
        Path('alerts.json').write_text(json.dumps(dict(enabled=True, topic_id='topic', spool='out')))
        self.members = None
        self.scan()
        message = next(Path('out').glob('*.json'))
        self.assertIn('POOL_MEMBERSHIP_UNVERIFIED', message.read_text())
        message.unlink()
        self.scan()
        self.assertFalse(list(Path('out').glob('*.json')))

    def test_bash_limits_controller_before_destroy(self):
        src = (ROOT / 'bin/delete_cluster.sh').read_text()
        self.assertLess(src.index('pool_gate --pool-cleanup'), src.index('$folder/cleanup.sh'))
        self.assertIn('--limit controller', src)
        self.assertEqual(src.count('pool_gate --before-destroy'), src.count('terraform destroy -auto-approve'))


if __name__ == '__main__':
    unittest.main()
