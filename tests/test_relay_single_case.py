"""Exercise a reviewed single fixture without authoring a suite manifest."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from relay_rehearsal import main


ROOT = Path(__file__).resolve().parents[1]


class SingleCaseTests(unittest.TestCase):
    def run_cli(self, script, directory, *args):
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / script), *args],
            cwd=directory, capture_output=True, text=True, timeout=60, check=False,
            env={**os.environ, "WEDGE_API_KEY": "synthetic-private-key",
                 "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                 "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "",
                 "PYTHONDONTWRITEBYTECODE": "1"},
        )

    def test_single_fixture_disposable_http(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            alert = root / "private-alert.json"
            expect = root / "private-expectation.json"
            args = ["--case-files", alert.name, expect.name]
            payload = b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":1}'
            expected = {"platform": "MT5", "details": {"mock": True, "symbol": "PRIVATE-SYMBOL",
                        "action": "buy", "volume": 1, "magic_number": "0"}}
            # Use an explicit magic number so the case never depends on defaults.
            payload = payload[:-1] + b',"magic_number":0}'

            def smoke(*extra):
                original = {p.name: p.read_bytes() for p in root.iterdir()}
                result = self.run_cli("local_relay_smoke.py", root, *args, *extra)
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, original)
                for private in ("private-", "request_id", "PRIVATE-SYMBOL"):
                    self.assertNotIn(private.lower(), (result.stdout + result.stderr).lower())
                return result

            alert.write_bytes(payload)
            expect.write_text(json.dumps(expected), encoding="utf-8")
            result = smoke()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "status": "passed", "transport": "local_http", "preflight": "passed",
                "suite_passed": 1, "suite_failed": 0, "failed_cases": [],
            })

            expected["details"]["volume"] = 2
            expect.write_text(json.dumps(expected), encoding="utf-8")
            result = smoke()
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "status": "failed", "transport": "local_http", "preflight": "passed",
                "suite_passed": 0, "suite_failed": 1, "failed_cases": [1],
            })
            result = smoke("--junit")
            self.assertEqual(result.returncode, 1, result.stderr)
            suite = ET.fromstring(result.stdout)
            self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")), ("1", "1", "0"))
            self.assertIsNotNone(suite.find("testcase/failure"))

            # A deliberately invalid raw representation is an expected rejection, not a failure.
            alert.write_bytes(b"\xff")
            expect.write_text('{"body_error":"invalid_utf8"}', encoding="utf-8")
            result = smoke("--junit")
            self.assertEqual(result.returncode, 0, result.stderr)
            suite = ET.fromstring(result.stdout)
            self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")), ("1", "0", "0"))

            expect.write_text("{}", encoding="utf-8")
            result = smoke("--junit")
            self.assertEqual(result.returncode, 1)
            suite = ET.fromstring(result.stdout)
            self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")), ("1", "0", "1"))
            self.assertIsNotNone(suite.find("testcase/error"))

    def test_in_process_uses_suite_reporting_and_rejects_conflicting_modes(self):
        fixtures = ROOT / "examples" / "relay"
        args = ["--in-process", "--case-files", str(fixtures / "duplicate-member.json"),
                str(fixtures / "duplicate-member.expected.json")]
        result = self.run_cli("relay_rehearsal.py", ROOT, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["status"], report["passed"], report["failed"]), ("passed", 1, 0))
        self.assertEqual(report["alerts"][0]["http_status"], 422)
        for extra in (["--suite-file", "suite.json"], ["--preflight"],
                      ["--alert-file", "other.json"], ["--inspect-alert-file", "other.json"],
                      ["--draft-expectation-file", "other.json"], ["--compare-manifest", "other.json"]):
            with self.subTest(extra=extra), patch("relay_rehearsal._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main([*args, *extra])
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()
