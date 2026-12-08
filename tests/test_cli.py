"""End-to-end CLI tests using the shipped example scenarios."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from catalog_lock_validator.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples"


class CliExampleTests(unittest.TestCase):
    def run_cli(self, *args, json_output=True):
        cmd = [sys.executable, "-m", "catalog_lock_validator"]
        if json_output:
            cmd.append("--json")
        cmd.extend(str(arg) for arg in args)
        completed = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg="CLI failed:\nSTDOUT:\n{0}\nSTDERR:\n{1}".format(
                completed.stdout, completed.stderr
            ),
        )
        return completed

    def test_stale_cache_example_json_report(self):
        completed = self.run_cli(EXAMPLES / "stale_global_cache.json")
        report = json.loads(completed.stdout)
        self.assertIn("simulation_notice", report)
        self.assertEqual(report["summary"]["stale_cache_waits"], 2)
        self.assertEqual(report["summary"]["deadlock_candidates"], 0)
        refresh_targets = {
            (action["target_tx"], action["target"])
            for action in report["recovery_actions"]
            if action["action_type"] == "REFRESH_CACHE"
        }
        self.assertEqual(
            refresh_targets,
            {
                ("tx_ddl_orders", "global"),
                ("tx_ddl_invoices", "global"),
            },
        )
        owners = next(
            item
            for item in report["target_owners"]
            if item["target"] == "global"
        )
        self.assertEqual(owners["real_owner_count"], 0)

    def test_deadlock_example_reports_cross_db_escalation(self):
        completed = self.run_cli(
            EXAMPLES / "cross_db_escalation_deadlock.json"
        )
        report = json.loads(completed.stdout)
        self.assertEqual(report["summary"]["deadlock_candidates"], 1)
        candidate = report["deadlock_candidates"][0]
        self.assertTrue(candidate["cross_database"])
        self.assertTrue(candidate["escalation_involved"])
        self.assertEqual(candidate["victim"], "tx_beta")
        self.assertEqual(
            [a["action_type"] for a in report["recovery_actions"]],
            ["ABORT_TRANSACTION"],
        )

    def test_cross_database_wait_example_has_no_false_deadlock(self):
        completed = self.run_cli(EXAMPLES / "cross_database_wait.json")
        report = json.loads(completed.stdout)
        self.assertEqual(report["summary"]["cross_database_edges"], 2)
        self.assertEqual(report["summary"]["deadlock_candidates"], 0)
        self.assertEqual(report["recovery_actions"], [])

    def test_text_render_contains_simulation_notice_and_sections(self):
        completed = self.run_cli(
            EXAMPLES / "stale_global_cache.json", json_output=False
        )
        self.assertIn("simulation only", completed.stdout)
        self.assertIn("Real catalog lock owners", completed.stdout)
        self.assertIn("REFRESH_CACHE", completed.stdout)
        self.assertIn("tx_ddl_orders", completed.stdout)
        self.assertIn("STALE CACHE", completed.stdout)

    def test_text_render_for_deadlock_and_cross_wait_examples(self):
        deadlock_text = self.run_cli(
            EXAMPLES / "cross_db_escalation_deadlock.json",
            json_output=False,
        ).stdout
        self.assertIn("Deadlock candidates", deadlock_text)
        self.assertIn("tx_alpha -> tx_beta -> tx_alpha", deadlock_text)
        self.assertIn("escalation race", deadlock_text)
        self.assertIn("cross-database", deadlock_text)
        self.assertIn("victim: tx_beta", deadlock_text)
        self.assertIn("ABORT_TRANSACTION", deadlock_text)
        self.assertIn("lock_alpha_rel_share", deadlock_text)

        wait_text = self.run_cli(
            EXAMPLES / "cross_database_wait.json", json_output=False
        ).stdout
        self.assertIn("owners=1", wait_text)
        self.assertIn("CROSS-DATABASE (global_catalog)", wait_text)
        self.assertIn("(no cycle in the authoritative wait graph)", wait_text)
        self.assertIn("(no recovery action required)", wait_text)

    def test_cli_main_with_policy_override(self):
        output = []
        original_stdout = sys.stdout

        class FakeStdout:
            def write(self, text):
                output.append(text)

        sys.stdout = FakeStdout()  # type: ignore[assignment]
        try:
            exit_code = cli_main(
                [
                    "--json",
                    "--policy",
                    "oldest",
                    str(EXAMPLES / "cross_db_escalation_deadlock.json"),
                ]
            )
        finally:
            sys.stdout = original_stdout
        self.assertEqual(exit_code, 0)
        report = json.loads("".join(output))
        self.assertEqual(
            report["deadlock_candidates"][0]["victim"], "tx_alpha"
        )

    def test_missing_file_returns_error_code(self):
        exit_code = cli_main([str(REPO_ROOT / "does_not_exist.json")])
        self.assertEqual(exit_code, 2)

    def test_stdin_scenario_json(self):
        payload = json.dumps(
            {
                "databases": [{"database_id": "db1"}],
                "transactions": [{"tx_id": "tx1"}],
                "wait_edges": [
                    {"waiter": "tx1", "target": "global",
                     "mode": "access_share"}
                ],
            }
        )
        completed = subprocess.run(
            [sys.executable, "-m", "catalog_lock_validator", "-", "--json"],
            cwd=str(REPO_ROOT),
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0, msg=completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual(report["summary"]["wait_edges"], 1)


if __name__ == "__main__":
    unittest.main()
