import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("jq"), "jq is required")
class CreateFailureDiagnosticsTests(unittest.TestCase):
    def diagnose(self, cli_dir, path_cli=False):
        source = (ROOT / "bin/create_cluster.sh").read_text()
        start = source.index('    oci_cli=$(command -v oci)')
        end = source.index('    if [ -f $monitoring_folder/activated ]', start)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            user_dir = root / "controller home"
            install = user_dir / cli_dir
            install.mkdir(parents=True)
            cli = install / "oci"
            cli.write_text("""#!/bin/bash
case "$1 $2" in
  'compute-management instance-pool')
    printf '%s\n' '{"data":[{"id":"pool-1","time-created":"2026-12-24T01:27:30.224Z"}]}'
    ;;
  'work-requests work-request')
    printf '%s\n' '{"data":[{"id":"request-1","operation-type":"LaunchInstancesInPool"}]}'
    ;;
  'work-requests work-request-error')
    printf '%s\n' '{"data":[{"message":"Out of host capacity"}]}'
    ;;
esac
""")
            cli.chmod(0o700)
            path_bin = root / "bin"
            path_bin.mkdir()
            (path_bin / "jq").symlink_to(shutil.which("jq"))
            (path_bin / "tee").symlink_to(shutil.which("tee"))
            if path_cli:
                (path_bin / "oci").symlink_to(cli)
                cli.write_text(cli.read_text().replace("Out of host capacity", "CLI on PATH"))
                fallback = user_dir / ".local/bin/oci"
                fallback.parent.mkdir(parents=True)
                fallback.write_text("#!/bin/bash\nexit 99\n")
                fallback.chmod(0o700)
            harness = """
logs_folder=.
date=test
region=ap-tokyo-1
cluster_network=false
runtime=910
ERROR_MSG='Error: Operation Timeout'
curl() { printf '%s\n' '{"compartmentId":"compartment-1"}'; }
""" + source[start:end]
            return subprocess.run(
                ["/bin/bash", "-c", harness, "create-diagnostics", "1", "compute-1-hpc"],
                env=dict(os.environ, HOME=str(user_dir), PATH=str(path_bin)),
                cwd=root, check=True, capture_output=True, text=True,
            )

    def test_user_installed_cli_is_available_with_cron_path(self):
        for cli_dir in (".local/bin", "bin"):
            with self.subTest(cli_dir=cli_dir):
                result = self.diagnose(cli_dir)
                self.assertIn("Out of host capacity", result.stdout)
                self.assertIn("Error: Operation Timeout", result.stdout)
                self.assertNotIn("command not found", result.stderr)

    def test_path_cli_takes_precedence(self):
        self.assertIn("CLI on PATH", self.diagnose("custom", path_cli=True).stdout)
