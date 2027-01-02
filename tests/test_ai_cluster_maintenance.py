import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import runpy
import sys
import tempfile
import tomllib
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jinja2 import Environment, StrictUndefined
import yaml


ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "playbooks/roles/ai-cluster-maintenance"
SETTINGS = {
    "ai_maintenance_region": "us-chicago-1",
    "ai_maintenance_project": "ocid1.generativeaiproject.oc1.us-chicago-1.example",
    "ai_maintenance_compartment": "ocid1.compartment.oc1..example",
    "ai_maintenance_key_name": "hpc-grok-example",
    "ai_maintenance_install": "/opt/oci-hpc-ai",
    "ai_maintenance_home": "/var/lib/oci-hpc-ai",
    "ai_maintenance_python": "/usr/bin/python3.11",
}


def render(name, **settings):
    source = (ROLE / "templates" / name).read_text()
    environment = Environment(undefined=StrictUndefined)
    environment.filters["to_nice_json"] = json.dumps
    return environment.from_string(source).render(SETTINGS | settings)


class StackWiringTests(unittest.TestCase):
    def test_schema_shows_the_chicago_requirement_and_token_charges(self):
        schema = yaml.safe_load((ROOT / "schema.yaml").read_text())
        variables = schema["variables"]
        switch = variables["enable_ai_cluster_maintenance"]
        self.assertEqual(switch["type"], "boolean")
        self.assertIs(switch["default"], False)
        self.assertIn("Chicago (us-chicago-1)", switch["description"])
        self.assertIn("サブスクライブ", switch["description"])
        self.assertIn("トークン", switch["description"])
        self.assertIn("料金が別途", switch["description"])
        self.assertNotIn("ai_maintenance_compartment_id", variables)
        self.assertNotIn("ai_maintenance_bastion_cidr", variables)
        self.assertIn("Controller", switch["description"])

    def test_the_controller_is_the_provisioning_target(self):
        terraform = (ROOT / "ai-maintenance.tf").read_text()
        provisioning = (ROOT / "ai-maintenance-provisioning.tf").read_text()
        self.assertIn("var.enable_ai_cluster_maintenance ? 1 : 0", terraform)
        self.assertIn('subscription.state == "READY"', terraform)
        self.assertIn("oci_core_instance.controller.id", provisioning)
        self.assertIn("host        = local.host", provisioning)
        self.assertFalse((ROOT / "ai-maintenance-network.tf").exists())
        self.assertNotIn("OCI_GENAI_API_KEY", terraform + provisioning)
        play = yaml.safe_load((ROOT / "playbooks/ai-cluster-maintenance.yml").read_text())[0]
        self.assertEqual(play["hosts"], "localhost")
        self.assertIn("default(false)", play["tasks"][0]["when"])

    def test_rendered_profiles_use_the_oci_responses_endpoint(self):
        profile = render("grok-config.toml.j2")
        self.assertIn('model = "xai.grok-4.7"', profile)
        self.assertIn('api_backend = "responses"', profile)
        self.assertIn("https://inference.generativeai.us-chicago-1.oci.oraclecloud.com/openai/v1", profile)
        self.assertIn(f'"OpenAI-Project" = "{SETTINGS["ai_maintenance_project"]}"', profile)
        settings = json.loads(render("genai-settings.json.j2"))
        self.assertEqual(settings["region"], SETTINGS["ai_maintenance_region"])
        self.assertEqual(settings["key_name"], SETTINGS["ai_maintenance_key_name"])
        workspace = ROLE / "files/health-workspace/.grok"
        self.assertTrue((workspace / "skills/oci-hpc-health/SKILL.md").is_file())
        self.assertIn("[profiles.oci-hpc-health]", (workspace / "sandbox.toml").read_text())


    def test_interactive_hpc_agent_and_targeted_update(self):
        config = tomllib.loads(render("grok-config.toml.j2"))
        self.assertTrue(config["disable_web_search"])
        self.assertFalse(config["subagents"]["enabled"])
        self.assertFalse(any(config["features"].values()))
        disabled = set(config["skills"]["disabled"])
        self.assertEqual(len(disabled), 19)
        self.assertFalse(disabled.intersection({"oci-hpc-health", "oci-cost"}))
        self.assertEqual(config["agent"], {"name": "oci-hpc"})
        source = (ROLE / "files/oci-hpc.md").read_text()
        agent = yaml.safe_load(source.split("---", 2)[1])
        self.assertEqual(agent["tools"], [
            "read_file", "run_terminal_cmd", "grep", "list_dir", "ask_user_question",
        ])
        self.assertEqual(agent["disallowedTools"], ["search_tool", "use_tool"])
        for skill in ("oci-hpc-health", "oci-cost"):
            self.assertIn(".grok/skills/" + skill + "/SKILL.md", source)
        tasks = yaml.safe_load((ROLE / "tasks/grok.yml").read_text())
        directory, copy, patch_config = [task for task in tasks if "ai_maintenance_agent_update" in task.get("tags", [])]
        self.assertEqual(directory["ansible.builtin.file"]["path"], "{{ ai_maintenance_home }}/workspace/.grok/agents")
        self.assertEqual(copy["ansible.builtin.copy"]["dest"], directory["ansible.builtin.file"]["path"] + "/oci-hpc.md")
        self.assertEqual(copy["ansible.builtin.copy"]["src"], "oci-hpc.md")
        self.assertIn("ai_maintenance_agent_trial", patch_config["tags"])
        self.assertIn("never", patch_config["tags"])
        block = patch_config["ansible.builtin.blockinfile"]
        self.assertTrue(block["backup"])
        rendered = Environment().from_string(block["block"]).render(SETTINGS)
        self.assertIn(rendered, render("grok-config.toml.j2"))
        self.assertEqual(tomllib.loads(rendered)["agent"], config["agent"])

    def test_grok_background_service_receives_only_supported_settings(self):
        # The deployed build discovers skills but rejects this table at session start.
        profile = tomllib.loads(render("grok-config.toml.j2"))
        self.assertEqual(profile["ui"]["theme"], "grokday")
        self.assertEqual(profile["models"]["default_reasoning_effort"], "medium")
        self.assertEqual(profile["model"]["grok-4.7"]["reasoning_efforts"], [
            {"value": "medium", "default": True},
            {"value": "low"},
        ])
        self.assertNotIn("shell_environment_policy", profile)
        self.assertEqual(profile["model"]["grok-4.7"]["env_key"], "OCI_GENAI_API_KEY")


class SandboxNetworkTests(unittest.TestCase):
    def test_connect_rejects_controller_metadata_and_other_hosts(self):
        network = runpy.run_path(str(ROLE / "files/isolated-network.py"))
        proxy = object.__new__(network["ConnectProxy"])
        proxy.connection = Mock()
        for endpoint in (b"169.254.169.254:443", b"example.org:443"):
            proxy.rfile = io.BytesIO(b"CONNECT " + endpoint + b" HTTP/1.1\r\n\r\n")
            proxy.wfile = io.BytesIO()
            proxy.handle()
            self.assertIn(b"403 Forbidden", proxy.wfile.getvalue())

    def test_controller_side_opens_only_the_configured_oci_host(self):
        network = runpy.run_path(str(ROLE / "files/isolated-network.py"))
        tunnel = object.__new__(network["InferenceTunnel"])
        tunnel.request = Mock()
        upstream = Mock()
        connection = Mock()
        connection.__enter__ = Mock(return_value=upstream)
        connection.__exit__ = Mock(return_value=False)
        relay = Mock()
        with patch.dict(network["InferenceTunnel"].handle.__globals__, relay=relay), \
                patch("socket.create_connection", return_value=connection) as connect:
            tunnel.handle()
        connect.assert_called_once_with(
            ("inference.generativeai.us-chicago-1.oci.oraclecloud.com", 443), timeout=15
        )
        relay.assert_called_once_with(tunnel.request, upstream)

    def test_launcher_uses_a_private_network_without_publishing_key_state(self):
        launcher = render("hpc-grok.py.j2")
        self.assertIn('"--unshare-all"', launcher)
        self.assertIn('"--new-session"', launcher)
        self.assertIn('extra_groups=[]', launcher)
        self.assertNotIn('"--share-net"', launcher)
        self.assertIn('(".local", ".grok", "workspace")', launcher)
        self.assertIn('INSTALL / "key-state"', launcher)


class IsolationVerificationTests(unittest.TestCase):
    def setUp(self):
        network = runpy.run_path(str(ROLE / "files/isolated-network.py"))
        self.verify = network["verify_isolation"]

    def check(self, netns="net:[2]", uid=333, flags=1, exposed=None):
        with patch.dict("os.environ", HPC_AI_HOST_NETNS="net:[1]"), \
                patch("os.readlink", return_value=netns), \
                patch("os.getuid", return_value=uid), \
                patch("os.statvfs", return_value=SimpleNamespace(f_flag=flags)), \
                patch("os.path.lexists", side_effect=lambda path: path == exposed):
            self.verify()

    def test_accepts_separate_namespace_nonroot_and_read_only_workspace(self):
        self.check()

    def test_refuses_processing_with_missing_isolation(self):
        cases = (
            ({"netns": "net:[1]"}, "separate network namespace"),
            ({"uid": 0}, "non-root, read-only"),
            ({"flags": 0}, "non-root, read-only"),
            ({"exposed": "/etc/slurm"}, "data path exposed"),
        )
        for values, reason in cases:
            with self.subTest(**values), self.assertRaisesRegex(SystemExit, reason):
                self.check(**values)


class DeploymentReadinessTests(unittest.TestCase):
    def test_grok_uses_controller_isolation_without_requiring_landlock(self):
        launcher = render("hpc-grok.py.j2")
        self.assertIn('BWRAP = "/usr/bin/bwrap"', launcher)
        self.assertNotIn('["--ro-bind", str(Path(BWRAP).resolve()), BWRAP]', launcher)
        self.assertIn('"--cap-drop", "ALL"', launcher)
        self.assertIn('"GROK_NO_LEADER": "1"', launcher)
        self.assertIn('cli_args = ["--sandbox", "off"]', launcher)
        self.assertNotIn('["--ro-bind", "/usr/bin", "/usr/bin"]', launcher)

    def test_linux_background_service_commands_are_individually_mounted(self):
        launcher = render("hpc-grok.py.j2")
        self.assertIn('DAEMON_EXECUTABLES = ("/bin/sh", "/usr/bin/env", "/usr/bin/cat", "/usr/bin/sleep", "/usr/bin/rm")', launcher)
        self.assertIn('for executable in (PYTHON, *DAEMON_EXECUTABLES):', launcher)
        self.assertIn('command.extend(["--ro-bind", str(Path(executable).resolve(strict=True)), executable])', launcher)
        self.assertNotIn('["--ro-bind", "/bin", "/bin"]', launcher)
        self.assertNotIn('["--ro-bind", "/usr/bin", "/usr/bin"]', launcher)
        self.assertIn('"NODE_EXTRA_CA_CERTS": "/etc/ssl/certs/ca-certificates.crt"', launcher)

    def test_daemon_commands_are_checked_before_running_the_cli(self):
        helper = (ROLE / "files/isolated-network.py").read_text()
        self.assertIn("for program in env cat sleep rm;", helper)

    def test_skill_is_registered_and_discovered_during_role_execution(self):
        tasks = yaml.safe_load((ROLE / "tasks/grok.yml").read_text())
        linked = [task["ansible.builtin.file"] for task in tasks if task.get("ansible.builtin.file", {}).get("state") == "link"]
        self.assertIn({
            "src": "/usr/local/bin/hpc-grok", "dest": "/usr/local/bin/grok",
            "state": "link", "owner": "root", "group": "root",
        }, linked)
        self.assertTrue(any(task["dest"].endswith("/.grok/skills/oci-hpc-health") for task in linked))
        inspect = next(task for task in tasks if task.get("register") == "grok_inspection")
        self.assertEqual(inspect["become_user"], "{{ ai_maintenance_operator | default('opc') }}")
        self.assertEqual(inspect["ansible.builtin.command"]["argv"][:2], ["/bin/bash", "-lc"])
        self.assertIn("exec grok --inspect", inspect["ansible.builtin.command"]["argv"][-1])
        config = next(task for task in tasks if task.get("name") == "Install the managed Grok Build configuration")
        self.assertEqual(config["ansible.builtin.template"]["src"], "grok-config.toml.j2")
        self.assertEqual(config["ansible.builtin.template"]["dest"], "{{ ai_maintenance_home }}/.grok/config.toml")
        self.assertIn("ai_maintenance_live_status_update", config["tags"])
        skill = ROLE / "files/health-workspace/.grok/skills/oci-hpc-health/SKILL.md"
        header = yaml.safe_load(skill.read_text().split("---", 2)[1])
        self.assertIs(header["user-invocable"], True)

    def test_inference_check_follows_key_policy_and_checks_the_same_sandbox(self):
        terraform = (ROOT / "ai-maintenance-provisioning.tf").read_text()
        check = terraform.split('resource "terraform_data" "ai_maintenance_verify"', 1)[1]
        self.assertIn("depends_on = [oci_identity_policy.ai_maintenance_inference]", check)
        self.assertIn("ai_maintenance_operator    = local.controller_username", terraform)
        self.assertIn("ansible-playbook -i localhost, site.yml -e @settings.json --tags ai_maintenance_verify", check)
        play = yaml.safe_load((ROOT / "playbooks/ai-cluster-maintenance.yml").read_text())[0]
        verify = next(task for task in play["tasks"] if task.get("register") == "grok_readiness")
        self.assertEqual(verify["tags"], ["never", "ai_maintenance_verify"])
        self.assertEqual(verify["become_user"], "{{ ai_maintenance_operator | default('opc') }}")
        self.assertIn("exec grok --check", verify["ansible.builtin.command"]["argv"][-1])
        self.assertEqual(verify["until"], "grok_readiness.rc == 0")
        launcher = render("hpc-grok.py.j2")
        self.assertIn('*cli_args, "--model", "grok-4.7", "-p"', launcher)
        self.assertIn('READY_REPLY not in result.stdout', launcher)


class KeyManagementTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = Path(sandbox.name)
        (self.home / "key-state").mkdir()
        self.cache = self.home / "key-state/oci-api-key.json"
        self.settings = json.loads(render("genai-settings.json.j2"))
        self.client = Mock()
        self.sdk = ModuleType("oci")
        self.sdk.auth = SimpleNamespace(signers=SimpleNamespace(InstancePrincipalsSecurityTokenSigner=Mock()))
        self.sdk.generative_ai = SimpleNamespace(GenerativeAiClient=Mock(return_value=self.client), models=Mock())
        self.sdk.retry = SimpleNamespace(DEFAULT_RETRY_STRATEGY=object())
        self.launcher = {}
        code = compile(render("hpc-grok.py.j2", ai_maintenance_install=str(self.home)), "<hpc-grok>", "exec")
        with patch.dict(sys.modules, oci=self.sdk):
            exec(code, self.launcher)

        self.metadata = SimpleNamespace(id="key-1", display_name=self.settings["key_name"])
        self.key = SimpleNamespace(
            key_name="grok-build", key="example-test-token",
            time_expiry=datetime.now(timezone.utc) + timedelta(days=30),
        )
        response = SimpleNamespace(data=SimpleNamespace(id=self.metadata.id, keys=[self.key]))
        self.client.create_api_key.return_value = response
        self.client.renew_api_key.return_value = response
        self.list_keys = Mock()
        self.launcher["list_matching_keys"] = self.list_keys

    def test_default_and_hpc_alias_use_only_fixed_profile_and_retain_cost(self):
        self.sdk.exceptions = SimpleNamespace(ServiceError=Exception, RequestException=Exception)
        args = ["--sandbox", "off", "--tools", "read_file,run_terminal_cmd,grep,list_dir,ask_user_question",
                "--disallowed-tools", "search_tool,use_tool"]
        self.assertTrue(self.launcher["interactive_session"](args))
        self.assertFalse(self.launcher["interactive_session"](["--sandbox", "off"]))
        self.assertFalse(self.launcher["interactive_session"](["--sandbox", "off", "inspect", "--json"]))
        run = Mock(return_value=SimpleNamespace(returncode=0))
        for action in ([], ["--hpc"]):
            run.reset_mock()
            with self.subTest(action=action), patch.object(sys, "argv", ["hpc-grok", *action]), \
                    patch("os.geteuid", return_value=0), patch("os.umask"), \
                    patch.dict(self.launcher, run_isolated_cli=run, managed_key=Mock(return_value=("test", False))):
                self.launcher["SETTINGS"].write_text(json.dumps(self.settings))
                with self.assertRaises(SystemExit) as result:
                    self.launcher["main"]()
                self.assertEqual(result.exception.code, 0)
                run.assert_called_once_with("test", args)
                sys.argv.append("/tmp/other.md")
                with self.assertRaises(SystemExit):
                    self.launcher["main"]()
                run.assert_called_once()

    def test_default_update_only_renders_launcher(self):
        tasks = yaml.safe_load((ROLE / "tasks/grok.yml").read_text())
        runtime, launcher = [t for t in tasks if "ai_maintenance_hpc_default" in t.get("tags", [])]
        self.assertIn("ai_maintenance_python", runtime["ansible.builtin.set_fact"])
        self.assertEqual(launcher["ansible.builtin.template"]["dest"], "/usr/local/bin/hpc-grok")
        self.assertTrue(launcher["ansible.builtin.template"]["backup"])

    def test_cost_does_not_prepare_credentials_or_launch_grok(self):
        with patch.object(sys, "argv", ["hpc-grok", "--cost"]), \
                patch("os.geteuid", return_value=0), \
                patch.object(self.launcher["pwd"], "getpwnam", return_value=SimpleNamespace(pw_uid=123, pw_gid=456)), \
                patch("subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
            with self.assertRaises(SystemExit) as result:
                self.launcher["main"]()
        self.assertEqual(result.exception.code, 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["user"], 123)
        self.assertEqual(run.call_args.args[0][-2], str(self.home / "oci-cost.py"))
        self.sdk.generative_ai.GenerativeAiClient.assert_not_called()

    def test_grok_on_path_uses_the_existing_sudo_launcher(self):
        with patch.object(sys, "argv", ["/usr/local/bin/grok", "--inspect"]), \
                patch("os.geteuid", return_value=1000), \
                patch("os.execv", side_effect=SystemExit(0)) as execute:
            with self.assertRaises(SystemExit) as result:
                self.launcher["main"]()
        self.assertEqual(result.exception.code, 0)
        execute.assert_called_once_with(
            "/usr/bin/sudo", ["sudo", "-n", "--", "/usr/local/bin/hpc-grok", "--inspect"]
        )

    def test_key_creation_and_cached_launch(self):
        self.list_keys.side_effect = [[], [self.metadata]]
        self.assertEqual(self.launcher["managed_key"](self.settings, True), (self.key.key, True))
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.client.create_api_key.call_args.kwargs["opc_retry_token"], self.settings["key_name"])
        self.assertEqual(self.launcher["managed_key"](self.settings, False), (self.key.key, False))
        self.assertEqual(self.list_keys.call_count, 2)
        self.client.create_api_key.assert_called_once()

    def test_expired_key_renews_existing_identity(self):
        self.cache.write_text(json.dumps({
            "compartment_id": self.settings["compartment_id"],
            "key_name": self.settings["key_name"],
            "key_id": self.metadata.id,
            "secret": "expired",
            "expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        }))
        self.list_keys.return_value = [self.metadata]
        self.assertEqual(self.launcher["managed_key"](self.settings, False), (self.key.key, True))
        self.assertEqual(self.client.renew_api_key.call_args.args[0], self.metadata.id)
        self.client.create_api_key.assert_not_called()

    def test_ambiguous_names_do_not_mint_or_renew_keys(self):
        self.list_keys.return_value = [self.metadata, self.metadata]
        with self.assertRaisesRegex(RuntimeError, "Multiple matching"):
            self.launcher["managed_key"](self.settings, True)
        self.client.create_api_key.assert_not_called()
        self.client.renew_api_key.assert_not_called()


if __name__ == "__main__":
    unittest.main()
