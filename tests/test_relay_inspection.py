import csv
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
import fastapi.testclient  # Load optional dependency before capturing CLI stderr.
from relay_rehearsal import main


class RelayInspectionTests(unittest.TestCase):
    def inspect(self, payload):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            alert = root / "alert.json"
            alert.write_bytes(payload)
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
                code = main(["--in-process", "--inspect-alert-file", str(alert)])
            mt5.assert_not_called()
            solana.assert_not_awaited()
            sync_http.assert_not_called()
            async_http.assert_not_called()
            self.assertEqual(alert.read_bytes(), payload)
            self.assertEqual(list(root.iterdir()), [alert])
            self.assertNotIn("private-key", stdout.getvalue() + stderr.getvalue())
            return code, stdout.getvalue(), stderr.getvalue()

    def test_normalized_intent_without_expectation_or_output_file(self):
        for name, payload, expected in (
            ("MT5", b'{"engine":"mt5","symbol":" EURUSD ","action":"sell","volume":1,'
                    b'"magic_number":9223372036854775807}',
             {"mock": True, "symbol": "EURUSD", "action": "sell", "volume": 1.0,
              "magic_number": "9223372036854775807"}),
            ("Solana", b'{"engine":"solana","symbol":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",'
                       b'"action":"buy","volume":100000000,"slippage":1.139}',
             {"mock": True, "input_mint": "So11111111111111111111111111111111111111112",
              "output_mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
              "amount": 100000000, "slippage_bps": 113}),
        ):
            with self.subTest(platform=name):
                code, output, error = self.inspect(payload)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(json.loads(output), {
                    "status": "simulated", "http_status": 200, "platform": name,
                    "details": expected, "transport": "in_process",
                })

    def test_payload_rejections_are_structured_and_redacted(self):
        for payload, expected in (
            (b'{"engine":"mt5","private-field":1,"private-field":2}',
             [{"loc": ["body"], "type": "duplicate_json_key"}]),
            (b'{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":1,"private-field":1}',
             [{"loc": ["body"], "type": "extra_forbidden"}]),
        ):
            with self.subTest(payload=payload):
                code, output, error = self.inspect(payload)
                self.assertEqual((code, error), (1, ""))
                self.assertEqual(json.loads(output), {
                    "status": "rejected", "http_status": 422, "issues": expected,
                    "transport": "in_process",
                })
                self.assertNotIn("private-field", output)
        code, output, error = self.inspect(b"\xff")
        self.assertEqual((code, error), (1, ""))
        report = json.loads(output)
        self.assertEqual((report["status"], report["http_status"]), ("rejected", 400))
        self.assertTrue(report["error"])

    def test_batch_inspection_keeps_all_outcomes_and_continues_after_bad_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            valid = root / "valid.json"
            rejected = root / "rejected.json"
            missing = root / "private-path.json"
            valid.write_bytes(b'{"engine":"mt5","symbol":" EURUSD ","action":"sell","volume":1}')
            rejected.write_bytes(b'{"engine":"mt5","secret":1,"secret":2}')
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1",
                                         "WEDGE_ENABLE_SOLANA_QUOTES": "1"}), \
                    patch.object(webhook, "execute_mt5_order") as mt5, \
                    patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                    patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("network prohibited")), \
                    patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("network prohibited")), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["--in-process", "--inspect-alert-file", str(rejected),
                             "--inspect-alert-file", str(missing),
                             "--inspect-alert-file", str(valid)])
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.assertEqual((code, stderr.getvalue()), (1, ""))
            report = json.loads(stdout.getvalue())
            self.assertEqual((report["status"], report["simulated"], report["rejected"],
                              report["failed"], report["transport"]), ("needs_review", 1, 1, 1, "in_process"))
            self.assertEqual([(a["index"], a["status"]) for a in report["alerts"]],
                             [(1, "rejected"), (2, "failed"), (3, "simulated")])
            self.assertEqual(report["alerts"][2]["details"]["symbol"], "EURUSD")
            self.assertNotIn("private-path", stdout.getvalue())
            self.assertNotIn("secret", stdout.getvalue())
            self.assertEqual(set(root.iterdir()), {valid, rejected})

    def test_batch_inspection_all_valid_and_case_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            alert = Path(directory) / "alert.json"
            alert.write_bytes(b'{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":1}')
            args = ["--in-process", "--inspect-alert-file", str(alert), "--inspect-alert-file", str(alert)]
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(main(args), 0)
            self.assertEqual(stderr.getvalue(), "")
            report = json.loads(stdout.getvalue())
            self.assertEqual((report["status"], report["simulated"], report["rejected"], report["failed"]),
                             ("passed", 2, 0, 0))
            with patch("relay_rehearsal._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(["--in-process"] + ["--inspect-alert-file", str(alert)] * 33)
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()

    def test_redacted_inspection_summary_keeps_order_and_hides_private_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            valid = root / "private-valid.json"
            invalid = root / "private-invalid.json"
            body = root / "private-body.json"
            missing = root / "private-missing.json"
            valid.write_bytes(b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":12345}')
            invalid.write_bytes(b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":-1}')
            body.write_bytes(b'\xff')
            original = {p.name: p.read_bytes() for p in root.iterdir()}

            def run(paths, *, as_csv=False):
                stdout, stderr = io.StringIO(), io.StringIO()
                args = ["--in-process", "--inspect-csv" if as_csv else "--inspect-summary"]
                for path in paths:
                    args.extend(("--inspect-alert-file", str(path)))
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
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, original)
                for private in ("PRIVATE-SYMBOL", "12345", "private-valid", "private-invalid",
                                "private-body", "private-missing", "request_id", "details"):
                    self.assertNotIn(private, stdout.getvalue())
                return code, (list(csv.DictReader(io.StringIO(stdout.getvalue())))
                              if as_csv else json.loads(stdout.getvalue()))

            code, report = run([valid, invalid, body, missing])
            self.assertEqual(code, 1)
            self.assertEqual(report, {
                "report_format": "redacted_inspection_summary", "status": "needs_review",
                "simulated": 1, "rejected": 2, "failed": 1, "transport": "in_process",
                "alerts": [
                    {"index": 1, "status": "simulated", "http_status": 200, "platform": "MT5"},
                    {"index": 2, "status": "rejected", "http_status": 422,
                     "reason": "validation_rejected", "issue_count": 1, "fields": ["volume"]},
                    {"index": 3, "status": "rejected", "http_status": 400, "reason": "invalid_utf8"},
                    {"index": 4, "status": "failed", "reason": "inspection_failed"},
                ],
            })
            code, report = run([valid])
            self.assertEqual(code, 0)
            self.assertEqual((report["status"], report["simulated"], len(report["alerts"])),
                             ("passed", 1, 1))
            code, rows = run([valid, invalid, body, missing], as_csv=True)
            self.assertEqual(code, 1)
            self.assertEqual(rows, [
                dict(index="1", status="simulated", http_status="200", platform="MT5",
                     reason="", issue_count="", fields=""),
                dict(index="2", status="rejected", http_status="422", platform="",
                     reason="validation_rejected", issue_count="1", fields="volume"),
                dict(index="3", status="rejected", http_status="400", platform="",
                     reason="invalid_utf8", issue_count="", fields=""),
                dict(index="4", status="failed", http_status="", platform="",
                     reason="inspection_failed", issue_count="", fields=""),
            ])
            code, rows = run([valid], as_csv=True)
            self.assertEqual((code, len(rows), rows[0]["status"]), (0, 1, "simulated"))

    def test_loopback_inspection_refuses_unsimulated_preflight(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("relay_rehearsal.httpx.Client") as client, \
                patch("relay_rehearsal.preflight", return_value={"status": "failed"}) as preflight, \
                patch("relay_rehearsal.inspect_batch") as inspect, \
                patch.dict(os.environ, {"WEDGE_API_KEY": "synthetic-key"}), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--port", "8000", "--inspect-summary", "--inspect-alert-file", "alert.json"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("simulation mode", stderr.getvalue())
        self.assertNotIn("synthetic-key", stderr.getvalue())
        preflight.assert_called_once()
        inspect.assert_not_called()
        client.assert_called_once_with(base_url="http://127.0.0.1:8000", timeout=5.0,
                                       follow_redirects=False, trust_env=False)

    def test_file_bounds_and_option_conflicts(self):
        for payload in (b"", b" " * 16385):
            code, output, error = self.inspect(payload)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("Alert file must contain", error)
        for args in (
            ["--in-process", "--inspect-csv"],
            ["--inspect-csv", "--inspect-alert-file", "alert.json"],
            ["--in-process", "--inspect-csv", "--inspect-alert-file", "alert.json", "--junit"],
            ["--in-process", "--inspect-summary"],
            ["--inspect-summary", "--inspect-alert-file", "alert.json"],
            ["--inspect-alert-file", "alert.json"],
            ["--port", "8000", "--inspect-alert-file", "alert.json"],
            ["--in-process", "--inspect-alert-file", "alert.json", "--port", "8000"],
            ["--in-process", "--inspect-alert-file", "alert.json", "--preflight"],
            ["--in-process", "--inspect-alert-file", "alert.json", "--suite-file", "suite.json"],
            ["--in-process", "--inspect-alert-file", "alert.json", "--output-file", "out.json"],
            ["--in-process", "--inspect-alert-file", "alert.json", "--alert-file", "other.json"],
            ["--in-process", "--inspect-alert-file", "alert.json", "--capture-alert-file", "other.json"],
        ):
            with self.subTest(args=args), patch("relay_rehearsal._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()
