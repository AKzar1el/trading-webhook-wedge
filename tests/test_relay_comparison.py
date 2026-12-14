import csv
import io
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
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

    def test_direct_pair_junit_is_redacted_and_preserves_outcomes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before, after = root / "private-before.json", root / "private-after.json"
            raw = b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":1}'
            before.write_bytes(raw)
            for payload, expected, failures, errors in (
                (raw, 0, "0", "0"), (raw.replace(b'"volume":1', b'"volume":2'), 2, "1", "0"),
                (b'\xff', 1, "0", "1"),
            ):
                with self.subTest(expected=expected):
                    after.write_bytes(payload)
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        code = main(["--in-process", "--compare-alert-files", str(before), str(after), "--junit"])
                    self.assertEqual(code, expected)
                    self.assertEqual(stderr.getvalue(), "")
                    self.assertNotIn("private-", stdout.getvalue().lower())
                    suite = ET.fromstring(stdout.getvalue())
                    self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")),
                                     ("1", failures, errors))
                    self.assertEqual(suite.find("testcase").get("name"), "pair-01")
                    self.assertEqual((before.read_bytes(), after.read_bytes()), (raw, payload))

    def test_direct_loopback_pair_requires_simulation_preflight(self):
        requests = []

        def handle(request):
            requests.append((request.method, request.url.path))
            body = {"/health": {"status": "online"}, "/ready": {"status": "ready"},
                    "/capabilities": {"mt5": "simulated", "solana": "quote_only"}}[request.url.path]
            return httpx.Response(200, json=body, headers={"Cache-Control": "no-store"})

        client = httpx.Client(base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(handle))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("relay_rehearsal.httpx.Client", return_value=client), \
                patch.dict(os.environ, {"WEDGE_API_KEY": "synthetic-test-key"}), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--port", "8000", "--compare-alert-files", "unused-a", "unused-b"])
        self.assertEqual(code, 1)
        self.assertEqual(requests, [("GET", "/health"), ("GET", "/ready"), ("GET", "/capabilities")])
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("simulation", stderr.getvalue().lower())
        self.assertNotIn("synthetic-test-key", stderr.getvalue())

    def test_direct_pair_csv_uses_redacted_summary_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before, after = root / "private-before.json", root / "private-after.json"
            raw = b'{"engine":"mt5","symbol":"=PRIVATE-SYMBOL","action":"buy","volume":1}'
            before.write_bytes(raw)
            for payload, expected, status, fields, reason in (
                (raw, 0, "matched", "", ""),
                (raw.replace(b'"volume":1', b'"volume":2'), 2, "mismatched", "volume", ""),
                (raw.replace(b'"volume":1', b'"volume":-1'), 1, "needs_review", "", "validation_rejected"),
                (b'\xff', 1, "needs_review", "", "invalid_utf8"),
            ):
                with self.subTest(status=status, reason=reason):
                    after.write_bytes(payload)
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        code = main(["--in-process", "--compare-alert-files", str(before), str(after),
                                     "--comparison-csv"])
                    self.assertEqual(code, expected)
                    self.assertEqual(stderr.getvalue(), "")
                    self.assertNotIn("private-", stdout.getvalue().lower())
                    row, = csv.DictReader(io.StringIO(stdout.getvalue()))
                    self.assertEqual((row["index"], row["status"], row["mismatched_fields"],
                                      row["after_reason"]), ("1", status, fields, reason))
                    self.assertEqual((before.read_bytes(), after.read_bytes()), (raw, payload))

    def test_comparison_csv_requires_comparison_and_excludes_junit(self):
        for args in (["--in-process", "--comparison-csv"],
                     ["--in-process", "--preflight", "--comparison-csv"],
                     ["--in-process", "--compare-alert-files", "a", "b", "--comparison-csv", "--junit"]):
            with self.subTest(args=args), patch("relay_rehearsal._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()

    def test_comparison_manifest_retains_mixed_outcomes_without_values(self):
        valid = b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":1}'
        changed = valid.replace(b'"volume":1', b'"volume":2')
        rejected = b'{"private-field":1,"private-field":2}'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixtures = {"private-before.json": valid, "private-after.json": changed,
                        "private-rejected.json": rejected}
            for name, payload in fixtures.items():
                (root / name).write_bytes(payload)
            entries = [
                {"before": "private-before.json", "after": "private-before.json"},
                {"before": "private-before.json", "after": "private-after.json"},
                {"before": "private-rejected.json", "after": "private-before.json"},
                {"before": "../private-outside.json", "after": "private-before.json"},
                {"before": "private-before.json", "after": "private-before.json"},
            ]
            manifest = root / "comparison.json"
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1",
                                         "WEDGE_ENABLE_SOLANA_QUOTES": "1",
                                         "WEDGE_API_KEY": "private-key"}), \
                    patch.object(webhook, "execute_mt5_order") as mt5, \
                    patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                    patch.object(httpx.HTTPTransport, "handle_request",
                                 side_effect=AssertionError("network prohibited")) as sync_http, \
                    patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                 side_effect=AssertionError("network prohibited")) as async_http:
                for subset, expected in ((entries, 1), (entries[:2], 2), (entries[:1], 0)):
                    with self.subTest(expected=expected):
                        raw = json.dumps(subset).encode()
                        manifest.write_bytes(raw)
                        stdout.seek(0)
                        stdout.truncate()
                        with redirect_stdout(stdout), redirect_stderr(stderr):
                            code = main(["--in-process", "--compare-manifest", str(manifest)])
                        self.assertEqual(code, expected)
                        self.assertEqual(manifest.read_bytes(), raw)
                        output = stdout.getvalue()
                        self.assertNotIn("private-", output.lower())
                        report = json.loads(output)
                        self.assertEqual(report["transport"], "in_process")
                        self.assertEqual(len(report["pairs"]), len(subset))
                        self.assertEqual(report["pairs"][0]["mismatched_fields"], [])
                        if len(subset) >= 2:
                            self.assertEqual(report["pairs"][1]["mismatched_fields"], ["volume"])
                        if expected == 1:
                            self.assertEqual(report["counts"],
                                             {"matched": 2, "mismatched": 1, "needs_review": 2})
                            self.assertEqual(report["pairs"][2]["before_status"], "rejected")
                            self.assertIsNone(report["pairs"][2]["mismatched_fields"])
                            self.assertEqual(report["pairs"][2]["review_sides"], {"before": {
                                "status": "rejected", "http_status": 422,
                                "reason": "validation_rejected", "issue_count": 1, "fields": [],
                            }})
                            self.assertEqual(report["pairs"][3]["invalid_fixture_sides"], ["before"])
                            self.assertEqual(report["pairs"][3]["review_sides"], {"before": {
                                "status": "failed", "reason": "invalid_fixture",
                            }})
                            self.assertEqual(report["pairs"][4]["status"], "matched")
                            self.assertNotIn("review_sides", report["pairs"][4])
            mt5.assert_not_called()
            solana.assert_not_awaited()
            sync_http.assert_not_called()
            async_http.assert_not_called()
            self.assertEqual(stderr.getvalue(), "")
            for name, payload in fixtures.items():
                self.assertEqual((root / name).read_bytes(), payload)
            self.assertEqual(set(root.iterdir()), {manifest, *(root / name for name in fixtures)})

    def test_comparison_review_sides_redact_body_and_validation_details(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "private-validation.json").write_bytes(
                b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":0,"PRIVATE-FIELD":1}')
            (root / "private-body.json").write_bytes(b'\xef\xbb\xbf{}')
            (root / "private-empty.json").write_bytes(b'')
            manifest = root / "private-manifest.json"
            manifest.write_text(json.dumps([
                {"before": "private-validation.json", "after": "private-body.json"},
                {"before": "private-empty.json", "after": "private-validation.json"},
                {"before": "missing.json", "after": "../outside.json"},
            ]), encoding="utf-8")
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                code = main(["--in-process", "--compare-manifest", str(manifest)])
            self.assertEqual(code, 1)
            self.assertEqual(error.getvalue(), "")
            self.assertNotIn("private-", output.getvalue().lower())
            self.assertNotIn("missing.json", output.getvalue())
            self.assertNotIn("outside.json", output.getvalue())
            report = json.loads(output.getvalue())
            self.assertEqual(report["counts"], {"matched": 0, "mismatched": 0, "needs_review": 3})
            validation = {"status": "rejected", "http_status": 422,
                          "reason": "validation_rejected", "issue_count": 2, "fields": ["volume"]}
            self.assertEqual(report["pairs"][0]["review_sides"], {
                "before": validation,
                "after": {"status": "rejected", "http_status": 400, "reason": "invalid_utf8"},
            })
            self.assertEqual(report["pairs"][1]["review_sides"], {
                "before": {"status": "failed", "reason": "inspection_failed"}, "after": validation,
            })
            invalid = {"status": "failed", "reason": "invalid_fixture"}
            self.assertEqual(report["pairs"][2]["review_sides"], {"before": invalid, "after": invalid})

    def test_comparison_manifest_junit_distinguishes_failures_and_review_errors(self):
        valid = b'{"engine":"mt5","symbol":"PRIVATE-SYMBOL","action":"buy","volume":1}'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "private-valid.json").write_bytes(valid)
            (root / "private-changed.json").write_bytes(valid.replace(b'"volume":1', b'"volume":2'))
            (root / "private-rejected.json").write_bytes(b'{"private-field":1,"private-field":2}')
            manifest = root / "private-manifest.json"
            entries = [{"before": "private-valid.json", "after": name} for name in (
                "private-valid.json", "private-changed.json", "private-rejected.json", "private-missing.json",
            )]
            for subset, code, failures, errors in ((entries[:1], 0, 0, 0),
                                                   (entries[:2], 2, 1, 0), (entries, 1, 1, 2)):
                with self.subTest(code=code):
                    manifest.write_text(json.dumps(subset), encoding="utf-8")
                    output, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(err):
                        result = main(["--in-process", "--compare-manifest", str(manifest), "--junit"])
                    self.assertEqual(result, code)
                    self.assertEqual(err.getvalue(), "")
                    self.assertNotIn("private-", output.getvalue().lower())
                    suite = ET.fromstring(output.getvalue())
                    self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")),
                                     (str(len(subset)), str(failures), str(errors)))
                    cases = suite.findall("testcase")
                    self.assertEqual([case.get("name") for case in cases],
                                     [f"pair-{i:02d}" for i in range(1, len(subset) + 1)])
                    self.assertEqual([len(case) for case in cases], [0] + [1] * (len(subset) - 1))
                    if failures:
                        self.assertIsNotNone(cases[1].find("failure"))
                    if errors:
                        self.assertTrue(all(case.find("error") is not None for case in cases[2:]))
            manifest.write_text('[]', encoding="utf-8")
            output, err = io.StringIO(), io.StringIO()
            with patch("relay_rehearsal._in_process_client") as client, \
                    redirect_stdout(output), redirect_stderr(err):
                result = main(["--in-process", "--compare-manifest", str(manifest), "--junit"])
            client.assert_not_called()
            self.assertEqual(result, 1)
            self.assertEqual(err.getvalue(), "")
            suite = ET.fromstring(output.getvalue())
            self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")), ("1", "0", "1"))
            self.assertEqual(suite.find("testcase").get("name"), "comparison-setup")
            self.assertIsNotNone(suite.find("testcase/error"))
            self.assertNotIn("private-", output.getvalue().lower())

    def test_comparison_manifest_rejects_bad_shape_before_opening_client(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "comparison.json"
            pair = {"before": "a", "after": "b"}
            for raw in (b'[]', b'[{"before":"a","before":"b","after":"c"}]',
                        b'[{"before":42,"after":"a"}]', b'[{"before":"a"}]',
                        json.dumps([pair] * 33).encode(), b'[' * 65 + b']' * 65):
                with self.subTest(raw=raw[:40]):
                    manifest.write_bytes(raw)
                    with patch("relay_rehearsal._in_process_client") as client, \
                            redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                        self.assertEqual(main(["--in-process", "--compare-manifest", str(manifest)]), 1)
                    client.assert_not_called()

    def test_loopback_comparison_refuses_non_simulated_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "alert.json").write_text(
                '{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":1}', encoding="utf-8")
            manifest = root / "comparison.json"
            manifest.write_text('[{"before":"alert.json","after":"alert.json"}]', encoding="utf-8")
            for modes in ({"mt5": "live_enabled", "solana": "simulated"},
                          {"mt5": "simulated", "solana": "quote_only"},
                          {"mt5": "live_unavailable", "solana": "simulated"}):
                with self.subTest(modes=modes):
                    requests = []
                    def handle(request):
                        requests.append((request.method, request.url.path))
                        body = {"/health": {"status": "online"}, "/ready": {"status": "ready"},
                                "/capabilities": modes}[request.url.path]
                        return httpx.Response(200, json=body, headers={"Cache-Control": "no-store"})

                    client = httpx.Client(base_url="http://127.0.0.1:8000",
                                          transport=httpx.MockTransport(handle))
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with patch("relay_rehearsal.httpx.Client", return_value=client), \
                            patch.dict(os.environ, {"WEDGE_API_KEY": "private-key"}), \
                            redirect_stdout(stdout), redirect_stderr(stderr):
                        code = main(["--port", "8000", "--compare-manifest", str(manifest)])
                    self.assertEqual(code, 1)
                    self.assertEqual(requests, [("GET", "/health"), ("GET", "/ready"),
                                                ("GET", "/capabilities")])
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertIn("simulation", stderr.getvalue().lower())
                    self.assertNotIn("private-key", stderr.getvalue())

    def test_comparison_manifest_requires_exclusive_offline_mode(self):
        for args in (
            ["--compare-manifest", "m"],
            ["--in-process", "--compare-manifest", "m", "--preflight"],
            ["--in-process", "--compare-manifest", "m", "--compare-alert-files", "a", "b"],
            ["--in-process", "--compare-manifest", "m", "--inspect-alert-file", "a"],
            ["--in-process", "--compare-manifest", "m", "--suite-file", "s"],
            ["--in-process", "--compare-manifest", "m", "--capture-alert-file", "a"],
            ["--in-process", "--compare-manifest", "m", "--port", "8000"],
        ):
            with self.subTest(args=args), patch("relay_rehearsal._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()
