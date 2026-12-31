"""Model the generated early-boot profile without changing host networking."""
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


PLAYBOOKS = Path(__file__).resolve().parents[1] / 'playbooks'
FILES = PLAYBOOKS / 'files/ol9-ipv4-boot'
PROFILE = '''[connection]
id=Wired Connection

[ethernet]

[ipv4]
method=auto
dhcp-timeout=10
required-timeout=20000

[ipv6]
method=auto
dhcp-timeout=10
required-timeout=20000

[proxy]
'''


class EarlyBootIPv4Tests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = self.root / 'default_connection.nmconnection'
        self.script = (FILES / 'adjust-profile.sh').read_text().replace(
            '/run/NetworkManager/system-connections/default_connection.nmconnection',
            str(self.profile))

    def run_adjustment(self):
        return subprocess.run(['sh', '-c', self.script], text=True, capture_output=True,
                              check=True, timeout=10)

    def test_default_profile_changes_without_affecting_other_connections(self):
        for nic in ('enp0s5', 'ens3', 'ens800f0np0'):
            with self.subTest(nic=nic):
                self.profile.write_text(PROFILE.replace('id=Wired Connection',
                    'id=Wired Connection\ninterface-name=' + nic))
                other = self.root / 'rdma.nmconnection'
                other.write_text(PROFILE)
                self.run_adjustment()
                actual = self.profile.read_text()
                self.assertIn('interface-name=' + nic, actual)
                self.assertIn('[ipv4]\nmethod=auto\nrequired-timeout=5000\ndhcp-timeout=10', actual)
                self.assertIn('[ipv6]\nmethod=disabled\n[proxy]', actual)
                self.assertNotIn('required-timeout=20000', actual)
                self.assertEqual(other.read_text(), PROFILE)
                self.assertEqual(self.profile.stat().st_mode & 0o777, 0o600)
                self.run_adjustment()
                self.assertEqual(self.profile.read_text(), actual)

    def test_non_default_profile_shapes_are_left_intact(self):
        for original in (PROFILE.replace('method=auto', 'method=manual', 1),
                         PROFILE.split('[ipv6]')[0], PROFILE + '\n[ipv6]\nmethod=auto\n'):
            with self.subTest(original=original):
                self.profile.write_text(original)
                result = self.run_adjustment()
                self.assertIn('left unchanged', result.stderr)
                self.assertEqual(self.profile.read_text(), original)

    def test_missing_profile_is_safe(self):
        self.run_adjustment()
        self.assertFalse(self.profile.exists())

    def test_image_builder_path_is_opt_in(self):
        tasks = yaml.safe_load((PLAYBOOKS / 'build_lite_image_ol9.yml').read_text())[0]['tasks']
        opt_in = next(task for task in tasks if task.get('ansible.builtin.include_tasks') == 'ol9_ipv4_boot.yml')
        self.assertEqual(opt_in['when'], 'ol9_image_ipv4_boot | default(false) | bool')
        install = (FILES / '90-oci-hpc-ipv4-boot-dracut.conf').read_text()
        self.assertIn('/usr/libexec/oci-hpc-ipv4-boot', install)
        self.assertIn('/etc/systemd/system/nm-initrd.service.d/90-oci-hpc-ipv4-boot.conf', install)
