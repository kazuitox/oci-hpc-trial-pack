"""Regression for OL9.8 cloud-init 24.4 rejecting a header-only document."""
import base64
from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
DYNAMIC = ROOT / "autoscaling/tf_init"


class CloudConfigTests(unittest.TestCase):
    def test_default_templates_are_no_op_mappings(self):
        # The old header-only payload parses to None. init-local checks
        # membership in this value before any SSH setup can complete.
        for directory in (ROOT, DYNAMIC):
            for filename in ("config.hpc", "config.controller"):
                path = directory / filename
                with self.subTest(template=path.relative_to(ROOT)):
                    raw = path.read_bytes()
                    self.assertTrue(raw.startswith(b"#cloud-config\n"))
                    self.assertEqual(yaml.safe_load(raw), {})

    def check_launches(self, directory, launches):
        sources = dict(re.findall(
            r'data "template_file" "(\w+)"\s*\{\s*template\s*=\s*file\("([^"]+)"\)',
            (directory / "user_data.tf").read_text()))
        for launch, name in launches.items():
            with self.subTest(launch=launch):
                text = (directory / launch).read_text()
                self.assertRegex(text, r'(?m)^\s*ssh_authorized_keys\s*=\s*\S')
                match = re.search(
                    r'user_data\s*=\s*base64encode\(data\.template_file\.(\w+)\.rendered\)', text)
                self.assertIsNotNone(match)
                self.assertEqual(sources[match[1]], name)
                raw = (directory / name).read_bytes()
                self.assertNotIn(b"${", raw)
                payload = base64.b64encode(raw)
                cfg = yaml.safe_load(base64.b64decode(payload, validate=True))
                self.assertIsInstance(cfg, dict)
                self.assertNotIn("write_files", cfg)

    def test_autoscaling_launches(self):
        self.check_launches(DYNAMIC, {
            "instance-pool-configuration.tf": "config.hpc",
            "cluster-network-configuration.tf": "config.hpc",
            "compute-nodes.tf": "config.hpc",
        })

    def test_initial_launches(self):
        self.check_launches(ROOT, {
            "instance-pool-configuration.tf": "config.hpc",
            "cluster-network-configuration.tf": "config.hpc",
            "compute-nodes.tf": "config.controller",
            "controller.tf": "config.controller",
            "login.tf": "config.controller",
            "slurm_ha.tf": "config.controller",
        })
