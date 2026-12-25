import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DeploymentTests(unittest.TestCase):
    def test_release_and_controller_manifest(self):
        deploy = (ROOT / 'autoscaling-guard.tf').read_text()
        self.assertEqual((ROOT / 'conf/VERSION').read_text().strip(), 'v1.6.1')
        self.assertIn('conf/SOURCE_REVISION export-subst', (ROOT / '.gitattributes').read_text())
        self.assertIn('var.slurm_ha ? 2 : 1', deploy)
        files = re.findall(r'"([^"]+)"', deploy.split('autoscaling_files = [')[1].split(']')[0])
        scheduler = 'autoscaling/crontab/autoscale_slurm_disable-resize.sh'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'conf').mkdir()
            for name in files:
                dest = name + ('.new' if name == scheduler else '')
                self.assertIn('destination = "/opt/oci-hpc/' + dest + '"', deploy)
                (root / dest).parent.mkdir(exist_ok=True, parents=True)
                shutil.copy(ROOT / name, root / dest)
            for timeout in (600, 300):
                if timeout == 300:
                    (root / scheduler).write_text('idle_time = 300\n')
                    shutil.copy(ROOT / scheduler, root / (scheduler + '.new'))
                subprocess.run(['bash', 'bin/install_autoscaling_scheduler.sh', tmp] + files,
                               cwd=tmp, check=True)
                self.assertIn('idle_time = ' + str(timeout), (root / scheduler).read_text())
                subprocess.run(['sha256sum', '-c', 'conf/autoscaling.sha256'], cwd=tmp,
                               check=True, stdout=subprocess.PIPE)
