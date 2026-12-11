import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as webhook
import httpx
import fastapi.testclient

from relay_rehearsal import main


class RelayComparisonTests(unittest.TestCase):
    def compare(self, before, after):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / "private-before.json", root / "private-after.json"]
            for path, payload in zip(paths, (before, after)):
                if payload is not None:
                    path.write_bytes(payload)
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1",
                                         "WEDGE_ENABLE_SOLANA_QUOTES": "1",
                                         "WEDGE_API_KEY": "private-key"}), \
                    patch.object(webhook, "execute_mt5_order") as mt5, \
                    patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                    patch.object(httpx.HTTPTransport, "handle_request",
                                 side_effect=AssertionError("network prohibited")) as sync_http, \
                    patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                 side_effect=AssertionError("network prohibited")) as async_http, \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["--in-process", "--compare-alert-files", *map(str, paths)])
            mt5.assert_not_called()
            solana.assert_not_awaited()
            sync_http.assert_not_called()
            async_http.assert_not_called()
            self.assertEqual(stderr.getvalue(), "")
            self.assertNotIn("private-", stdout.getvalue())
            self.assertEqual(set(root.iterdir()), {path for path, payload in
                                                   zip(paths, (before, after)) if payload is not None})
            for path, payload in zip(paths, (before, after)):
                if payload is not None:
                    self.assertEqual(path.read_bytes(), payload)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["transport"], "in_process")
            return code, report

    def test_equivalent_normalized_mt5_intent(self):
        before = b'{"engine":"mt5","symbol":" EURUSD ","action":"buy","volume":1}'
        after = b'{"volume":1.0,"action":"buy","symbol":"EURUSD","engine":"mt5"}'
        code, report = self.compare(before, after)
        self.assertEqual((code, report["status"], report["mismatched_fields"]),
                         (0, "matched", []))

    def test_changed_mt5_fields(self):
        before = b'{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":1}'
        after = b'{"engine":"mt5","symbol":"EURUSD","action":"sell","volume":2}'
        code, report = self.compare(before, after)
        self.assertEqual((code, report["status"], report["mismatched_fields"]),
                         (2, "mismatched", ["action", "volume"]))
        self.assertEqual([a["index"] for a in report["alerts"]], [1, 2])

    def test_solana_exact_normalization_and_platform_change(self):
        before = (b'{"engine":"solana","symbol":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",'
                  b'"action":"buy","volume":100000000,"slippage":1.139}')
        equivalent = before.replace(b"1.139", b"1.130")
        changed = before.replace(b"1.139", b"1.14")
        self.assertEqual(self.compare(before, equivalent)[0], 0)
        code, report = self.compare(before, changed)
        self.assertEqual((code, report["mismatched_fields"]), (2, ["slippage_bps"]))
        code, report = self.compare(before, b'{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":1}')
        self.assertEqual((code, report["mismatched_fields"]), (2, ["platform"]))

    def test_unreadable_and_rejected_inputs_do_not_compare(self):
        valid = b'{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":1}'
        for before in (None, b'{"private-field":1,"private-field":2}'):
            with self.subTest(before=before):
                code, report = self.compare(before, valid)
                self.assertEqual((code, report["status"], report["mismatched_fields"]),
                                 (1, "needs_review", None))
                self.assertEqual(report["alerts"][1]["status"], "simulated")

    def test_comparison_requires_isolated_mode_and_no_other_operation(self):
        for args in (
            ["--compare-alert-files", "a", "b"],
            ["--in-process", "--compare-alert-files", "a", "b", "--preflight"],
            ["--in-process", "--compare-alert-files", "a", "b", "--inspect-alert-file", "c"],
            ["--in-process", "--compare-alert-files", "a", "b", "--suite-file", "suite.json"],
            ["--in-process", "--compare-alert-files", "a", "b", "--output-file", "out.json"],
            ["--in-process", "--compare-alert-files", "a", "b", "--port", "8000"],
        ):
            with self.subTest(args=args), patch("relay_rehearsal._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()
