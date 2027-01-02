import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DeploymentTests(unittest.TestCase):
    def test_instance_pool_launch_tag_limit(self):
        terraform = os.environ.get('TERRAFORM_BINARY') or shutil.which('terraform')
        if not terraform:
            self.skipTest('Terraform is required to evaluate launch tags')
        folder = ROOT / 'autoscaling/tf_init'
        config = (folder / 'instance-pool-configuration.tf').read_text()
        pool = (folder / 'instance-pool.tf').read_text()
        for source in (config, pool):
            self.assertRegex(source, r'freeform_tags\s*= local.pool_ownership')
        launch = config.split('    launch_details {', 1)[1]
        tags = launch.split('freeform_tags = ', 1)[1].split('      metadata =', 1)[0]
        # Keys observed on Compute instances created by OCI Instance Pools.
        automatic = {'oci:compute:instancepool', 'oci:compute:instanceconfiguration',
                     'oci:compute:instancepool:opcretrytoken'}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.pool-generation').write_text('generation-1\n')
            (root / 'main.tf').write_text(config.split('resource "', 1)[0] + """
locals { cluster_name = "compute-1-hpc" }
variable "slurm_notification_deployment_id" { default = "deployment-1" }
variable "use_local_block_volume" {}
variable "local_block_volume_size" { default = "1000" }
variable "local_block_volume_performance" { default = "10.Balanced" }
variable "local_block_volume_mount_point" { default = "/scratch" }
locals { launch = """ + tags.strip() + " }\n")
            for enabled, mount in [('true', '/scratch'), ('false', '/scratch'), ('true', '/' + 'x'*199)]:
                with self.subTest(enabled=enabled, mount=mount):
                    result = subprocess.run(
                        [terraform, 'console', '-var=use_local_block_volume=' + enabled,
                         '-var=local_block_volume_mount_point=' + mount],
                        input='jsonencode([local.pool_ownership, local.launch])\n',
                        cwd=tmp, text=True, capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    owner, vm = json.loads(json.loads(result.stdout))
                    self.assertEqual(owner, {'oci_hpc_pool_generation': 'generation-1',
                                             'oci_hpc_autoscaling_deployment': 'deployment-1',
                                             'parent_cluster': 'compute-1-hpc'})
                    self.assertLessEqual(len(set(owner) | set(vm) | automatic), 10)
                    self.assertEqual(vm['parent_cluster'], owner['parent_cluster'])
                    self.assertEqual(vm['oci_hpc_autoscaling_deployment'], 'deployment-1')
                    if enabled == 'false':
                        self.assertEqual(set(vm), {'parent_cluster', 'oci_hpc_autoscaling_deployment'})
                        self.assertEqual(len(set(owner) | set(vm) | automatic), 6)
                    else:
                        self.assertEqual(len(set(owner) | set(vm) | automatic), 7)
                        key = 'oci_hpc_local_block_volume_config'
                        self.assertEqual(set(vm), {'parent_cluster', 'oci_hpc_autoscaling_deployment', key})
                        self.assertLessEqual(len(vm[key]), 256)
                        self.assertEqual(json.loads(vm[key]), {'size': 1000, 'vpus': 10, 'mount': mount})

    def test_terraform_evaluates_deployed_file_hash(self):
        deploy = (ROOT / 'autoscaling-guard.tf').read_text()
        expression = re.search(r'(?m)^ +helper_hash\s*= (.+)$', deploy).group(1)
        terraform = os.environ.get('TERRAFORM_BINARY') or shutil.which('terraform')
        if not terraform:
            self.skipTest('Terraform is required to evaluate the deployment trigger')
        # Evaluate the production expression without providers or OCI credentials.
        locals_block = re.search(r'(?ms)^locals \{.*?^\}', deploy).group()
        files = re.findall(r'"([^"]+)"', locals_block.split('autoscaling_files = [')[1].split(']')[0])
        expected = ''.join(hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in files)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in files + ['conf/SOURCE_REVISION']:
                (root / name).parent.mkdir(exist_ok=True, parents=True)
                shutil.copy(ROOT / name, root / name)
            (root / 'main.tf').write_text(locals_block + '\noutput "helper_hash" { value = ' + expression + ' }\n')
            result = subprocess.run([terraform, 'plan', '-no-color', '-input=false', '-lock=false'],
                                    cwd=tmp, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(hashlib.sha256(expected.encode()).hexdigest(), result.stdout)

    def test_cluster_network_launch_disables_imdsv1(self):
        for prefix in (ROOT, ROOT / 'autoscaling/tf_init'):
            with self.subTest(prefix=prefix):
                config = (prefix / 'cluster-network-configuration.tf').read_text()
                self.assertRegex(config, r'launch_details\s*\{\s*instance_options\s*\{'
                                        r'\s*are_legacy_imds_endpoints_disabled\s*=\s*true\s*\}')
                network = (prefix / 'cluster-network.tf').read_text()
                self.assertRegex(network, r'instance_configuration_id\s*=\s*'
                                          r'oci_core_instance_configuration\.'
                                          r'cluster-network-instance_configuration\[0\]\.id')

    def test_existing_controller_receives_cluster_network_template(self):
        deploy = (ROOT / 'autoscaling-guard.tf').read_text()
        path = 'autoscaling/tf_init/cluster-network-configuration.tf'
        manifest = deploy.split('autoscaling_files = [', 1)[1].split(']', 1)[0]
        self.assertIn('"' + path + '"', manifest)
        source = 'source      = "${path.module}/' + path + '"'
        destination = 'destination = "/opt/oci-hpc/' + path + '"'
        self.assertIn(source + '\n    ' + destination, deploy)
        self.assertLess(deploy.index(destination),
                        deploy.index('bash /opt/oci-hpc/bin/install_autoscaling_scheduler.sh'))

    def test_release_and_controller_manifest(self):
        deploy = (ROOT / 'autoscaling-guard.tf').read_text()
        self.assertEqual((ROOT / 'conf/VERSION').read_text().strip(), 'v1.7.3')
        self.assertIn('conf/SOURCE_REVISION export-subst', (ROOT / '.gitattributes').read_text())
        self.assertIn('var.slurm_ha ? 2 : 1', deploy)
        files = re.findall(r'"([^"]+)"', deploy.split('autoscaling_files = [')[1].split(']')[0])
        scheduler = 'autoscaling/crontab/autoscale_slurm_disable-resize.sh'
        self.assertIn('bin/resize.py', files)
        self.assertNotIn('destination = "/opt/oci-hpc/autoscaling/tf_init/instance-pool-configuration.tf"',
                         (ROOT / 'autoscaling-instance-monitor.tf').read_text())
        self.assertLess(deploy.index('mv -f /opt/oci-hpc/bin/resize.py.new /opt/oci-hpc/bin/resize.py'),
                        deploy.index('destination = "/opt/oci-hpc/autoscaling/tf_init/instance-pool-configuration.tf"'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'conf').mkdir()
            for name in files:
                dest = name + ('.new' if name in (scheduler, 'bin/resize.py') else '')
                self.assertIn('destination = "/opt/oci-hpc/' + dest + '"', deploy)
                (root / dest).parent.mkdir(exist_ok=True, parents=True)
                shutil.copy(ROOT / name, root / dest)
            (root / 'bin/resize.py.new').replace(root / 'bin/resize.py')
            for timeout in (600, 300):
                if timeout == 300:
                    (root / scheduler).write_text('idle_time = 300\n')
                    shutil.copy(ROOT / scheduler, root / (scheduler + '.new'))
                subprocess.run(['bash', 'bin/install_autoscaling_scheduler.sh', tmp] + files,
                               cwd=tmp, check=True)
                self.assertIn('idle_time = ' + str(timeout), (root / scheduler).read_text())
                subprocess.run(['sha256sum', '-c', 'conf/autoscaling.sha256'], cwd=tmp,
                               check=True, stdout=subprocess.PIPE)
