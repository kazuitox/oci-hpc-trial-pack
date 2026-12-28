import ipaddress
import json
import re
import shlex
import subprocess
import unittest
from pathlib import Path

import jinja2
import yaml


ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "playbooks/roles/slurm"


def environment():
    result = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROLE / "templates")))
    result.filters["bool"] = lambda value: str(value).lower() in ("true", "1", "yes")
    result.filters["ipaddr"] = lambda value, operation: ipaddress.ip_network(value).num_addresses
    result.filters["to_nice_json"] = lambda value: json.dumps(value, indent=2)
    result.filters["quote"] = shlex.quote
    return result


def flatten_tasks(tasks):
    for task in tasks:
        yield task
        yield from flatten_tasks(task.get("block", []))


class SlurmUserTagsConfigurationTests(unittest.TestCase):
    def render_slurm(self, **changes):
        values = {
            "groups": {"controller": ["controller"], "slurm_backup": [], "login": []},
            "hostvars": {"controller": {"ansible_fqdn": "controller.example"}},
            "pyxis": False,
            "healthchecks": False,
            "sacct_limits": False,
            "slurm_nfs_path": "/mnt/cluster",
            "queues": [],
        }
        values.update(changes)
        return environment().get_template("slurm.conf.j2").render(**values)

    def test_flex_memory_for_future_nodes(self):
        def node(keyword, shape="VM.Standard.E5.Flex", **options):
            return dict(name=keyword + "-default", instance_keyword=keyword, shape=shape,
                        private_subnet="10.0.0.0/24", hyperthreading=True,
                        instance_pool_ocpus=2, **options)

        nodes = [
            node("hpc", instance_pool_custom_memory=True, instance_pool_memory=16),
            node("auto", "VM.Standard.E6.Flex", instance_pool_custom_memory="false",
                 instance_pool_memory=4),
            node("arm", "VM.Standard.A1.Flex", instance_pool_custom_memory="true",
                 instance_pool_memory="2"),
            node("legacy"),
            node("unset", instance_pool_custom_memory=None),
            node("dense", "VM.DenseIO.E4.Flex", instance_pool_custom_memory=False),
            node("missing", instance_pool_custom_memory=True),
            node("fixed", "BM.Standard2.52", instance_pool_custom_memory=True,
                 instance_pool_memory=16),
        ]
        rendered = self.render_slurm(queues=[dict(name="compute", default=True, instance_types=nodes)])
        lines = [line for line in rendered.splitlines() if line.startswith("NodeName=compute-")]
        self.assertEqual(len(lines), len(nodes))
        self.assertIn("CoresPerSocket=2 ThreadsPerCore=2", lines[0])
        self.assertIn("State=FUTURE Features=VM.Standard.E5.Flex,hpc-default", lines[0])
        self.assertIn(" RealMemory=14745 ", lines[0])
        self.assertLess(14745, 16131996 // 1024)  # results6 T05 MemTotal
        self.assertIn(" RealMemory=29491 ", lines[1])
        self.assertIn("ThreadsPerCore=1", lines[2])
        self.assertIn(" RealMemory=1024 ", lines[2])
        for line in lines[3:]:
            self.assertNotIn("RealMemory=", line)
        self.assertIn("SelectTypeParameters=CR_Core\n", rendered)

    def test_enabled_by_default_without_other_prologs(self):
        rendered = self.render_slurm()
        self.assertIn("Prolog=/etc/slurm/prolog.d/*", rendered)
        self.assertIn("Epilog=/etc/slurm/epilog.d/oci-user-tags.sh", rendered)
        self.assertIn("PrologFlags=contain", rendered)
        self.assertNotIn("PrologSlurmctld=", rendered)

    def test_disable_preserves_existing_prologs_and_contain(self):
        for pyxis, healthchecks in [(False, False), (True, False), (False, True), (True, True)]:
            with self.subTest(pyxis=pyxis, healthchecks=healthchecks):
                rendered = self.render_slurm(
                    slurm_user_tags_enabled=False, pyxis=pyxis, healthchecks=healthchecks
                )
                self.assertEqual("Prolog=/etc/slurm/prolog.d/*" in rendered, pyxis or healthchecks)
                self.assertNotIn("Epilog=", rendered)
                self.assertIn("PrologFlags=contain", rendered)
                if healthchecks:
                    self.assertIn("HealthCheckProgram=/etc/slurm/prolog.d/healthchecks.sh", rendered)

    def test_config_matches_runtime_contract_and_only_user_tag(self):
        rendered = environment().get_template("oci-user-tags.json.j2").render(
            slurm_user_tags_enabled=True,
            slurm_user_tags_state_dir="/mnt/shared cluster/oci-user-tags",
            slurm_user_tags_local_cache_dir="/var/lib/slurm-oci-user-tags",
            slurm_exec="/usr",
        )
        config = json.loads(rendered)
        self.assertTrue(config["enabled"])
        self.assertEqual(config["state_dir"], "/mnt/shared cluster/oci-user-tags")
        self.assertEqual(config["local_state_dir"], "/var/lib/slurm-oci-user-tags")
        self.assertEqual(config["tag_namespace"], "hpc-cost")
        self.assertEqual(config["tag_key"], "User")
        self.assertEqual(config["management_value"], "Management")
        self.assertEqual(config["oci_cli"], "/opt/slurm-oci-user-tags/venv/bin/oci")
        self.assertNotIn("job_tag", config)

    def test_scheduler_binary_path_matches_each_os_slurm_installation(self):
        for variables_file, expected_path in (
            ("el_vars.yml", "/usr/bin"),
            ("ubuntu_vars.yml", "/usr/local/bin"),
        ):
            with self.subTest(variables_file=variables_file):
                os_variables = yaml.safe_load((ROLE / "vars" / variables_file).read_text())
                rendered = environment().get_template("oci-user-tags.json.j2").render(
                    slurm_user_tags_enabled=True,
                    slurm_user_tags_state_dir="/mnt/cluster/oci-user-tags",
                    slurm_user_tags_local_cache_dir="/var/lib/slurm-oci-user-tags",
                    **os_variables,
                )
                config = json.loads(rendered)
                self.assertEqual(config["slurm_bin_dir"], expected_path)

    def test_accounting_wrapper_reports_failure_without_failing_job(self):
        for mode in ("prolog", "epilog"):
            wrapper = environment().get_template("oci-user-tags-hook.sh.j2").render(
                item=mode, slurm_conf_path="/etc/slurm"
            )
            # The command stub represents a timeout or a failed local record write.
            wrapper = re.sub(r"^/usr/bin/timeout .*", "(exit 124)", wrapper, flags=re.MULTILINE)
            result = subprocess.run(["/bin/sh"], input=wrapper, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0)
            self.assertIn("deferred (status=124)", result.stderr)

    def test_deployment_protects_state_and_preserves_unrelated_hooks(self):
        tasks = list(flatten_tasks(yaml.safe_load((ROLE / "tasks/user_tags.yml").read_text())))
        config = next(task for task in tasks if task["name"] == "Write protected Slurm user tag configuration")
        self.assertEqual(config["ansible.builtin.template"]["mode"], "0600")
        self.assertEqual(config["ansible.builtin.template"]["owner"], "root")
        shared = next(task for task in tasks if task["name"] == "Create protected shared Slurm user tag state directory")
        self.assertTrue(shared["run_once"])
        self.assertEqual(shared["ansible.builtin.file"]["mode"], "0700")
        removal = next(task for task in tasks if task["name"] == "Remove disabled Slurm user tag integration only")
        self.assertTrue(all("oci-user-tags" in path for path in removal["loop"]))
        self.assertNotIn("{{ slurm_user_tags_state_dir }}", removal["loop"])
        registration = next(task for task in tasks if task["name"] == "Register compute node before Slurm starts accepting jobs")
        self.assertIn("3s", registration["ansible.builtin.command"]["argv"])
        self.assertFalse(registration["failed_when"])
        for path in ("tasks/common.yml", "tasks/lite_common.yml"):
            self.assertIn("include_tasks: user_tags.yml", (ROLE / path).read_text())

    def test_controller_worker_is_bounded_and_uses_trusted_path(self):
        service = environment().get_template("systemd/slurm-oci-user-tags.service.j2").render(
            slurm_user_tags_state_dir="/mnt/cluster/oci-user-tags", slurm_conf_path="/etc/slurm"
        )
        timer = (ROLE / "templates/systemd/slurm-oci-user-tags.timer.j2").read_text()
        self.assertIn("User=root", service)
        self.assertIn("UMask=0077", service)
        self.assertIn("TimeoutStartSec=60s", service)
        self.assertIn("KillMode=control-group", service)
        self.assertIn("reconcile --config /etc/slurm/oci-user-tags.json", service)
        self.assertNotIn("/home/", service)
        self.assertIn("OnUnitInactiveSec=5s", timer)

    def test_cli_is_installed_in_root_owned_environment_on_both_controllers(self):
        tasks = list(flatten_tasks(yaml.safe_load((ROLE / "tasks/user_tags.yml").read_text())))
        controller_block = next(task for task in tasks if task["name"] == "Install controller Slurm user tag worker")
        self.assertIn("'controller' in group_names", controller_block["when"])
        self.assertIn("'slurm_backup' in group_names", controller_block["when"])
        cli_directory = next(task for task in tasks if task["name"] == "Create root-owned controller OCI CLI directory")
        self.assertEqual(cli_directory["ansible.builtin.file"]["path"], "/opt/slurm-oci-user-tags")
        self.assertEqual(cli_directory["ansible.builtin.file"]["owner"], "root")
        self.assertEqual(cli_directory["ansible.builtin.file"]["mode"], "0700")
        install = next(task for task in tasks if task["name"] == "Install OCI CLI in protected controller environment")
        self.assertTrue(install["become"])
        self.assertEqual(install["ansible.builtin.pip"]["executable"], "/opt/slurm-oci-user-tags/venv/bin/pip")
        self.assertEqual(install["environment"]["PIP_USER"], "false")
        verify = next(task for task in tasks if task["name"] == "Verify isolated controller OCI CLI starts")
        self.assertNotIn("failed_when", verify)

    def test_flag_reaches_initial_ha_and_autoscaling_inventory(self):
        for filename in ("controller.tf", "slurm_ha.tf"):
            source = (ROOT / filename).read_text()
            self.assertEqual(source.count("slurm_user_tags_enabled = var.slurm && var.cost_tags_enabled && var.slurm_user_tags_enabled,"), 2)
            self.assertEqual(source.count("slurm_user_tags_enabled = tostring(var.slurm && var.cost_tags_enabled && var.slurm_user_tags_enabled)"), 2)
        for filename in ("inventory.tpl", "autoscaling/tf_init/inventory.tpl"):
            self.assertIn("slurm_user_tags_enabled=${slurm_user_tags_enabled}", (ROOT / filename).read_text())
        self.assertIn(
            "slurm_user_tags_enabled = var.slurm && var.cost_tags_enabled && var.slurm_user_tags_enabled,",
            (ROOT / "autoscaling/tf_init/controller_update.tf").read_text(),
        )
        self.assertIn('variable "slurm_user_tags_enabled"', (ROOT / "conf/variables.tpl").read_text())
        schema = yaml.safe_load((ROOT / "schema.yaml").read_text())
        self.assertTrue(schema["variables"]["slurm_user_tags_enabled"]["default"])
        defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
        self.assertTrue(defaults["slurm_user_tags_enabled"])

    def test_defined_tag_definition_uses_target_compartment_and_static_values(self):
        source = (ROOT / "cost-tags.tf").read_text()
        namespace = source.split('resource "oci_identity_tag_namespace" "hpc_cost" {', 1)[1].split("\n}", 1)[0]
        tag = source.split('resource "oci_identity_tag" "hpc_cost_user" {', 1)[1].split("\n}", 1)[0]
        self.assertRegex(namespace, r"compartment_id\s*=\s*var.targetCompartment")
        self.assertRegex(namespace, r'name\s*=\s*"hpc-cost"')
        self.assertRegex(tag, r'name\s*=\s*"User"')
        self.assertRegex(tag, r"tag_namespace_id\s*=\s*oci_identity_tag_namespace.hpc_cost\[0\].id")
        for definition in (namespace, tag):
            self.assertRegex(definition, r"provider\s*=\s*oci.home")
            self.assertRegex(definition, r'description\s*=\s*"[A-Za-z][^"\n]+"')
            self.assertRegex(definition, r"count\s*=\s*var.cost_tags_enabled \? 1 : 0")
            self.assertIn("prevent_destroy = true", definition)
            self.assertNotIn("slurm_user_tags_enabled", definition)
        # No enum restrictions: newly created Slurm users must work immediately.
        self.assertNotRegex(tag, r"\bvalidator\s*\{")

    def test_initial_and_dynamic_nodes_use_the_same_defined_tag(self):
        initial = (ROOT / "cost-tags.tf").read_text()
        self.assertIn('${oci_identity_tag_namespace.hpc_cost[0].name}.${oci_identity_tag.hpc_cost_user[0].name}', initial)
        self.assertRegex(initial, r"user_cost_tags\s*=\s*var.cost_tags_enabled \? \{\s*\(local.user_cost_tag_key\)\s*=\s*var.tags\s*\}")
        dynamic = (ROOT / "autoscaling/tf_init/cost-tags.tf").read_text()
        self.assertRegex(dynamic, r'user_cost_tags\s*=\s*var.cost_tags_enabled \? \{\s*"hpc-cost.User"\s*=\s*var.tags\s*\}')
        self.assertNotIn('resource "oci_identity_', dynamic)
        for base in (ROOT, ROOT / "autoscaling/tf_init"):
            for filename in (
                "compute-nodes.tf", "compute-cluster.tf", "cluster-network.tf",
                "instance-pool.tf", "cluster-network-configuration.tf",
                "instance-pool-configuration.tf",
            ):
                with self.subTest(base=base.name, filename=filename):
                    source = (base / filename).read_text()
                    self.assertRegex(source, r"defined_tags\s*=\s*local.user_cost_tags")
                    self.assertNotRegex(source, r'"user"\s*=\s*var.tags')
                    if filename.endswith("configuration.tf"):
                        launch = source.split("launch_details {", 1)[1]
                        self.assertRegex(launch, r"defined_tags\s*=\s*local.user_cost_tags")
                        # Launch tags replace the immutable configuration. A
                        # pool still using the old one prevents its deletion.
                        self.assertRegex(source, r"lifecycle\s*\{\s*(?:#[^\n]*\n\s*)?create_before_destroy\s*=\s*true")

    def test_terraform_preserves_runtime_defined_tag_changes_only_for_user(self):
        for filename in ("compute-nodes.tf", "autoscaling/tf_init/compute-nodes.tf"):
            with self.subTest(filename=filename):
                source = (ROOT / filename).read_text()
                ignored = source.split("ignore_changes = [", 1)[1].split("\n    ]", 1)[0]
                self.assertIn('defined_tags["hpc-cost.User"]', ignored)
                self.assertNotRegex(ignored, r"(?m)^\s*defined_tags\s*,")
                self.assertNotIn('freeform_tags["user"]', ignored)

    def test_defined_tag_migration_redeploys_both_controllers_and_playbooks(self):
        for filename in ("controller.tf", "slurm_ha.tf"):
            source = (ROOT / filename).read_text()
            # The file-copy resource and Ansible resource must both rerun, and
            # wait for the tag definition through the local value's reference.
            self.assertEqual(len(re.findall(r"user_cost_tag_key\s*=\s*local.user_cost_tag_key", source)), 2)

    def test_home_region_discovery_only_for_enabled_features(self):
        data = (ROOT / "data.tf").read_text()
        for kind, name in (("oci_identity_tenancy", "tenancy"), ("oci_identity_regions", "regions")):
            block = data.split('data "{}" "{}" {{'.format(kind, name), 1)[1].split("}", 1)[0]
            self.assertRegex(block, r"count\s*=\s*local.needs_home_region \? 1 : 0")
        local = (ROOT / "locals.tf").read_text()
        self.assertIn("local.needs_home_region ? local.region_map[data.oci_identity_tenancy.tenancy[0].home_region_key] : var.region", local)
        self.assertIn("var.cost_tags_enabled || var.create_iam_policy_dynamic_group || var.slurm_job_notifications_enabled", local)

    def test_cost_flag_reaches_every_launch_and_inventory_path(self):
        schema = yaml.safe_load((ROOT / "schema.yaml").read_text())
        self.assertTrue(schema["variables"]["cost_tags_enabled"]["default"])
        basic = next(group for group in schema["variableGroups"] if group["title"] == "基本設定")
        self.assertIn("${cost_tags_enabled}", basic["variables"])
        self.assertNotIn("visible", schema["variables"]["cost_tags_enabled"])
        self.assertIn("${cost_tags_enabled}", schema["variables"]["slurm_user_tags_enabled"]["visible"]["and"])
        for filename in ("controller.tf", "slurm_ha.tf"):
            source = (ROOT / filename).read_text()
            self.assertEqual(source.count("cost_tags_enabled = var.cost_tags_enabled,"), 2)
            self.assertEqual(source.count("cost_tags_enabled      = tostring(var.cost_tags_enabled)"), 2)
        for filename in ("inventory.tpl", "autoscaling/tf_init/inventory.tpl"):
            self.assertIn("cost_tags_enabled=${cost_tags_enabled}", (ROOT / filename).read_text())
        self.assertIn('default = ${cost_tags_enabled}', (ROOT / "conf/variables.tpl").read_text())
        self.assertIn("cost_tags_enabled = var.cost_tags_enabled,", (ROOT / "autoscaling/tf_init/controller_update.tf").read_text())
        resize = (ROOT / "bin/resize.py").read_text()
        self.assertIn('current_inventory, "cost_tags_enabled", "true"', resize)
        definitions = (ROOT / "cost-tags.tf").read_text()
        for resource in ("oci_identity_tag_namespace.hpc_cost", "oci_identity_tag.hpc_cost_user"):
            self.assertIn("from = " + resource, definitions)
            self.assertIn("to   = " + resource + "[0]", definitions)
        self.assertRegex(definitions, r'user_cost_tags[^\n]+: \{\}')
        self.assertRegex((ROOT / "autoscaling/tf_init/cost-tags.tf").read_text(), r'user_cost_tags[^\n]+: \{\}')

    def test_controller_and_autoscaling_share_the_selected_slurm_state_path(self):
        for filename in ("controller.tf", "slurm_ha.tf"):
            source = (ROOT / filename).read_text()
            path_selections = re.findall(
                r"slurm_nfs_path\s*=\s*var\.(\w+)\s*\?\s*var\.(\w+)\s*:\s*var\.(\w+)",
                source,
            )
            # First selection renders the initial inventory; the second writes
            # the variable template inherited by every autoscaling cluster.
            self.assertEqual(len(path_selections), 2)
            for add_nfs, slurm_nfs in ((False, False), (True, False), (True, True)):
                with self.subTest(filename=filename, add_nfs=add_nfs, slurm_nfs=slurm_nfs):
                    variables = {
                        "add_nfs": add_nfs,
                        "slurm_nfs": slurm_nfs,
                        "cluster_nfs_path": "/nfs/cluster",
                        "nfs_source_path": "/share",
                    }
                    selected = [
                        variables[yes] if variables[condition] else variables[no]
                        for condition, yes, no in path_selections
                    ]
                    expected = "/share" if slurm_nfs else "/nfs/cluster"
                    self.assertEqual(selected, [expected, expected])
        self.assertIn(
            'variable "slurm_nfs_path" { default = "${slurm_nfs_path}" }',
            (ROOT / "conf/variables.tpl").read_text(),
        )
        self.assertIn(
            "slurm_nfs_path = var.slurm_nfs_path,",
            (ROOT / "autoscaling/tf_init/controller_update.tf").read_text(),
        )
        self.assertIn(
            "slurm_nfs_path = ${slurm_nfs_path}",
            (ROOT / "autoscaling/tf_init/inventory.tpl").read_text(),
        )


if __name__ == "__main__":
    unittest.main()
