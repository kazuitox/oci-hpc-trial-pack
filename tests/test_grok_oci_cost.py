"""Protect yen pricing, request deduplication, and session attribution."""
from decimal import Decimal
import json
import runpy
import time
import unittest

from tests.test_grok_skills import ROLE


module = runpy.run_path(str(ROLE / "files/oci-cost.py"))
Usage = module["Usage"]
price = json.loads((ROLE / "files/oci-cost-rates.json").read_text(),
                   parse_float=Decimal, parse_int=Decimal)


class GrokOciCostTests(unittest.TestCase):
    def test_prices_classified_per_request_and_deduplicated(self):
        usage = Usage(price)
        now = time.time_ns()
        first = {"event.name": "grok_code.api_request", "session.id": "a", "event.sequence": 1,
                 "model": "xai.grok-4.7", "input_tokens": 10_000, "cache_read_tokens": 2_000,
                 "output_tokens": 1_000, "reasoning_tokens": 500}
        usage.record(first, now)
        usage.record(first, now)
        usage.record({**first, "event.sequence": 2, "input_tokens": 200_000}, now)
        usage.record({**first, "session.id": "b"}, now)
        usage.record({"event.name": "grok_code.user_prompt", "command_name": "/oci-cost",
                      "session.id": "a", "event.sequence": 3}, now)
        self.assertEqual(usage.report(), {
            "status": "ok", "estimated_jpy": "¥128.50", "input_jpy": "¥125.24",
            "cached_input_jpy": "¥0.47", "output_jpy": "¥2.79", "usage_events": 2,
            "tokens": {"uncached_input": 206_000, "cached_input": 4_000, "output": 2_000,
                       "total": 212_000},
            "source": "grok_code.api_request", "price_date": "2026-12-10",
        })
        usage.record({"event.name": "grok_code.user_prompt", "session.id": "b",
                      "event.sequence": 4}, now + 1)
        self.assertEqual(usage.report()["status"], "waiting_for_session")

    def test_incomplete_usage_never_appears_as_complete_or_zero(self):
        usage = Usage(price)
        now = time.time_ns()
        prompt = {"event.name": "grok_code.user_prompt", "command_name": "user:oci-cost",
                  "session.id": "a", "event.sequence": 4}
        usage.record(prompt, now)
        self.assertEqual(usage.report()["status"], "usage_unavailable")
        request = {"event.name": "grok_code.api_request", "session.id": "a",
                   "event.sequence": 1, "model": "grok-4.7", "input_tokens": 1, "output_tokens": 1}
        usage.record(request, now)
        usage.record({**request, "event.sequence": 2, "cache_read_tokens": 0}, now)
        report = usage.report()
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["estimated_jpy"], "¥0.01未満")
        self.assertEqual(report["usage_events"], 1)

    def test_local_snapshot_survives_exit_and_stores_no_prompts_or_identifiers(self):
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            cmd = [sys.executable, "-I", "-B", str(ROLE / "files/oci-cost.py"), directory]
            self.assertIn("記録がありません", subprocess.check_output(cmd, text=True))
            usage = Usage(price)
            event = {"event.name": "grok_code.api_request", "session.id": "private-id",
                     "event.sequence": 1, "model": "grok-4.7", "input_tokens": 68664,
                     "cache_read_tokens": 44800, "output_tokens": 525, "prompt": "private-text"}
            for _ in range(2):
                usage.record(event, time.time_ns())
            module["save_snapshot"](usage, home)
            path = home / "oci-cost-last.json"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("private", path.read_text())
            output = subprocess.check_output(cmd, text=True)
            self.assertIn("¥11.36", output)
            self.assertIn("使用量イベント 1件", output)
            self.assertNotIn("1 リクエスト", output)
            legacy = json.loads(path.read_text())
            legacy["requests"] = legacy.pop("usage_events")
            path.write_text(json.dumps(legacy))
            self.assertEqual(output, subprocess.check_output(cmd, text=True))
            for i in range(2, 23):
                usage.record({**event, "event.sequence": i}, time.time_ns())
            module["save_snapshot"](usage, home)
            result = json.loads(path.read_text())
            self.assertEqual(result["usage_events"], 22)
            self.assertEqual(len(result["rows"]), 20)
            usage.record({"event.name": "grok_code.user_prompt", "session.id": "new",
                          "event.sequence": 1}, time.time_ns())
            module["save_snapshot"](usage, home)
            self.assertIn("まだ取得", subprocess.check_output(cmd, text=True))
