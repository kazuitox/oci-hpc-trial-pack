"""Keep installed guidance usable without access to the source checkout."""
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "playbooks/roles/ai-cluster-maintenance"
HEALTH = ROLE / "files/health-workspace/.grok/skills/oci-hpc-health"
COST = HEALTH.with_name("oci-cost")
DEV = ROOT / ".grok/skills/oci-hpc-maintainer"


class GrokSkills(unittest.TestCase):
    def test_invocation_and_local_references(self):
        for skill, boundary in [(HEALTH, HEALTH), (COST, COST), (DEV, ROOT)]:
            entry = (skill / "SKILL.md").read_text()
            meta = yaml.safe_load(entry.split("---", 2)[1])
            self.assertEqual(meta["name"], skill.name)
            self.assertIs(meta["user-invocable"], True)
            for page in skill.rglob("*.md"):
                for link in re.findall(r"\]\(([^)]+)\)", page.read_text()):
                    target = (page.parent / link).resolve()
                    self.assertTrue(target.is_relative_to(boundary), link)
                    self.assertTrue(target.is_file(), link)
            if skill != COST:
                for guide in ("repository.md", "support.md"):
                    self.assertIn("references/" + guide, entry)

    def test_source_and_test_paths_per_topic(self):
        guide = (HEALTH / "references/repository.md").read_text()
        rows = [line for line in guide.splitlines() if line.startswith("| ")][1:]
        self.assertTrue(rows)
        for row in rows:
            _, topic, source, tests, _ = row.split("|")
            for column in (source, tests):
                paths = re.findall(r"`([^`]+)`", column)
                self.assertTrue(paths, topic)
                for path in paths:
                    self.assertTrue((ROOT / path).exists(), path)
            self.assertIn("tests/test_", tests)

    def test_controller_receives_diagnostic_and_cost_skills(self):
        folder = HEALTH.parent
        self.assertEqual({p.parent.name for p in folder.glob("*/SKILL.md")},
                         {"oci-hpc-health", "oci-cost"})
        collector = (ROLE / "tasks/collector.yml").read_text()
        guide = (HEALTH / "references/diagnostic-harness.md").read_text()
        self.assertIn("/usr/local/bin/oci-hpc-health-snapshot", collector)
        self.assertIn("/usr/local/bin/oci-hpc-health-snapshot", guide)

    def test_brief_update_is_scoped_and_daily_query_is_direct(self):
        agent = (ROLE / "files/oci-hpc.md").read_text()
        self.assertEqual(agent.count("current_status.py --brief"), 1)
        self.assertIn("1回実行", agent)
        self.assertIn("oci-hpc-health/SKILL.md", agent)
        self.assertIn("usage_events", (COST / "SKILL.md").read_text())
        tasks = yaml.safe_load((ROLE / "tasks/grok.yml").read_text())
        update, = [t for t in tasks if "ai_maintenance_brief_update" in t.get("tags", [])]
        self.assertEqual(len(update["loop"]), 6)
        for item in update["loop"]:
            self.assertTrue((ROLE / "files" / item["src"]).is_file())
            self.assertNotIn("config.toml", item["dest"])
