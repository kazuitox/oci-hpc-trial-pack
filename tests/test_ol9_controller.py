"""Exercise Controller bootstrap and authentication without changing the host."""
import os
from pathlib import Path
import subprocess
import unittest

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLES = ROOT / "playbooks/roles"


class Controller(unittest.TestCase):
    def bootstrap(self, major, failure="", devel=False):
        # All privileged operations and executable lookups use Bash functions.
        script = (ROOT / "bin/controller.sh").read_text()
        mocks = """
sudo() {
    echo "sudo $*" >&2
    if [ -n "$FAILURE" ] && [[ "$*" == *"$FAILURE"* ]]; then return 31; fi
    if [ "$1" = tee ]; then cat >/dev/null; fi
    return 0
}
ansible-playbook() { echo "play $*" >&2; }
ansible-config() { echo "config $*" >&2; }
ansible-galaxy() { echo "galaxy $*" >&2; }
nproc() { echo 2; }
rpm() {
    echo "rpm $*" >&2
    [ "$DEVEL" = yes ]
}
"""
        script = script.replace("source /etc/os-release", f"ID=ol; VERSION={major}.5; VERSION_ID={major}.5")
        return subprocess.run(["bash", "-c", mocks + script], capture_output=True,
                              text=True, env=dict(os.environ, FAILURE=failure, DEVEL="yes" if devel else "no"), timeout=10)

    def test_ol9_provisions_control_tools_and_bundled_collections(self):
        result = self.bootstrap(9)
        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in ("ol9_codeready_builder", "ol9_developer_EPEL", "ansible==6.7.0",
                         "oci-cli", "play --version", "install -y terraform", "config init"):
            self.assertIn(expected, result.stderr)
        for legacy in ("osms unregister", "python3.8", "ol8_", "galaxy collection"):
            self.assertNotIn(legacy, result.stderr)

    def test_hpc_image_devel_dependencies(self):
        run = self.bootstrap(9, devel=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        for package in ("libnl3-devel", "cmake-filesystem"):
            self.assertIn("dnf install -y " + package, run.stderr)
            self.assertNotIn(package, self.bootstrap(9).stderr)
            self.assertNotIn(package, self.bootstrap(8, devel=True).stderr)
        self.assertIn("pkgconfig(libnl-route-3.0)", run.stderr)
        self.assertNotEqual(self.bootstrap(9, failure="libnl3-devel", devel=True).returncode, 0)

    def test_bootstrap_stops_on_failed_install(self):
        result = self.bootstrap(9, "ansible==")
        self.assertEqual(result.returncode, 31)
        self.assertNotIn("config init", result.stderr)
        self.assertIn("controller.sh || exit 1", (ROOT / "controller.tf").read_text())

    def test_legacy_bootstrap_remains_separate(self):
        for major in (7, 8):
            result = self.bootstrap(major)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"ol{major}_developer_EPEL", result.stderr)
            self.assertIn("galaxy collection", result.stderr)
            self.assertNotIn("ol9_", result.stderr)

    def test_ldap_database_selection(self):
        template = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True).from_string(
            (ROLES / "openldap/templates/el_local_ol8.ldif.j2").read_text())
        for version, index, modules in (("8", 2, ""), ("9", 1, ""), ("9", 2, "dn: cn=module{0},cn=config")):
            dn = "dn: olcDatabase={%d}mdb,cn=config" % index
            output = template.render(ansible_distribution_major_version=version,
                                     openldap_server_dir_path="/var/lib/ldap", ldap_modules=dict(stdout=modules), mdb_dns=[dn],
                                     openldap_root_pwd_hash=dict(stdout="HASH"))
            self.assertEqual(output.count(dn), 5)
            self.assertEqual("olcModuleLoad: back_mdb" in output, version == "8")
            self.assertEqual("changetype: add" in output, not modules)

    def test_schema_and_cron_defaults(self):
        schema = yaml.safe_load((ROOT / "schema.yaml").read_text())
        self.assertFalse(schema["variables"]["simple_ol9_controller"]["visible"])
        for group in schema["variableGroups"]:
            self.assertNotIn("${simple_ol9_controller}", group["variables"])
        self.assertIn("HPC_OL9", schema["variables"]["marketplace_listing_controller"]["enum"])
        tasks = yaml.safe_load((ROLES / "cron/tasks/el.yml").read_text())
        job = next(t["cron"]["job"] for t in tasks if t["cron"]["minute"] == "*"
                   and "disable-resize" in t["cron"]["job"])
        for major in ("8", "9"):
            command = jinja2.Template(job).render(ansible_distribution_major_version=major)
            self.assertEqual(command.startswith("PATH=/usr/local/bin:"), major == "9")
            self.assertIn("/opt/oci-hpc/autoscaling/crontab/autoscale_slurm_disable-resize.sh", command)

    def test_ol9_par_validation_with_terraform(self):
        import json
        import shutil
        import tempfile
        terraform = os.environ.get("TERRAFORM_BINARY") or shutil.which("terraform")
        if not terraform:
            self.skipTest("Terraform console required")
        condition = (ROOT / "controller.tf").read_text().split('resource "oci_core_instance" "controller" {', 1)[1]
        condition = condition.split("condition = ", 1)[1].split("error_message", 1)[0].strip()
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                (True, True, "HPC_OL9", "", False),
                (True, True, "HPC_OL9", "https://example.invalid/p/test/n/n/b/b/o/", True),
                (True, True, "HPC_OL9", "http://example.invalid/p/test/n/n/b/b/o/", False),
                (True, True, "HPC_OL9", "https://example.invalid/p/test/n/n/b/b/o/file", False),
                (True, True, "HPC_OL8", "", True),
                (True, False, "HPC_OL9", "", True),
                (False, True, "HPC_OL9", "", True),
            ]
            expressions = []
            for slurm, market, listing, url, _ in cases:
                expr = condition.replace("local.effective_ol9_rpm_par_url", json.dumps(url))
                expr = expr.replace("local.effective_use_marketplace_image_controller", json.dumps(market))
                expr = expr.replace("local.controller_listing", json.dumps(listing))
                expressions.append(expr.replace("var.slurm", json.dumps(slurm)))
            Path(tmp, "main.tf").write_text("locals {\n  checks = [" + ",\n".join(expressions) + "]\n}\n")
            result = subprocess.run([terraform, "console", "-no-color"], text=True, cwd=tmp,
                                    input="jsonencode(local.checks)\n", capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(json.loads(result.stdout)), [case[-1] for case in cases])

    def test_bundled_par_selection(self):
        import json
        import shutil
        import tempfile
        terraform = os.environ.get("TERRAFORM_BINARY") or shutil.which("terraform")
        if not terraform:
            self.skipTest("Terraform console required")
        source = (ROOT / "variables.tf").read_text()
        logic = source.split("  use_bundled_ol9_rpms =", 1)[1].split("\n}", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            for mode, controller, compute, override, expected in [
                ("SIMPLE", "8", "8", "", ""),
                ("SIMPLE", "8", "9", "", "bundle"),
                ("ADVANCED", "9", "8", "", "bundle"),
                ("ADVANCED", "8", "9", "", "bundle"),
                ("SIMPLE", "9", "9", "custom", "custom"),
            ]:
                fixture = """
variable "slurm" { default = true }
variable "slurm_ol9_rpm_par_url" { default = "%s" }
locals {
  bundled_ol9_rpm_par_url = "bundle"
  simple_mode = %s
  effective_use_marketplace_image_controller = true
  controller_listing = "HPC_OL%s"
  cluster_os_key = "OracleLinux%s"
  compute_image_operating_system = "Oracle Linux"
  compute_image_operating_system_version = "%s.5"
  use_bundled_ol9_rpms =%s
}
""" % (override, json.dumps(mode == "SIMPLE"), controller, compute, compute, logic)
                Path(tmp, "main.tf").write_text(fixture)
                result = subprocess.run([terraform, "console", "-no-color"], text=True, cwd=tmp,
                    input='try(nonsensitive(local.effective_ol9_rpm_par_url),local.effective_ol9_rpm_par_url)\n',
                    capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)
