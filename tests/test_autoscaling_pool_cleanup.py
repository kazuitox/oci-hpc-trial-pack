"""Pool cleanup regressions. No external services."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import autoscaling_pool_check as check
import autoscaling_instance_monitor as monitor
import autoscaling_failure_notify as notify


class PoolCleanup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / 'autoscaling/clusters/compute-1-hpc'
        self.folder.mkdir(parents=True)
        self.generation = 'a' * 32
        (self.folder / '.pool-generation').write_text(self.generation)
        (self.folder / 'cluster_id').write_text('compute-1-hpc_202612241025')
        values = dict(region='r', targetCompartment='c', slurm_notification_deployment_id='deployment',
                      cluster_name=self.folder.name)
        (self.folder / 'variables.tf').write_text(''.join(
            'variable "' + k + '" {default = "' + v + '"}\n' for k, v in values.items()))
        self.tags = {check.OWNER: 'deployment', check.GENERATION: self.generation,
                     'parent_cluster': self.folder.name}
        self.pool = {'id': 'pool', 'display-name': self.folder.name, 'freeform-tags': self.tags,
                     'lifecycle-state': 'RUNNING', 'instance-configuration-id': 'config'}
        self.configuration = {'id': 'config', 'display-name': self.folder.name, 'freeform-tags': self.tags}
        self.config = check.settings(self.folder)

    def test_cli_list_responses_and_arguments(self):
        (self.folder / '.autoscale-delete.json').write_text(json.dumps(
            {'resources': ['oci_core_instance_configuration:tracked-config']}))
        empty = subprocess.CompletedProcess('oci', 0, '', '')
        empty_json = subprocess.CompletedProcess('oci', 0, '{"data":[]}', '')
        tracked = subprocess.CompletedProcess('oci', 0, '{"data":[{"id":"tracked-config"}]}', '')
        for name, pool, configuration, expected in (
            ('silent lists', empty, empty, []),
            ('silent configuration list', empty_json, empty, []),
            ('JSON empty lists', empty_json, empty_json, []),
            ('tracked configuration', empty_json, tracked, ['tracked-config']),
        ):
            with self.subTest(name=name), mock.patch.object(notify.subprocess, 'run',
                                                            side_effect=[pool, configuration]) as cli:
                self.assertEqual(check.remaining(self.folder, self.config), expected)
                self.assertEqual(cli.call_count, 2)
                for kind, invocation in zip(('instance-pool', 'instance-configuration'), cli.call_args_list):
                    args, kwargs = invocation
                    command = args[0]
                    self.assertEqual(command[1:7], ['compute-management', kind, 'list',
                                                    '--compartment-id', 'c', '--all'])
                    output = command.index('--output')
                    self.assertEqual(command[output:output + 4], ['--output', 'json', '--query', '@'])
                    self.assertTrue(kwargs['check'])

    def test_cli_list_errors_defer_verification(self):
        empty_json = subprocess.CompletedProcess('oci', 0, '{"data":[]}', '')
        for name, failure in (
            ('stderr only', subprocess.CompletedProcess('oci', 0, '', 'warning')),
            ('invalid JSON', subprocess.CompletedProcess('oci', 0, 'invalid', '')),
            ('missing data', subprocess.CompletedProcess('oci', 0, '{}', '')),
            ('null data', subprocess.CompletedProcess('oci', 0, '{"data":null}', '')),
            ('nonzero exit', subprocess.CalledProcessError(1, 'oci', output='', stderr='')),
            ('timeout', subprocess.TimeoutExpired('oci', 20, output='', stderr='')),
        ):
            for kind, responses in (
                ('instance-pool', [failure]),
                ('instance-configuration', [empty_json, failure]),
            ):
                with self.subTest(name=name, kind=kind), \
                        mock.patch.object(notify.subprocess, 'run', side_effect=responses) as cli, \
                        mock.patch.object(check, 'DEFAULT_CONFIG', self.root / 'disabled'), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(check.main(self.folder, 'verify'), 1)
                    self.assertEqual(cli.call_count, len(responses))
                    self.assertEqual((self.folder / '.cleanup-failure').read_text(),
                                     'OCI verification failed: Cannot verify ' + kind + '\n')

    def test_untracked_pool_configuration_and_denied_lookup(self):
        for rows in (([self.pool], []), ([], [self.configuration]), (None,), ([], None),
                     ([{'id': 'ambiguous', 'display-name': self.folder.name}], [])):
            with self.subTest(rows=rows), mock.patch.object(check, 'oci_json', side_effect=rows), \
                    mock.patch.object(check, 'DEFAULT_CONFIG', self.root / 'disabled'):
                self.assertEqual(check.main(self.folder, 'verify'), 1)
                self.assertTrue((self.folder / '.cleanup-failure').is_file())

    def test_foreign_and_terminated_ignored_but_tracked_id_wins(self):
        foreign = dict(self.pool, **{'freeform-tags': {check.OWNER: 'other'}})
        old = dict(self.pool, **{'freeform-tags': {check.GENERATION: 'b' * 32}})
        gone = dict(self.pool, **{'lifecycle-state': 'TERMINATED'})
        with mock.patch.object(check, 'oci_json', side_effect=[[foreign, old, gone], []]):
            self.assertEqual(check.remaining(self.folder, self.config), [])
        (self.folder / '.autoscale-delete.json').write_text('{"resources":["oci_core_instance_pool:pool"]}')
        with mock.patch.object(check, 'oci_json', side_effect=[[foreign], []]):
            self.assertEqual(check.remaining(self.folder, self.config), ['pool'])

    def test_same_name_configurations_predating_start_do_not_block_cleanup(self):
        old = [{'id': str(i), 'display-name': self.folder.name,
                'time-created': '2026-10-10T13:40:09.028000+00:00'} for i in range(8)]
        current = dict(old[0], id='new', **{'time-created': '2026-12-25T08:33:09Z'})
        for legacy in (False, True):
            if legacy:
                (self.folder / '.pool-generation').unlink()
            config = check.settings(self.folder)
            with mock.patch.object(check, 'oci_json', side_effect=[[], old, [], old + [current]]):
                self.assertEqual(check.remaining(self.folder, config), [])
                self.assertEqual(check.remaining(self.folder, config), ['new'])

    def test_noop_destroy_retains_evidence_and_queues_separate_alert(self):
        tools = self.root / 'bin'
        tools.mkdir()
        (self.root / 'logs').mkdir()
        conf = self.root / 'conf'
        conf.mkdir()
        spool = self.root / 'spool'
        (conf / 'autoscaling_failure_notification.json').write_text(json.dumps(
            dict(enabled=True, topic_id='test', spool=str(spool))))
        for name in ('delete_cluster.sh', 'autoscaling_pool_check.py', 'autoscaling_failure_notify.py'):
            source = (ROOT / 'bin' / name).read_text().replace('/opt/oci-hpc/', str(self.root) + '/')
            (tools / name).write_text(source.replace('if [ $EUID -eq 0 ]', 'if false'))
        for name in ('terraform', 'flock', 'scontrol', 'oci'):
            binary = tools / name
            body = 'exit 0'
            if name == 'oci':
                body = """if [[ "$2" == instance-pool ]]; then
                    echo '{"data":[{"id":"untracked","display-name":"compute-1-hpc"}]}'
                else echo '{"data":[]}'; fi"""
            binary.write_text('#!/bin/bash\n' + body + '\n')
            binary.chmod(0o700)
        for state in (None, '{"lineage":"test","resources":[]}'):
            if state:
                (self.folder / 'terraform.tfstate').write_text(state)
            result = subprocess.run(['bash', str(tools / 'delete_cluster.sh'), self.folder.name, 'FORCE'],
                                    cwd=self.root, env=dict(os.environ, PATH=str(tools)+':'+os.environ['PATH'],
                                    OCI_HPC_FAILED_BUILD_COUNT='1'), capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn('Successfully deleted', result.stdout)
            self.assertIn('untracked', (self.folder / '.cleanup-failure').read_text())
            message = json.loads((spool / ('cleanup-' + self.generation + '.json')).read_text())
            self.assertIn('untracked', message['body'])

    def test_monitor_discovers_empty_pool_and_standalone_configuration(self):
        self.config.update(clusters_path=str(self.folder.parent), queues_conf=str(self.root / 'queues'),
                           delete_timeout_seconds=3600, build_timeout_seconds=10800)
        Path(self.config['queues_conf']).write_text('queues: [{name: compute, instance_types: []}]')
        def lookup(config, region, args):
            return {'instance-pool': [self.pool], 'instance-configuration': [self.configuration],
                    'instance': []}[args[1]]
        with mock.patch.object(monitor, 'oci', side_effect=lookup), \
                mock.patch.object(monitor, 'slurm_snapshot', return_value=([], set())):
            snapshot = monitor.collect(self.config)
        current = monitor.findings(*snapshot, now=100, config=self.config)
        self.assertEqual(list(current), ['pool:EMPTY_POOL_RETAINED'])
        resources = self.config['_pool_resources']
        local = snapshot[1]
        local[self.folder.name]['markers']['currently_destroying'] = 80
        self.assertFalse(monitor.pool_findings(resources, [], local, self.config, 100))
        local[self.folder.name]['generation'] = 'other'
        result = monitor.pool_findings(resources[1:], [], local, self.config, 100)
        self.assertIn('config:CONFIGURATION_RETAINED', result)
        instance = {'freeform-tags': {'oci:compute:instancepool': 'pool'}}
        self.assertFalse(monitor.pool_findings(resources, [instance], local, self.config, 100))
