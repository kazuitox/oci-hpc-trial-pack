import base64
import concurrent.futures
import getpass
import grp
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

import jinja2
import yaml


ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "playbooks/roles/openondemand"
spec = importlib.util.spec_from_file_location(
    "ood_secret", ROLE / "files/ood-oidc-passphrase.py"
)
secret = importlib.util.module_from_spec(spec)
spec.loader.exec_module(secret)


class OpenOnDemandUpgradeTests(unittest.TestCase):
    def test_el_node_routes_are_only_defined_by_the_portal_template(self):
        portal = (ROLE / "templates/ood_portal.yml.j2").read_text()
        tasks = (ROLE / "tasks/el8.yml").read_text()
        self.assertIn("src: ood_portal.yml.j2", tasks)
        for name in ("host_regex", "node_uri", "rnode_uri"):
            self.assertEqual(sum(line.startswith(name + ":") for line in portal.splitlines()), 1)
            self.assertFalse(any(line.strip().startswith(name + ":") for line in tasks.splitlines()))

    def test_el_repository_key_and_release_match_os(self):
        tasks = yaml.safe_load((ROLE / "tasks/el8.yml").read_text())[0]["block"]
        key, = [t for t in tasks if "ansible.builtin.rpm_key" in t]
        release, = [t for t in tasks if "ondemand-release-web" in str(t)]
        packages = next(t for t in tasks if t.get("register") == "ood_package_install")
        self.assertLess(tasks.index(key), tasks.index(release))
        self.assertLess(tasks.index(release), tasks.index(packages))
        self.assertEqual(key["ansible.builtin.rpm_key"]["state"], "present")
        self.assertNotIn("ignore_errors", key)
        for task in (release, packages):
            self.assertFalse(task["ansible.builtin.dnf"].get("disable_gpg_check", False))
        for major, suffix in (("8", ""), ("9", "-SHA512"), (9, "-SHA512")):
            with self.subTest(major=major):
                args = {"ansible_distribution_major_version": major}
                url = jinja2.Template(key["ansible.builtin.rpm_key"]["key"]).render(args)
                self.assertEqual(url, "https://yum.osc.edu/ondemand/RPM-GPG-KEY-ondemand" + suffix)
                rpm = jinja2.Template(release["ansible.builtin.dnf"]["name"]).render(args)
                self.assertEqual(rpm, "https://yum.osc.edu/ondemand/4.2/"
                                 f"ondemand-release-web-4.2-1.el{major}.noarch.rpm")

    def test_el9_selinux_policy_scope_and_order(self):
        tasks = yaml.safe_load((ROLE / "tasks/el8.yml").read_text())[0]["block"]
        policy, = [t for t in tasks if "ondemand_use_slurm" in str(t)]
        package = next(t for t in tasks if t.get("register") == "ood_package_install")
        httpd = next(t for t in tasks if t.get("ansible.builtin.service", {}).get("name") == "httpd")
        self.assertLess(tasks.index(package), tasks.index(policy))
        self.assertLess(tasks.index(policy), tasks.index(httpd))
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        for major, status, expected in (("9", "enabled", True), ("9", "disabled", False),
                                        ("8", "enabled", False), ("9", None, False)):
            facts = {"ansible_distribution_major_version": major,
                     "ansible_selinux": {"status": status} if status else {}}
            self.assertEqual(all(env.compile_expression(c)(**facts) for c in policy["when"]), expected)
        self.assertEqual(policy["block"][0]["ansible.builtin.dnf"]["name"],
                         "ondemand-selinux-4.2.5-1.el9")

    def test_el9_selinux_slurm_and_local_home_only_when_needed(self):
        tasks = yaml.safe_load((ROLE / "tasks/el8.yml").read_text())[0]["block"]
        policy, = [t for t in tasks if "ondemand_use_slurm" in str(t)]
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["bool"] = lambda value: str(value).lower() == "true"
        for fs, slurm, expected in (("nfs4", "true", ["ondemand_use_slurm"]),
                                    ("nfs", "false", []),
                                    ("xfs", True, ["ondemand_use_slurm", "ondemand_manage_user_home_dir"]),
                                    ("ext4", False, ["ondemand_manage_user_home_dir"])):
            applied = []
            for task in policy["block"]:
                if "ansible.posix.seboolean" not in task:
                    continue
                setting = task["ansible.posix.seboolean"]
                self.assertTrue(setting["state"] and setting["persistent"])
                if env.compile_expression(task["when"])(slurm=slurm, ood_home_fs={"stdout": fs}):
                    applied.append(setting["name"])
            self.assertEqual(applied, expected)

    def run_nodejs_tasks(self, listing, returncode=0):
        ansible = shutil.which("ansible-playbook")
        if not ansible:
            sibling = Path(sys.executable).with_name("ansible-playbook")
            ansible = str(sibling) if sibling.exists() else None
        if not ansible:
            self.skipTest("ansible-playbook is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = root / "calls"
            stub = root / "dnf.py"
            # --enabled with no enabled stream reproduces the deployment failure.
            stub.write_text(
                "import sys\nfrom pathlib import Path\n"
                f"calls = Path({str(calls)!r})\n"
                "with calls.open('a') as out: out.write(' '.join(sys.argv[1:]) + '\\n')\n"
                "if 'list' in sys.argv:\n"
                "    if '--enabled' in sys.argv:\n"
                "        print('Error: No matching Modules to list', file=sys.stderr)\n"
                "        sys.exit(1)\n"
                f"    print({listing!r})\n"
                f"    sys.exit({returncode})\n"
            )
            all_tasks = yaml.safe_load((ROLE / "tasks/el8.yml").read_text())[0]["block"]
            first = next(i for i, task in enumerate(all_tasks)
                         if task.get("register") == "ood_nodejs_module")
            tasks = all_tasks[first:first + 2]
            tasks[0]["ansible.builtin.command"] = tasks[0]["ansible.builtin.command"].replace(
                "dnf", f"{sys.executable} {stub}", 1)
            for task in tasks[1]["block"]:
                task["ansible.builtin.command"] = task["ansible.builtin.command"].replace(
                    "dnf", f"{sys.executable} {stub}", 1)
            play = root / "play.yml"
            play.write_text(yaml.safe_dump([{
                "hosts": "localhost", "connection": "local", "gather_facts": False,
                "vars": {"ansible_python_interpreter": sys.executable}, "tasks": tasks}]))
            env = dict(os.environ, ANSIBLE_LOCAL_TEMP=str(root / "ansible"))
            result = subprocess.run([ansible, "-i", "localhost,", str(play)],
                                    env=env, text=True, capture_output=True, timeout=60)
            return result, calls.read_text().splitlines()

    def test_nodejs_initial_and_old_stream_enable_22(self):
        for listing in (
            "nodejs 20 common [d] Javascript runtime\nnodejs 22 common [d] Javascript runtime",
            "nodejs 20 [e] common [d] Javascript runtime\nnodejs 22 common [d] Javascript runtime",
            "nodejs 22 [d][x] common [d] Javascript runtime",
        ):
            with self.subTest(listing=listing):
                result, calls = self.run_nodejs_tasks(listing)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, ["-q module list nodejs", "-y module reset nodejs",
                                         "-y module enable nodejs:22"])

    def test_nodejs_already_enabled_22_is_preserved(self):
        for flags in ("[e]", "[d][e]"):
            with self.subTest(flags=flags):
                result, calls = self.run_nodejs_tasks(
                    f"nodejs 20 common [d] Javascript runtime\nnodejs 22 {flags} common [d] Javascript runtime")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, ["-q module list nodejs"])

    def test_nodejs_repository_failure_stops_before_mutations(self):
        result, calls = self.run_nodejs_tasks("Error: Failed to download repository metadata", 1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["-q module list nodejs"])

    def test_real_ansible_secret_tasks_reuse_secret_without_logging_it(self):
        ansible = shutil.which("ansible-playbook")
        if not ansible:
            sibling = Path(sys.executable).with_name("ansible-playbook")
            ansible = str(sibling) if sibling.exists() else None
        if not ansible:
            self.skipTest("ansible-playbook is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            text = (ROLE / "tasks/oidc_passphrase.yml").read_text().replace(
                "/etc/ood/config", str(config))
            tasks = yaml.safe_load(text)
            for task in tasks:
                if "ansible.builtin.file" in task:
                    task["ansible.builtin.file"]["owner"] = getpass.getuser()
                    task["ansible.builtin.file"]["group"] = grp.getgrgid(os.getgid()).gr_name
                if "ansible.builtin.script" in task:
                    module = task["ansible.builtin.script"]
                    module["cmd"] = module["cmd"].replace(
                        "ood-oidc-passphrase.py", str(ROLE / "files/ood-oidc-passphrase.py"))
                    module["executable"] = sys.executable
            play = Path(directory) / "play.yml"
            play.write_text(yaml.safe_dump([{
                "hosts": "localhost", "connection": "local", "gather_facts": False,
                "vars": {"ansible_python_interpreter": sys.executable}, "tasks": tasks}]))
            env = dict(os.environ, ANSIBLE_LOCAL_TEMP=str(Path(directory) / "ansible"))
            outputs = []
            for _ in range(2):
                result = subprocess.run([ansible, "-i", "localhost,", str(play)],
                                        env=env, text=True, capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                value = (config / ".oidc_crypto_passphrase").read_text().strip()
                self.assertNotIn(value, result.stdout + result.stderr)
                outputs.append(value)
            self.assertEqual(outputs[0], outputs[1])

    def test_secret_is_random_persistent_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "passphrase"
            self.assertTrue(secret.ensure_passphrase(path))
            value = path.read_text()
            self.assertRegex(value, r"^[0-9a-f]{64}\n$")
            self.assertFalse(secret.ensure_passphrase(path))
            self.assertEqual(path.read_text(), value)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            other = Path(directory) / "other"
            secret.ensure_passphrase(other)
            self.assertNotEqual(other.read_text(), value)

    def test_parallel_creation_preserves_one_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "passphrase"
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: secret.ensure_passphrase(path), range(8)))
            self.assertEqual(sum(results), 1)
            self.assertRegex(path.read_text(), r"^[0-9a-f]{64}\n$")

    def test_invalid_secret_is_not_silently_rotated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "passphrase"
            for invalid in ("", "default", "broken\n"):
                path.write_text(invalid)
                with self.assertRaises(ValueError):
                    secret.ensure_passphrase(path)
                self.assertEqual(path.read_text(), invalid)

    def test_secret_symlinks_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "passphrase"
            target = Path(directory) / "target"
            path.symlink_to(target)
            with self.assertRaises(ValueError):
                secret.ensure_passphrase(path)
            self.assertFalse(target.exists())

    def test_portal_renders_secret_and_authentication_modes(self):
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["bool"] = bool
        env.filters["b64decode"] = lambda value: base64.b64decode(value).decode()
        template = env.from_string((ROLE / "templates/ood_portal.yml.j2").read_text())
        values = {
            "ood_servername": "ood.example.invalid",
            "ood_oidc_passphrase": {"content": base64.b64encode(("a" * 64 + "\n").encode()).decode()},
            "ood_oidc_remote_user_claim": "email",
            "ood_user_map_cmd": "/usr/local/sbin/ood-user-map",
            "ood_oidc_ssl_validate_server": "On",
            "ood_tls_cert": "/test/cert", "ood_tls_key": "/test/key",
            "ood_effective_ldap_host": "controller.cluster:636",
            "ood_ldap_insecure_skip_verify": False,
            "ood_ldap_root_ca": "/test/ca",
            "ood_ldap_anonymous_bind": True,
            "ood_ldap_user_base_dn": "dc=local",
            "ood_ldap_user_filter": "(objectClass=posixAccount)",
            "ood_ldap_username_attr": "uid", "ood_ldap_id_attr": "uid",
            "ood_ldap_email_attr": "uid", "ood_ldap_name_attr": "gecos",
            "ood_ldap_preferred_username_attr": "uid",
            "ood_dex_static_email": "test@example.invalid",
            "ood_dex_static_password_hash_effective": "dummy-hash",
            "ood_dex_static_username": "test", "ood_dex_static_user_id": "test",
            "ood_host_regex": "compute-.*",
        }
        for ldap, static in ((True, False), (False, True), (True, True)):
            with self.subTest(ldap=ldap, static=static):
                config = yaml.safe_load(template.render(
                    **values, ood_enable_dex_ldap=ldap, ood_dex_static_enabled=static))
                self.assertEqual(config["oidc_crypto_passphrase"], "a" * 64)
                self.assertEqual("connectors" in config["dex"], ldap)
                self.assertEqual("static_passwords" in config["dex"], static)

    def test_package_upgrade_and_generator_failures_are_enforced(self):
        for os, package, dex in (("el8", "ondemand-4.2.5-1.el8", "ondemand-dex-2.45.1-1.el8"),
                                 ("ubuntu24", "ondemand=4.2.5", "ondemand-dex=2.45.1")):
            with self.subTest(os=os):
                text = (ROLE / f"tasks/{os}.yml").read_text()
                tasks = yaml.safe_load(text)[0]["block"]
                install = next(task for task in tasks if task.get("register") == "ood_package_install")
                module = install.get("ansible.builtin.dnf", install.get("ansible.builtin.apt"))
                for major in (["8", "9"] if os == "el8" else ["24"]):
                    packages = [item.replace("{{ ansible_distribution_major_version }}", major)
                                for item in module["name"]]
                    self.assertIn(package.replace(".el8", ".el" + major), packages)
                    self.assertIn(dex.replace(".el8", ".el" + major), packages)
                self.assertNotIn("/ondemand/4.0/", text)
                self.assertNotIn("ExecStartPre=-", text)
                self.assertNotIn("ExecReload=-", text)
                self.assertIn("oidc_passphrase.yml", text)
                self.assertIn("opencomposer.yml", text)
                self.assertIn("finish_upgrade.yml", text)
                portal = next(task for task in tasks if task.get("name") == "Deploy ood_portal.yml for Dex login")
                self.assertEqual(portal["ansible.builtin.template"]["mode"], "0600")
                self.assertTrue(portal["no_log"])
        self.assertIn("nodejs:22", (ROLE / "tasks/el8.yml").read_text())

    def test_restart_is_retried_until_upgrade_marker_is_written(self):
        tasks = yaml.safe_load((ROLE / "tasks/finish_upgrade.yml").read_text())
        completion = tasks[-1]
        self.assertIn("ood_completed_version.content", completion["when"])
        block = completion["block"]
        self.assertIn("nginx_clean -f", block[-2]["ansible.builtin.command"])
        self.assertEqual(block[-1]["ansible.builtin.copy"]["content"], "4.2.5\n")

    def test_standard_dashboard_code_is_not_overwritten(self):
        tasks = (ROLE / "tasks/ood_dashboard_customizations.yml").read_text()
        self.assertNotIn("dashboard/app/apps/ood_app.rb", tasks)
        self.assertFalse((ROLE / "files/var/www/ood/apps/sys/dashboard/app/apps/ood_app.rb").exists())
        locale = yaml.safe_load((ROLE / "files/etc/ood/config/locales/en.yml").read_text())
        self.assertEqual(locale["en"]["dashboard"]["home_directory"], "ホームディレクトリ")


if __name__ == "__main__":
    unittest.main()
