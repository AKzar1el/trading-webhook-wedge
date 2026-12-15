"""Exercise custom regression suites through the disposable real HTTP server."""

import csv
import io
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
    def test_preflight_only_checks_disposable_http_without_a_suite(self):
        env = {**os.environ, "WEDGE_API_KEY": "synthetic-test-key",
               "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
               "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}
        # Exercise the real CLI and prove no second rehearsal or fixture is dispatched.
        script = (
            "import local_relay_smoke as smoke; from unittest.mock import patch; "
            "from unittest.mock import ANY; "
            "spy = patch.object(smoke, 'run_rehearsal', wraps=smoke.run_rehearsal).start(); "
            "code = smoke.main(['--preflight-only']); "
            "spy.assert_called_once_with(ANY, '--preflight', '--check-auth', '--check-framing'); "
            "raise SystemExit(code)"
        )
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT,
                                capture_output=True, text=True, timeout=60, check=False, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "passed", "health": "online", "readiness": "ready",
            "capabilities": {"mt5": "simulated", "solana": "simulated"},
            "auth_contract": {"status": "passed", "checks": 12},
            "framing_contract": {"status": "passed", "checks": 14},
            "transport": "local_http",
        })
        self.assertNotIn("synthetic-test-key", result.stdout + result.stderr)

    def test_preflight_only_rejects_incompatible_options(self):
        for args in (("--suite-file", "unused.json"), ("--case-files", "unused.json", "unused.expected.json"),
                     ("--junit",), ("--diagnostics",)):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "local_relay_smoke.py"), "--preflight-only", *args],
                    cwd=ROOT, capture_output=True, text=True, timeout=15, check=False,
                    env={**os.environ, "WEDGE_API_KEY": "", "WEDGE_ENABLE_LIVE_MT5": "0",
                         "WEDGE_ENABLE_SOLANA_QUOTES": "0", "DISCORD_WEBHOOK_URL": "",
                         "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("--preflight-only", result.stderr)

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

            result = self.run_suite(directory, [passing, failing], "--diagnostics")
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "status": "failed", "transport": "local_http", "preflight": "passed",
                "suite_passed": 1, "suite_failed": 1, "failed_cases": [2],
                "failure_details": [{"index": 2, "reason": "intent_mismatch", "stage": "simulate",
                                     "fields": ["symbol"]}],
            })
            for private in ("private-case-name", "PRIVATE_SYMBOL", "EURUSD", "private-test-key", "request_id"):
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

            result = self.run_suite(directory, [passing, failing], "--junit", "--diagnostics")
            self.assertEqual(result.returncode, 1, result.stderr)
            direct = subprocess.run(
                [sys.executable, "-B", str(ROOT / "relay_rehearsal.py"), "--in-process",
                 "--suite-file", "suite.json", "--junit", "--diagnostics"], cwd=root,
                capture_output=True, text=True, timeout=60, check=False,
                env={**os.environ, "WEDGE_API_KEY": "", "WEDGE_ENABLE_LIVE_MT5": "0",
                     "WEDGE_ENABLE_SOLANA_QUOTES": "0", "DISCORD_WEBHOOK_URL": "",
                     "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""},
            )
            self.assertEqual(direct.returncode, 1, direct.stderr)
            for output in (result, direct):
                report = ET.fromstring(output.stdout)
                self.assertEqual((report.get("tests"), report.get("failures"), report.get("errors")),
                                 ("2", "1", "0"))
                cases = report.findall("testcase")
                self.assertEqual([case.get("name") for case in cases], ["case-01", "case-02"])
                self.assertIsNone(cases[0].find("failure"))
                self.assertEqual(cases[1].find("failure").attrib, {
                    "type": "intent_mismatch", "message": "intent_mismatch; stage=simulate; fields=symbol",
                })
                for private in ("private-case-name", "PRIVATE_SYMBOL", "EURUSD", "private-test-key", "request_id"):
                    self.assertNotIn(private, output.stdout + output.stderr)

    def test_invalid_suite_exits_nonzero_without_leaking_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_suite(directory, [{"name": "private-case-name"}])
        self.assertEqual(result.returncode, 1)
        self.assertIn("suite", result.stderr.lower())
        self.assertNotIn("private-case-name", result.stdout + result.stderr)
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_suite(directory, [{"name": "private-case-name"}], "--junit", "--diagnostics")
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
            for subset, code in ((entries[:1], 0), (entries[:2], 2), (entries, 1)):
                with self.subTest(csv_exit=code):
                    result = run(subset, "--comparison-csv")
                    self.assertEqual(result.returncode, code, result.stderr)
                    rows = list(csv.DictReader(io.StringIO(result.stdout)))
                    self.assertEqual([row["index"] for row in rows],
                                     [str(index) for index in range(1, len(subset) + 1)])
                    self.assertEqual(rows[0]["status"], "matched")
                    if len(subset) >= 2:
                        self.assertEqual((rows[1]["status"], rows[1]["mismatched_fields"]),
                                         ("mismatched", "volume"))
                    if code == 1:
                        self.assertEqual((rows[2]["after_status"], rows[2]["after_reason"],
                                          rows[2]["after_http_status"], rows[2]["after_issue_count"]),
                                         ("rejected", "validation_rejected", "422", "1"))
                        self.assertEqual((rows[3]["before_status"], rows[3]["after_reason"]),
                                         ("", "invalid_fixture"))
            result = run([], "--comparison-csv")
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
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

            def run(paths, *, as_csv=False):
                args = [sys.executable, "-B", str(ROOT / "local_relay_smoke.py")]
                if as_csv:
                    args.append("--inspect-csv")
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

            result = run([rejected, root / "private-missing.json", invalid_body, valid], as_csv=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            rows = list(csv.DictReader(io.StringIO(result.stdout)))
            self.assertEqual([(r["index"], r["status"], r["reason"], r["fields"]) for r in rows],
                             [("1", "rejected", "validation_rejected", "volume"),
                              ("2", "failed", "inspection_failed", ""),
                              ("3", "rejected", "invalid_utf8", ""),
                              ("4", "simulated", "", "")])
            result = run([valid], as_csv=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(csv.DictReader(io.StringIO(result.stdout)))[0]["platform"], "MT5")

    def test_disposable_http_direct_pair_without_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before, after = root / "private-before.json", root / "private-after.json"
            raw = b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":12345}'
            before.write_bytes(raw)
            for payload, code, status, fields in (
                (raw, 0, "matched", []),
                (raw.replace(b"12345", b"12346"), 2, "mismatched", ["volume"]),
                (b'\xff', 1, "needs_review", None),
                (None, 1, "needs_review", None),
            ):
                with self.subTest(payload=payload):
                    if payload is None:
                        after.unlink()
                    else:
                        after.write_bytes(payload)
                    original = {p.name: p.read_bytes() for p in root.iterdir()}
                    args = [sys.executable, "-B", str(ROOT / "local_relay_smoke.py"),
                            "--compare-alert-files", before.name, after.name]
                    result = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=60,
                                            check=False, env={**os.environ, "WEDGE_API_KEY": "synthetic-test-key",
                                                "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                                                "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "",
                                                "TELEGRAM_CHAT_ID": ""})
                    self.assertEqual(result.returncode, code, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual((report["status"], report["transport"], report["preflight"]),
                                     (status, "local_http", "passed"))
                    self.assertEqual(report["counts"], {key: int(key == status) for key in
                                     ("matched", "mismatched", "needs_review")})
                    pair = report["pairs"][0]
                    self.assertEqual((pair["index"], pair["mismatched_fields"]), (1, fields))
                    if code == 1:
                        self.assertEqual(pair["review_sides"]["after"]["reason"],
                                         "inspection_failed" if payload is None else "invalid_utf8")
                    for private in ("private-", "12345", "12346", "synthetic-test-key", "request_id"):
                        self.assertNotIn(private, (result.stdout + result.stderr).lower())
                    self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, original)

            result = subprocess.run([*args, "--junit"], cwd=root, capture_output=True, text=True,
                                    timeout=60, check=False, env={**os.environ,
                                        "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                                        "WEDGE_API_KEY": "synthetic-test-key", "DISCORD_WEBHOOK_URL": "",
                                        "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""})
            self.assertEqual(result.returncode, 1, result.stderr)
            suite = ET.fromstring(result.stdout)
            self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")), ("1", "0", "1"))
            self.assertIsNotNone(suite.find("testcase/error"))
            self.assertNotIn("private-", result.stdout.lower())
            self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, original)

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
