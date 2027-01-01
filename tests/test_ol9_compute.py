"""Offline checks for the OL8 and OL9 Controller and Compute combinations."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / 'playbooks/roles/slurm'
TASKS = ROLE / 'tasks'
TF = os.environ.get('TERRAFORM_BINARY') or shutil.which('terraform')
PLAY = os.environ.get('ANSIBLE_PLAYBOOK_BINARY') or shutil.which('ansible-playbook')


class ImageSelection(unittest.TestCase):
    def test_simple_choices_and_par(self):
        fields = yaml.safe_load((ROOT / 'schema.yaml').read_text())['variables']
        self.assertEqual(fields['cluster_os']['default'], 'Oracle Linux 8')
        self.assertEqual(set(fields['cluster_os']['enum']),
                         {'Oracle Linux 8', 'Oracle Linux 9', 'Ubuntu 24.04'})
        choices = fields['use_preinstalled_compute_image']['visible']['and'][1]['or']
        self.assertEqual({v['eq'][1] for v in choices}, {'Oracle Linux 8', 'Oracle Linux 9'})
        par = fields['slurm_ol9_rpm_par_url']
        self.assertTrue(par['sensitive'])
        self.assertFalse(par['visible'])
        self.assertFalse(par['required'])
        variables = (ROOT / 'variables.tf').read_text()
        self.assertRegex(variables, r'variable "slurm_ol9_rpm_par_url" [^}]*sensitive\s*=\s*true')
        self.assertTrue(yaml.safe_load((TASKS / 'download_el9.yml').read_text())[1]['block'][0]['no_log'])

    def test_autoscaling_queue_uses_resolved_image_on_both_controllers(self):
        for filename in ('controller.tf', 'slurm_ha.tf'):
            with self.subTest(filename=filename):
                source = (ROOT / filename).read_text()
                cluster = source.split('resource "null_resource" "cluster', 1)[1]
                triggers = cluster.split('triggers = ', 1)[1].split('provisioner ', 1)[0]
                self.assertRegex(triggers, r'ol9_compute_image\s*=\s*local.compute_node_image_ocid')
                queue = cluster.split('/queues.conf", {', 1)[1].split('})', 1)[0]
                self.assertRegex(queue, r'(?m)^\s*image\s*=\s*local.compute_node_image_ocid,$')
                self.assertIn('use_marketplace_image = local.effective_use_marketplace_image', queue)

    @unittest.skipUnless(TF, 'Terraform console required')
    def test_image_matrix(self):
        # Evaluate the production locals. Only external OCI lookups are fixtures.
        source = (ROOT / 'locals.tf').read_text()
        hcl = source[:source.index('  # Only features managing home-region')]
        for key in ('image_ocid', 'controller_image', 'compute_node_image_ocid',
                    'instance_pool_image', 'cluster_network_image'):
            hcl += re.search(r'^  ' + key + r'\s*=.*(?:\n    .*|\n  \))*', source, re.M).group() + '\n'
        hcl += '''
  imported_compute_image_ocid = "imported"
  custom_controller_image_ocid = "custom-controller"
  is_gpu_compute_shape = false
}
'''
        hcl = hcl.replace('oci_core_image.compute_node_gpgpu_custom_image[0].id', '"gpu"')
        for prefix, value in [('controller_', 'controller8'), ('', 'market8')]:
            hcl = hcl.replace('oci_core_app_catalog_subscription.' + prefix +
                              'mp_image_subscription[0].listing_resource_id', json.dumps(value))
        listing = (ROOT / 'marketplace.tf').read_text().split('    controller_listing = ')[1].split('    mp_controller_listing_id')[0]
        hcl += 'locals {\n  controller_listing = ' + listing + '}\n'
        hcl = hcl.replace('"controller8"', '(local.controller_listing == "HPC_OL9" ? "controller9" : "controller8")')
        for key in sorted(set(re.findall(r'var\.(\w+)', hcl))):
            hcl += 'variable "' + key + '" {}\n'
        variables = (ROOT / 'variables.tf').read_text()
        hcl += re.search(r'^variable "simple_ol9_controller" \{[^}]+\}', variables, re.M).group() + '\n'
        defaults = dict(ui_mode='SIMPLE', marketplace_listing_controller='HPC_OL8', use_marketplace_image=False,
                        use_marketplace_image_controller=True, import_gpcpu_image_from_object_storage=False,
                        import_compute_image_from_object_storage=False, compute_image_source_uri='uri',
                        compute_image_display_name='display', compute_image_operating_system='OS',
                        compute_image_operating_system_version='version', compute_username='opc',
                        controller_username='opc', unsupported=True, image_ocid='manual', image='standard',
                        cluster_network=False)
        cases = [
            ('Oracle Linux 9', True, 'imported', 'controller9', 'opc', {}),
            ('OracleLinux9', False, 'controller9', 'controller9', 'opc', {}),
            ('Oracle Linux 9', True, 'imported', 'controller9', 'opc', dict(simple_ol9_controller=False)),
            ('Oracle Linux 9', False, 'controller9', 'controller9', 'opc',
             dict(simple_ol9_controller=True, use_marketplace_image_controller=False, cluster_network=True)),
            ('Oracle Linux 8', False, 'market8', 'controller8', 'opc',
             dict(simple_ol9_controller=True, marketplace_listing_controller='HPC_OL9')),
            ('Oracle Linux 9', False, 'market8', 'controller9', 'opc',
             dict(ui_mode='ADVANCED', use_marketplace_image=True, marketplace_listing_controller='HPC_OL9')),
            ('Oracle Linux 8', True, 'imported', 'imported', 'opc', {}),
            ('OracleLinux8', False, 'market8', 'controller8', 'opc', {}),
            ('Ubuntu 24.04', False, 'imported', 'imported', 'ubuntu', {}),
            ('Ubuntu24.04', True, 'imported', 'imported', 'ubuntu', {}),
            ('Oracle Linux 9', True, 'manual', 'custom-controller', 'opc',
             dict(ui_mode='ADVANCED', use_marketplace_image_controller=False)),
            ('Oracle Linux 9', False, 'market8', 'controller8', 'opc',
             dict(ui_mode='ADVANCED', use_marketplace_image=True)),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'main.tf').write_text(hcl)
            for os_name, pre, compute, controller, user, overrides in cases:
                with self.subTest(os=os_name, preinstalled=pre, mode=overrides):
                    inputs = dict(defaults, cluster_os=os_name, use_preinstalled_compute_image=pre)
                    inputs.update(overrides)
                    (Path(tmp) / 'terraform.tfvars.json').write_text(json.dumps(inputs))
                    result = subprocess.run([TF, 'console', '-no-color'], cwd=tmp, text=True,
                        input='jsonencode([local.instance_pool_image,local.cluster_network_image,'
                              'local.controller_image,local.compute_username,local.controller_username,'
                              'local.compute_image_operating_system_version,local.compute_node_image_ocid,'
                              'local.effective_use_marketplace_image])\n',
                        capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    actual = json.loads(json.loads(result.stdout))
                    self.assertEqual(actual[:5], [compute, compute, controller, user, user])
                    if compute == 'controller9':
                        self.assertEqual(actual[6:], [controller, False])
                    if compute == 'imported' and '9' in os_name:
                        self.assertTrue(actual[5].startswith('9.'))


# Only the action plugin runs. No package manager, network or service is used.
ACTION = """
import json
import os
from ansible.plugins.action import ActionBase


class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        args = self._task.args
        with open(os.environ['OL9_TRACE'], 'a') as out:
            out.write(json.dumps(args) + chr(10))
        if args['op'] == 'command':
            return dict(changed=False, rc=int(os.environ['OL9_RPM_RC']))
        if args['op'] == 'get_url' and os.environ.get('OL9_FAILURE'):
            msg = os.environ['OL9_FAILURE']
            return dict(failed=True, status_code=404 if msg == 'missing' else -1,
                        msg=msg + ' ' + args['url'], url=args['url'])
        if args['op'] == 'stat':
            return dict(changed=False, stat=dict(isreg=os.environ['OL9_STAGED'] == '1'))
        return dict(changed=False)
"""


@unittest.skipUnless(PLAY, 'Ansible playbook required')
class SlurmRole(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        plugins = self.root / 'action_plugins'
        plugins.mkdir()
        (plugins / 'probe.py').write_text(ACTION)
        for name in ('el_vars.yml', 'ubuntu_vars.yml', 'ol9_compute.yml'):
            shutil.copyfile(ROLE / 'vars' / name, self.root / name)
        for name in ('main', 'el8'):
            shutil.copyfile(TASKS / (name + '.yml'), self.root / (name + '.yml'))
        # Keep original include conditions, loops, registers and failed_when.
        for name in ('controller', 'el9', 'download_el9'):
            tasks = self.read(name)
            for task in tasks + [step for t in tasks for step in t.get('block', [])]:
                for op in ('command', 'stat', 'dnf', 'get_url', 'file'):
                    key = 'ansible.builtin.' + op
                    if key in task:
                        task['probe'] = dict(op=op, **task.pop(key))
            self.write(name, tasks)
        for name in ('compute', 'compute-rack-aware', 'common'):
            tasks = [dict(probe=dict(op=name))]
            for task in self.read(name):
                if task.get('include_role', {}).get('name') == 'safe_yum':
                    tasks.append(dict(probe=dict(op='install', packages=task['vars'].get('package_name', [])),
                                      when=task['when']))
            self.write(name, tasks)
        for name in ('server', 'ubuntu', 'destroy', 'destroy-rack-aware', 'cleanup'):
            self.assertTrue((TASKS / (name + '.yml')).is_file())
            self.write(name, [dict(probe=dict(op=name))])

    def read(self, name):
        return yaml.safe_load((TASKS / (name + '.yml')).read_text())

    def write(self, name, tasks):
        (self.root / (name + '.yml')).write_text(json.dumps(tasks))

    def exercise(self, major='9', group='compute', installed=False, staged=True,
                 par=False, rack=False, success=True, failure=""):
        params = yaml.safe_load((ROLE / 'defaults/main.yml').read_text())
        params.update(ansible_distribution='Ubuntu' if major == '24' else 'OracleLinux',
                      ansible_os_family='Debian' if major == '24' else 'RedHat',
                      ansible_distribution_major_version=major, initial=group == 'controller',
                      destroy=group == 'compute_to_destroy', rack_aware=rack, download_path='/shared')
        self.write('play', [dict(hosts='fixture', gather_facts=False, vars=params,
                                 tasks=[dict(include_tasks='main.yml')])])
        (self.root / 'hosts').write_text('[' + group + ']\nfixture ansible_connection=local\n')
        trace = self.root / 'trace'
        trace.write_text('')
        env = dict(os.environ, OL9_TRACE=str(trace), OL9_RPM_RC='0' if installed else '1',
                   OL9_STAGED='1' if staged else '0',
                   OL9_FAILURE=failure,
                   SLURM_OL9_RPM_PAR_URL=('https://example.invalid/p/HIDDEN_TOKEN/o/' if failure
                                          else 'https://example.invalid/o/' if par else ''))
        result = subprocess.run([PLAY, '-i', 'hosts', 'play.yml'], cwd=self.root, env=env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.output = result.stdout + result.stderr
        self.calls = [json.loads(line) for line in trace.read_text().splitlines()]
        return [call['op'] for call in self.calls]

    def test_preinstalled_ol9_skips_installation(self):
        self.assertEqual(self.exercise(installed=True), ['command', 'common', 'compute', 'cleanup'])
        self.assertIn('slurm-slurmd-', ' '.join(self.calls[0]['argv']))
        self.assertIn('munge', self.calls[0]['argv'])

    def test_staged_ol9_rpms_without_par(self):
        ops = self.exercise(rack=True)
        self.assertNotIn('get_url', ops)
        self.assertIn('compute-rack-aware', ops)
        self.assertEqual(ops.count('install'), 3)
        paths = [call['path'] for call in self.calls if call['op'] == 'stat']
        self.assertTrue(paths and all(p.endswith('.el9.x86_64.rpm') for p in paths))
        self.assertIn('dnf', ops)

    def test_unavailable_rpms_stop_before_install(self):
        ops = self.exercise(staged=False, success=False)
        self.assertIn('stat', ops)
        self.assertNotIn('install', ops)
        self.assertNotIn('compute', ops)

    def test_ol8_controller_stages_el9_only_when_configured(self):
        self.assertNotIn('get_url', self.exercise(major='8', group='controller'))
        self.assertIn('server', self.exercise(major='8', group='controller', par=True))
        urls = [call['url'] for call in self.calls if call['op'] == 'get_url']
        self.assertTrue(urls)
        for url in urls:
            self.assertTrue(url.startswith('https://example.invalid/o/hpc-trial-pack/rpms/slurm/x86_64/23.02.5-1/ol9/'))
            self.assertTrue(url.endswith('.el9.x86_64.rpm'))

    def test_destroy_never_installs_packages(self):
        for rack in (False, True):
            with self.subTest(rack=rack):
                self.assertEqual(self.exercise(group='compute_to_destroy', rack=rack, par=True),
                                 ['destroy-rack-aware' if rack else 'destroy'])

    def test_controller_download_precedes_common_and_server(self):
        ops = self.exercise(group='controller', par=True)
        self.assertLess(ops.index('get_url'), ops.index('stat'))
        self.assertLess(ops.index('stat'), ops.index('common'))
        self.assertLess(ops.index('common'), ops.index('server'))
        self.assertNotIn('compute', ops)
        paths = [c['path'] for c in self.calls if c['op'] == 'stat']
        for daemon in ('slurmdbd', 'slurmctld'):
            self.assertTrue(any('slurm-' + daemon + '-' in p and '.el9.' in p for p in paths))

    def test_controller_missing_rpms_fail_before_install(self):
        ops = self.exercise(group='controller', staged=False, success=False)
        self.assertIn('stat', ops)
        self.assertNotIn('common', ops)
        self.assertNotIn('server', ops)

    def test_download_failure_redacts_urls_and_blocks_install(self):
        for reason, diagnostic in [('missing', 'HTTP 404'), ('SSL certificate', 'TLS certificate'),
                                   ('Name or service not known', 'DNS resolution'),
                                   ('timed out', 'connection timeout'), ('not writable', 'destination permissions'),
                                   ('private raw message', 'without an HTTP error code')]:
            with self.subTest(reason=reason):
                ops = self.exercise(group='controller', success=False, failure=reason)
                self.assertIn(diagnostic, self.output)
                self.assertIn('slurm-slurmctld-23.02.5-1.el9.x86_64.rpm', self.output)
                self.assertNotIn('HIDDEN_TOKEN', self.output)
                self.assertNotIn('private raw message', self.output)
                self.assertNotIn('install', ops)
                self.assertNotIn('server', ops)

    def test_existing_os_dispatch(self):
        ops = self.exercise(major='8')
        self.assertIn('compute', ops)
        self.assertEqual(ops.count('install'), 3)
        self.assertNotIn('command', ops)
        self.assertEqual(self.exercise(major='24'), ['ubuntu'])
