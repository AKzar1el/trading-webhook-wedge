import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as webhook
import fastapi.testclient  # Load optional dependency before capturing CLI stderr.
import httpx
from archive_report import main
from relay_rehearsal import main as rehearsal_main


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ArchiveExpectationDraftTests(unittest.TestCase):
    def run_draft(self, source, output, *options):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("archive_report._in_process_client") as client, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--draft-expectation-from-ack", str(source),
                         "--output-file", str(output), *options])
        client.assert_not_called()
        return code, stdout.getvalue(), stderr.getvalue()

    def rehearse(self, alert, expectation):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch.object(webhook, "notify_safely", new_callable=AsyncMock) as notify, \
                patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("network prohibited")), \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("network prohibited")), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = rehearsal_main(["--in-process", "--case-files", str(alert), str(expectation), "--diagnostics"])
        mt5.assert_not_called()
        solana.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")
        return code, json.loads(stdout.getvalue())

    def test_saved_simulation_and_rejections_create_usable_expectations(self):
        mt5 = (EXAMPLES / "archive" / "mt5-simulated.json").read_bytes()
        solana_expected = json.loads((EXAMPLES / "relay" / "solana-buy.expected.json").read_bytes())
        solana = json.dumps({"status": "simulated", "platform": "Solana", "details": {
            **solana_expected["details"], "comment": "private comment"}}).encode()
        rejection = (EXAMPLES / "archive" / "mt5-rejected-ack.json").read_bytes()
        body_guard = b'{"detail":"Webhook body must be UTF-8 JSON without a BOM."}'
        cases = (
            (mt5, (EXAMPLES / "archive" / "mt5-alert.json").read_bytes()),
            (solana, (EXAMPLES / "relay" / "solana-buy.json").read_bytes()),
            (rejection, (EXAMPLES / "archive" / "mt5-rejected-alert.json").read_bytes()),
            (body_guard, b"\xff"),
        )
        for saved, alert in cases:
            with self.subTest(saved=saved[:30]), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, raw, output = (root / name for name in ("saved.json", "alert.json", "draft.json"))
                source.write_bytes(saved)
                raw.write_bytes(alert)
                self.assertEqual(self.run_draft(source, output), (0, "", ""))
                self.assertNotIn("comment", output.read_text(encoding="utf-8"))
                self.assertNotIn('"msg"', output.read_text(encoding="utf-8"))
                self.assertEqual(source.read_bytes(), saved)
                self.assertEqual(raw.read_bytes(), alert)
                code, report = self.rehearse(raw, output)
                self.assertEqual(code, 0)
                self.assertEqual(report["passed"], 1)
                original = output.read_bytes()
                self.assertEqual(self.run_draft(source, output)[0], 1)
                self.assertEqual(output.read_bytes(), original)

    def test_saved_values_are_not_replaced_with_current_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, alert, output = (root / name for name in ("saved.json", "alert.json", "draft.json"))
            source.write_bytes((EXAMPLES / "archive" / "mt5-simulated.json").read_bytes())
            alert.write_bytes((EXAMPLES / "archive" / "mt5-changed-alert.json").read_bytes())
            self.assertEqual(self.run_draft(source, output), (0, "", ""))
            self.assertEqual(json.loads(output.read_bytes())["details"]["volume"], 1)
            code, report = self.rehearse(alert, output)
            self.assertEqual(code, 1)
            self.assertEqual(report["failed"], 1)

    def test_invalid_non_simulated_or_oversized_evidence_is_not_promoted(self):
        cases = (
            b"", b" " * 65537, b'{"detail":"private unknown response"}',
            b'{"detail":[]}', b'{"detail":[],"detail":[]}',
            b'{"detail":[{"loc":["body"],"type":"private","msg":1}]}',
            b'{"detail":[{"loc":["body"],"type":"private","msg":"\\ud800"}]}',
            (EXAMPLES / "archive" / "mt5-unknown.json").read_bytes(),
            (EXAMPLES / "archive" / "solana-quote.json").read_bytes(),
            b'{"detail":[{"loc":["body"],"type":"' + b"x" * 17000 + b'","msg":"private"}]}',
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "private-source.json", root / "private-output.json"
            for saved in cases:
                with self.subTest(size=len(saved)):
                    source.write_bytes(saved)
                    code, stdout, stderr = self.run_draft(source, output)
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertNotIn("private", stderr)
                    self.assertFalse(output.exists())
                    self.assertEqual(source.read_bytes(), saved)

    def test_saved_expectation_rehearses_over_disposable_loopback(self):
        project = EXAMPLES.parent
        source = EXAMPLES / "archive" / "mt5-simulated.json"
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "draft.json"
            self.assertEqual(self.run_draft(source, output), (0, "", ""))
            env = {**os.environ, "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                   "WEDGE_API_KEY": "", "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "",
                   "TELEGRAM_CHAT_ID": "", "PYTHONDONTWRITEBYTECODE": "1"}
            for name, expected in (("mt5-alert.json", 0), ("mt5-changed-alert.json", 1)):
                with self.subTest(name=name):
                    result = subprocess.run([sys.executable, "-B", str(project / "local_relay_smoke.py"),
                                             "--case-files", str(EXAMPLES / "archive" / name), str(output)],
                                            cwd=directory, env=env, capture_output=True, text=True,
                                            timeout=60, check=False)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    report = json.loads(result.stdout)
                    if expected:
                        self.assertEqual(report["failed_cases"], [1])
                    else:
                        self.assertEqual(report["suite_passed"], 1)

    def test_incompatible_options_rejected_before_io(self):
        for extra in (["--manifest", "other.json"], ["--missing-ack-alert", "other.json"],
                      ["--review-summary"], ["--review-csv"], ["--review-junit"],
                      ["--require-correlation"], ["--require-clear-review"],
                      ["--detect-validation-drift"], ["ack.json", "alert.json"]):
            with self.subTest(extra=extra), patch("archive_report._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(["--draft-expectation-from-ack", "saved.json", "--output-file", "out.json", *extra])
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()
