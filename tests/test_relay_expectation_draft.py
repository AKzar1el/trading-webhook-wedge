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
import httpx
import fastapi.testclient  # Load optional dependency before capturing CLI stderr.
from relay_rehearsal import main


class ExpectationDraftTests(unittest.TestCase):
    def run_cli(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch.object(webhook, "notify_safely", new_callable=AsyncMock) as notify, \
                patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("network prohibited")), \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("network prohibited")), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(args)
        mt5.assert_not_called()
        solana.assert_not_called()
        notify.assert_not_called()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_drafts_round_trip_through_independent_fixture_loader(self):
        fixtures = Path(__file__).resolve().parents[1] / "examples" / "relay"
        for name in ("mt5-normalized", "solana-buy", "duplicate-member", "json-depth"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                alert = root / "alert.json"
                draft = root / "draft.json"
                original = (fixtures / f"{name}.json").read_bytes()
                expected = json.loads((fixtures / f"{name}.expected.json").read_text(encoding="utf-8"))
                alert.write_bytes(original)
                args = ["--in-process", "--draft-expectation-file", str(alert), "--output-file", str(draft)]
                code, output, error = self.run_cli(args)
                self.assertEqual((code, output, error), (0, "", ""))
                self.assertEqual(json.loads(draft.read_text(encoding="utf-8")), expected)
                self.assertEqual(alert.read_bytes(), original)
                self.assertEqual(set(root.iterdir()), {alert, draft})
                code, output, error = self.run_cli(["--in-process", "--alert-file", str(alert),
                                                     "--expect-file", str(draft)])
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(json.loads(output)["status"], "passed")
                saved = draft.read_bytes()
                code, output, error = self.run_cli(args)
                self.assertEqual((code, output), (1, ""))
                self.assertNotIn(str(draft), error)
                self.assertEqual(draft.read_bytes(), saved)

    def test_invalid_input_and_unknown_body_reason_do_not_create_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            alert = root / "private-alert.json"
            draft = root / "private-draft.json"
            args = ["--in-process", "--draft-expectation-file", str(alert), "--output-file", str(draft)]
            for data in (b"", b" " * 16385):
                alert.write_bytes(data)
                code, output, error = self.run_cli(args)
                self.assertEqual((code, output), (1, ""))
                self.assertNotIn("private-", error)
                self.assertFalse(draft.exists())
            alert.write_bytes(b"{}")
            with patch("relay_rehearsal.inspect_alert", return_value={"status": "rejected",
                       "http_status": 400, "error": "private-unrecognized-reason"}):
                code, output, error = self.run_cli(args)
            self.assertEqual((code, output), (1, ""))
            self.assertNotIn("private-", error)
            self.assertFalse(draft.exists())

    def test_invalid_option_combinations_do_not_start_client(self):
        base = ["--in-process", "--draft-expectation-file", "alert.json", "--output-file", "draft.json"]
        for args in (base[1:], base[:-2], base + ["--preflight"], base + ["--port", "8000"],
                     base + ["--inspect-alert-file", "other.json"], base + ["--suite-file", "suite.json"],
                     base + ["--compare-manifest", "compare.json"], base + ["--capture-alert-file", "other.json"]):
            with self.subTest(args=args), patch("relay_rehearsal._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()

    def test_draft_suite_over_disposable_loopback_and_detect_drift(self):
        project = Path(__file__).resolve().parents[1]
        fixtures = project / "examples" / "relay"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entries = []
            for name in ("mt5-normalized", "solana-buy", "duplicate-member", "json-depth"):
                alert = root / f"{name}.json"
                draft = root / f"{name}.expected.json"
                alert.write_bytes((fixtures / alert.name).read_bytes())
                code, output, error = self.run_cli(["--in-process", "--draft-expectation-file",
                                                     str(alert), "--output-file", str(draft)])
                self.assertEqual((code, output, error), (0, "", ""))
                entries.append({"name": name, "alert": alert.name, "expect": draft.name})
            manifest = root / "suite.json"
            manifest.write_text(json.dumps(entries), encoding="utf-8")
            env = {**os.environ, "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                   "WEDGE_API_KEY": "", "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "",
                   "TELEGRAM_CHAT_ID": "", "PYTHONDONTWRITEBYTECODE": "1"}

            def smoke():
                return subprocess.run([sys.executable, "-B", str(project / "local_relay_smoke.py"),
                                       "--suite-file", str(manifest)], cwd=root, env=env,
                                      capture_output=True, text=True, timeout=60, check=False)

            result = smoke()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["suite_passed"], 4)
            draft = root / entries[0]["expect"]
            expected = json.loads(draft.read_text(encoding="utf-8"))
            expected["details"]["volume"] = 2.0
            draft.write_text(json.dumps(expected), encoding="utf-8")
            result = smoke()
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(result.stdout)["failed_cases"], [1])
