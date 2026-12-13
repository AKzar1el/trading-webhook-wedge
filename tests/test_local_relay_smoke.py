"""Exercise custom regression suites through the disposable real HTTP server."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class LocalRelaySmokeTests(unittest.TestCase):
    def run_suite(self, directory, entries, *args):
        root = Path(directory)
        (root / "suite.json").write_text(json.dumps(entries), encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "local_relay_smoke.py"),
             "--suite-file", "suite.json", *args], cwd=root,
            capture_output=True, text=True, timeout=60, check=False,
            env={**os.environ, "WEDGE_API_KEY": "private-test-key",
                 "WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1"},
        )

    def test_custom_suite_reports_pass_and_mismatch_without_fixture_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "alert.json").write_text(json.dumps({
                "engine": "mt5", "symbol": "EURUSD", "action": "buy", "volume": 0.1,
                "magic_number": 123,
            }), encoding="utf-8")
            expected = {"platform": "MT5", "details": {
                "mock": True, "symbol": "EURUSD", "action": "buy", "volume": 0.1,
                "magic_number": "123",
            }}
            (root / "pass.json").write_text(json.dumps(expected), encoding="utf-8")
            expected["details"]["symbol"] = "PRIVATE_SYMBOL"
            (root / "fail.json").write_text(json.dumps(expected), encoding="utf-8")
            passing = {"name": "private-case-name", "alert": "alert.json", "expect": "pass.json"}
            failing = {"name": "mismatch", "alert": "alert.json", "expect": "fail.json"}

            result = self.run_suite(directory, [passing])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "status": "passed", "transport": "local_http", "preflight": "passed",
                "suite_passed": 1, "suite_failed": 0, "failed_cases": [],
            })
            result = self.run_suite(directory, [passing, failing])
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "status": "failed", "transport": "local_http", "preflight": "passed",
                "suite_passed": 1, "suite_failed": 1, "failed_cases": [2],
            })
            for private in ("private-case-name", "PRIVATE_SYMBOL", "EURUSD", "private-test-key"):
                self.assertNotIn(private, result.stdout + result.stderr)

            result = self.run_suite(directory, [passing, failing], "--junit")
            self.assertEqual(result.returncode, 1, result.stderr)
            report = ET.fromstring(result.stdout)
            self.assertEqual((report.get("tests"), report.get("failures"), report.get("errors")),
                             ("2", "1", "0"))
            cases = report.findall("testcase")
            self.assertEqual([case.get("name") for case in cases], ["case-01", "case-02"])
            self.assertIsNone(cases[0].find("failure"))
            self.assertIsNotNone(cases[1].find("failure"))
            for private in ("private-case-name", "PRIVATE_SYMBOL", "EURUSD", "private-test-key"):
                self.assertNotIn(private, result.stdout + result.stderr)

    def test_invalid_suite_exits_nonzero_without_leaking_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_suite(directory, [{"name": "private-case-name"}])
        self.assertEqual(result.returncode, 1)
        self.assertIn("suite", result.stderr.lower())
        self.assertNotIn("private-case-name", result.stdout + result.stderr)
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_suite(directory, [{"name": "private-case-name"}], "--junit")
        self.assertEqual(result.returncode, 1)
        report = ET.fromstring(result.stdout)
        self.assertEqual((report.get("tests"), report.get("failures"), report.get("errors")),
                         ("1", "0", "1"))
        self.assertIsNotNone(report.find("testcase/error"))
        self.assertNotIn("private-case-name", result.stdout + result.stderr)

    def test_disposable_http_migration_comparison(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            valid = b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":1}'
            (root / "private-valid.json").write_bytes(valid)
            (root / "private-changed.json").write_bytes(valid.replace(b'"volume":1', b'"volume":2'))
            (root / "private-rejected.json").write_bytes(b'{"engine":"mt5","engine":"private"}')
            manifest = root / "private-manifest.json"
            entries = [{"before": "private-valid.json", "after": name} for name in (
                "private-valid.json", "private-changed.json", "private-rejected.json",
                "private-missing.json",
            )]

            def run(subset, *args):
                manifest.write_text(json.dumps(subset), encoding="utf-8")
                original = {p.name: p.read_bytes() for p in root.iterdir()}
                result = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "local_relay_smoke.py"),
                     "--compare-manifest", manifest.name, *args], cwd=root,
                    capture_output=True, text=True, timeout=60, check=False,
                    env={**os.environ, "WEDGE_API_KEY": "private-test-key",
                         "WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1"},
                )
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, original)
                for private in ("private-symbol", "private-manifest", "private-valid",
                                "private-changed", "private-rejected", "private-missing",
                                "private-test-key"):
                    self.assertNotIn(private, (result.stdout + result.stderr).lower())
                return result

            for subset, code, counts in (
                (entries[:1], 0, (1, 0, 0)),
                (entries[:2], 2, (1, 1, 0)),
                (entries, 1, (1, 1, 2)),
            ):
                with self.subTest(code=code):
                    result = run(subset)
                    self.assertEqual(result.returncode, code, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual(report["transport"], "local_http")
                    self.assertEqual(report["preflight"], "passed")
                    self.assertEqual(report["counts"], dict(zip(
                        ("matched", "mismatched", "needs_review"), counts)))
                    self.assertEqual(len(report["pairs"]), len(subset))
                    if len(subset) >= 2:
                        self.assertEqual(report["pairs"][1]["mismatched_fields"], ["volume"])
                    if code == 1:
                        self.assertEqual(report["pairs"][2]["review_sides"], {"after": {
                            "status": "rejected", "http_status": 422,
                            "reason": "validation_rejected", "issue_count": 1, "fields": [],
                        }})
                        self.assertEqual(report["pairs"][3]["review_sides"], {"after": {
                            "status": "failed", "reason": "invalid_fixture",
                        }})

            result = run(entries, "--junit")
            self.assertEqual(result.returncode, 1, result.stderr)
            suite = ET.fromstring(result.stdout)
            self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")),
                             ("4", "1", "2"))
            result = run([], "--junit")
            self.assertEqual(result.returncode, 1, result.stderr)
            suite = ET.fromstring(result.stdout)
            self.assertEqual(suite.find("testcase").get("name"), "comparison-setup")
            self.assertIsNotNone(suite.find("testcase/error"))

    def test_disposable_http_raw_alert_inspection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            valid = root / "private-valid.json"
            rejected = root / "private-rejected.json"
            invalid_body = root / "private-body.json"
            valid.write_bytes(b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":12345}')
            rejected.write_bytes(b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":-1}')
            invalid_body.write_bytes(b'\xff')
            original = {p.name: p.read_bytes() for p in root.iterdir()}

            def run(paths):
                args = [sys.executable, "-B", str(ROOT / "local_relay_smoke.py")]
                for path in paths:
                    args.extend(("--inspect-alert-file", path.name))
                result = subprocess.run(
                    args, cwd=root, capture_output=True, text=True, timeout=60, check=False,
                    env={**os.environ, "WEDGE_API_KEY": "private-test-key",
                         "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                         "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""},
                )
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, original)
                for private in ("private-symbol", "12345", "private-valid", "private-rejected",
                                "private-body", "private-missing", "private-test-key", "request_id"):
                    self.assertNotIn(private, (result.stdout + result.stderr).lower())
                return result

            result = run([valid])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "report_format": "redacted_inspection_summary", "status": "passed",
                "simulated": 1, "rejected": 0, "failed": 0, "transport": "local_http",
                "preflight": "passed", "alerts": [
                    {"index": 1, "status": "simulated", "http_status": 200, "platform": "MT5"},
                ],
            })
            result = run([rejected, root / "private-missing.json", invalid_body, valid])
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "report_format": "redacted_inspection_summary", "status": "needs_review",
                "simulated": 1, "rejected": 2, "failed": 1, "transport": "local_http",
                "preflight": "passed", "alerts": [
                    {"index": 1, "status": "rejected", "http_status": 422,
                     "reason": "validation_rejected", "issue_count": 1, "fields": ["volume"]},
                    {"index": 2, "status": "failed", "reason": "inspection_failed"},
                    {"index": 3, "status": "rejected", "http_status": 400, "reason": "invalid_utf8"},
                    {"index": 4, "status": "simulated", "http_status": 200, "platform": "MT5"},
                ],
            })

    def test_builtin_suite_junit_reports_six_passed_cases(self):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "local_relay_smoke.py"), "--junit"],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = ET.fromstring(result.stdout)
        self.assertEqual((report.get("tests"), report.get("failures"), report.get("errors")),
                         ("6", "0", "0"))
        self.assertEqual(len(report.findall("testcase")), 6)
        self.assertNotIn("EURUSD", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
