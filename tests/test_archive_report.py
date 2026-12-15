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
import fastapi.testclient  # Load dependency warnings before capturing CLI stderr.
import httpx
from archive_report import main
from relay_rehearsal import main as rehearsal_main

TOKEN = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
MT5_ALERT = (b'{"engine":"mt5","symbol":" EURUSD ","action":"buy","volume":1,'
             b'"magic_number":9223372036854775807}')
SOLANA_ALERT = (b'{"engine":"solana","symbol":"' + TOKEN.encode() +
                b'","action":"buy","volume":100000000,"slippage":1.139}')


def mt5_ack(status="execution_unknown"):
    details = {"symbol": "EURUSD", "action": "buy", "requested_volume": 1,
               "magic_number": "9223372036854775807"}
    if status == "partially_executed":
        details.update(ticket=2**64 - 1, volume=0.25, price=1.2,
                       comment="private comment", retcode=10010, partial=True)
    else:
        details["message"] = "private message"
    return {"status": status, "platform": "MT5", "details": details}


def quote_ack():
    return {"status": "quote_only", "platform": "Solana", "details": {
        "status": "quote_only", "info": "private info", "quote": {
            "inputMint": "So11111111111111111111111111111111111111112",
            "outputMint": TOKEN, "inAmount": "100000000", "outAmount": "10000",
            "otherAmountThreshold": "9887", "swapMode": "ExactIn", "slippageBps": 113,
        },
    }}


def simulated_ack(platform):
    details = ({"mock": True, "symbol": "EURUSD", "action": "buy", "volume": 1,
                "magic_number": "9223372036854775807"} if platform == "MT5" else
               {"mock": True, "input_mint": "So11111111111111111111111111111111111111112",
                "output_mint": TOKEN, "amount": 100000000, "slippage_bps": 113})
    return {"status": "simulated", "platform": platform,
            "details": {**details, "comment": "private comment"}}


class ArchiveReportTests(unittest.TestCase):
    def run_report(self, alert, saved, *options):
        raw = saved if isinstance(saved, bytes) else json.dumps(saved).encode()
        with tempfile.TemporaryDirectory() as directory:
            ack_file, alert_file = (Path(directory) / name for name in ("ack.json", "alert.json"))
            ack_file.write_bytes(raw)
            alert_file.write_bytes(alert)
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {"WEDGE_API_KEY": "", "WEDGE_ENABLE_LIVE_MT5": "1",
                                         "WEDGE_ENABLE_SOLANA_QUOTES": "1"}), \
                    patch.object(webhook, "execute_mt5_order") as mt5, \
                    patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                    patch.object(httpx.HTTPTransport, "handle_request",
                                 side_effect=AssertionError("network prohibited")) as sync_http, \
                    patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                 side_effect=AssertionError("network prohibited")) as async_http, \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = main([str(ack_file), str(alert_file), *options])
            mt5.assert_not_called()
            solana.assert_not_awaited()
            sync_http.assert_not_called()
            async_http.assert_not_called()
            self.assertEqual(ack_file.read_bytes(), raw)
            self.assertEqual(alert_file.read_bytes(), alert)
            self.assertEqual(set(Path(directory).iterdir()), {ack_file, alert_file})
            return code, stdout.getvalue(), stderr.getvalue()

    def test_saved_validation_rejection_comparison(self):
        duplicate = b'{"engine":"mt5","engine":"private-input"}'
        saved = {"detail": [{"loc": ["body"], "type": "duplicate_json_key",
                             "msg": "private historical message"}]}
        for alert, expected, mismatches, status in (
            (duplicate, 0, [], 422),
            (b'{"engine":', 2, ["validation_issues"], 422),
            (MT5_ALERT, 2, ["validation_outcome"], 200),
            (b'\xff', 2, ["validation_outcome"], 400),
        ):
            with self.subTest(expected=expected, status=status, mismatches=mismatches):
                code, output, error = self.run_report(alert, saved)
                self.assertEqual((code, error), (expected, ""))
                report = json.loads(output)
                self.assertEqual(report["source"], "saved_acknowledgement_unverified")
                self.assertEqual(report["status"], "rejected")
                self.assertIsNone(report["platform"])
                self.assertEqual(report["current_http_status"], status)
                self.assertEqual(report["saved_issue_count"], 1)
                self.assertEqual(report["context_comparison"], {
                    "status": "matched" if expected == 0 else "mismatched",
                    "mismatched_fields": mismatches})
                self.assertNotIn("private", output)

    def test_saved_body_guard_rejections_compare_all_known_reasons(self):
        cases = (
            (b"\xff", "invalid_utf8", "Webhook body must be UTF-8 JSON without a BOM."),
            (b"[" * 65 + b"]" * 65, "json_depth", "Webhook JSON exceeds 64 nesting levels."),
            (b'{"volume":' + b"9" * 641 + b"}", "integer_digits",
             "Webhook JSON exceeds the integer digit limit."),
        )
        for alert, reason, message in cases:
            for summary in (False, True):
                with self.subTest(reason=reason, summary=summary):
                    options = ("--review-summary",) if summary else ()
                    code, output, error = self.run_report(alert, {"detail": message}, *options)
                    self.assertEqual((code, error), (0, ""))
                    report = json.loads(output)
                    detail = report["cases"][0] if summary else report
                    self.assertEqual(detail["current_http_status"], 400)
                    self.assertEqual(detail["saved_body_error"], reason)
                    self.assertEqual(detail["current_body_error"], reason)
                    self.assertNotIn(message, output)

    def test_changed_body_guard_rejection_and_unsupported_evidence(self):
        message = "Webhook body must be UTF-8 JSON without a BOM."
        for alert, status, reason, fields in (
            (b"[" * 65 + b"]" * 65, 400, "json_depth", ["body_error"]),
            (b'{"engine":', 422, None, ["validation_outcome"]),
            (MT5_ALERT, 200, None, ["validation_outcome"]),
        ):
            with self.subTest(status=status):
                code, output, error = self.run_report(alert, {"detail": message})
                self.assertEqual((code, error), (2, ""))
                report = json.loads(output)
                self.assertEqual(report["current_http_status"], status)
                self.assertEqual(report["current_body_error"], reason)
                self.assertEqual(report["context_comparison"]["mismatched_fields"], fields)
                self.assertNotIn(message, output)
        for saved in ({"detail": "private text"}, {"detail": message, "input": "private"},
                      b'{"detail":"private","detail":"' + message.encode() + b'"}'):
            with self.subTest(saved=saved):
                code, output, error = self.run_report(b"\xff", saved)
                self.assertEqual((code, output), (1, ""))
                self.assertNotIn("private", error)

    def test_body_guard_batch_review_preserves_invalid_precedence_and_redaction(self):
        saved = {"detail": "Webhook JSON exceeds 64 nesting levels."}
        cases = [("private-same", b"[" * 65 + b"]" * 65, saved),
                 ("private-changed", b"\xff", saved),
                 ("private-invalid", MT5_ALERT, {"detail": "private error"}),
                 ("private-normal", SOLANA_ALERT, simulated_ack("Solana"))]
        code, output, error = self.run_batch(
            cases, options=("--review-summary", "--require-clear-review"))
        self.assertEqual((code, error), (1, ""))
        report = json.loads(output)
        self.assertEqual(report["counts"], {"matched": 2, "mismatched": 1, "invalid": 1})
        self.assertEqual(report["review_queue"], [
            {"index": 2, "reasons": ["validation_mismatch"]},
            {"index": 3, "reasons": ["invalid_pair"]}])
        self.assertEqual(report["cases"][1]["saved_body_error"], "json_depth")
        self.assertEqual(report["cases"][1]["current_body_error"], "invalid_utf8")
        self.assertNotIn("private", output)
        self.assertNotIn(TOKEN, output)

    def test_saved_rejection_counts_multiplicity_and_validates_evidence(self):
        duplicate = b'{"engine":"mt5","engine":"solana"}'
        issue = {"loc": ["body"], "type": "duplicate_json_key", "msg": "private"}
        code, output, error = self.run_report(duplicate, {"detail": [issue, issue]})
        self.assertEqual((code, error), (2, ""))
        self.assertEqual(json.loads(output)["context_comparison"]["mismatched_fields"],
                         ["validation_issues"])
        for raw in ({"detail": []}, {"detail": [{**issue, "loc": [True]}]},
                    {"detail": [{**issue, "input": "private"}]},
                    {"detail": "private"}, b'{"detail":[],"detail":[]}',
                    b' ' * 65537):
            with self.subTest(raw=str(raw)[:80]):
                code, output, error = self.run_report(duplicate, raw)
                self.assertEqual((code, output), (1, ""))
                self.assertNotIn("private", error)

    def test_rejection_batch_and_redacted_review(self):
        saved = {"detail": [{"loc": ["body"], "type": "duplicate_json_key",
                             "msg": "private"}]}
        cases = [("private-same", b'{"engine":"mt5","engine":"solana"}', saved),
                 ("private-changed", MT5_ALERT, saved),
                 ("private-normal", SOLANA_ALERT, simulated_ack("Solana"))]
        code, output, error = self.run_batch(
            cases, options=("--review-summary", "--require-clear-review"))
        self.assertEqual((code, error), (2, ""))
        report = json.loads(output)
        self.assertEqual(report["counts"], {"matched": 2, "mismatched": 1, "invalid": 0})
        self.assertEqual(report["review_queue"], [
            {"index": 2, "reasons": ["validation_mismatch"]}])
        self.assertEqual(report["cases"][0]["acknowledgement_status"], "rejected")
        self.assertEqual(report["cases"][1]["current_http_status"], 200)
        self.assertNotIn("private", output)
        self.assertNotIn(TOKEN, output)

    def test_opt_in_detects_saved_acceptance_now_rejected(self):
        saved_quote = quote_ack()
        saved_quote["details"]["quote"]["provider_metadata"] = "private" * 10000
        for saved in (simulated_ack("MT5"), simulated_ack("Solana"), mt5_ack(),
                      mt5_ack("partially_executed"), saved_quote):
            for alert, status in ((b'\xff', 400), (b'{"engine":', 422)):
                with self.subTest(platform=saved["platform"], outcome=saved["status"], status=status):
                    code, output, error = self.run_report(alert, saved, "--detect-validation-drift")
                    self.assertEqual((code, error), (2, ""))
                    report = json.loads(output)
                    self.assertEqual(report["source"], "saved_acknowledgement_unverified")
                    self.assertEqual(report["status"], saved["status"])
                    self.assertEqual(report["platform"], saved["platform"])
                    self.assertEqual(report["current_http_status"], status)
                    self.assertEqual(report["context_comparison"], {
                        "status": "mismatched", "mismatched_fields": ["validation_outcome"]})
                    self.assertEqual(report.get("reconciliation_required", False),
                                     saved["status"] in ("execution_unknown", "partially_executed"))
                    self.assertNotIn("private", output)
                    self.assertNotIn(TOKEN, output)

    def test_malformed_mt5_symbols_are_invalid_evidence_not_validation_drift(self):
        for saved in (simulated_ack("MT5"), mt5_ack(), mt5_ack("partially_executed")):
            saved["details"]["symbol"] = "EUR\u202eUSD"
            for alert in (MT5_ALERT, b'{"engine":"mt5","symbol":"EUR\\u202eUSD","action":"buy","volume":1}'):
                with self.subTest(status=saved["status"], alert=alert):
                    code, output, error = self.run_report(alert, saved, "--detect-validation-drift")
                    self.assertEqual((code, output), (1, ""))
                    self.assertIn("Archive report failed:", error)
                    self.assertNotIn("EUR", error)

    def test_validation_drift_keeps_invalid_evidence_and_existing_matches_distinct(self):
        invalid = quote_ack()
        invalid["details"]["quote"]["otherAmountThreshold"] = "1"
        for saved in (invalid, b'{"status":"simulated","status":"simulated"}',
                      b" " * (2 * 1024 * 1024 + 1)):
            with self.subTest(kind=type(saved)):
                code, output, error = self.run_report(b'\xff', saved, "--detect-validation-drift")
                self.assertEqual((code, output), (1, ""))
                self.assertIn("Archive report failed:", error)
        code, output, error = self.run_report(MT5_ALERT, simulated_ack("MT5"),
                                               "--detect-validation-drift")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["context_comparison"]["status"], "matched")

    def test_validation_drift_batch_review_and_csv(self):
        cases = [("private-drift", b'\xff', mt5_ack()),
                 ("private-valid", SOLANA_ALERT, simulated_ack("Solana")),
                 ("private-invalid", b'{"engine":', b"invalid evidence")]
        code, output, error = self.run_batch(
            cases, options=("--detect-validation-drift", "--review-summary"))
        self.assertEqual((code, error), (1, ""))
        report = json.loads(output)
        self.assertEqual(report["counts"], {"matched": 1, "mismatched": 1, "invalid": 1})
        self.assertEqual(report["review_queue"], [
            {"index": 1, "reasons": ["mt5_reconciliation_required", "validation_mismatch"]},
            {"index": 3, "reasons": ["invalid_pair"]}])
        self.assertEqual(report["cases"][0]["current_http_status"], 400)
        self.assertEqual(report["cases"][0]["current_body_error"], "invalid_utf8")
        self.assertNotIn("private", output)
        code, output, error = self.run_batch(
            cases[:2], options=("--detect-validation-drift", "--review-csv"))
        self.assertEqual((code, error), (2, ""))
        row = list(csv.DictReader(io.StringIO(output)))[0]
        self.assertEqual(row["current_http_status"], "400")
        self.assertEqual(row["review_reasons"], "mt5_reconciliation_required;validation_mismatch")
        self.assertNotIn("private", output)

    def test_large_quote_body_still_supported(self):
        saved = quote_ack()
        saved["details"]["quote"]["provider_metadata"] = "x" * 70000
        code, output, error = self.run_report(SOLANA_ALERT, saved)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["context_comparison"]["status"], "matched")
        self.assertNotIn("provider_metadata", output)

    def test_matched_saved_acknowledgements(self):
        for alert, saved in ((MT5_ALERT, mt5_ack()),
                             (MT5_ALERT, mt5_ack("partially_executed")),
                             (SOLANA_ALERT, quote_ack())):
            with self.subTest(status=saved["status"]):
                code, output, error = self.run_report(alert, saved)
                self.assertEqual(code, 0)
                self.assertNotIn("Archive report failed:", error)
                report = json.loads(output)
                self.assertEqual(report["comparison_source"], "archived_alert_current_simulation")
                self.assertEqual(report["source"], "saved_acknowledgement_unverified")
                self.assertEqual(report["context_comparison"]["status"], "matched")
                self.assertNotIn("private", output)
                if saved["platform"] == "MT5":
                    self.assertTrue(report["reconciliation_required"])

    def test_capture_round_trip_for_both_platforms(self):
        for alert, platform in ((MT5_ALERT, "MT5"), (SOLANA_ALERT, "Solana")):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                alert_file, ack_file = root / "alert.json", root / "simulation.json"
                alert_file.write_bytes(alert)
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1",
                                             "WEDGE_ENABLE_SOLANA_QUOTES": "1"}), \
                        patch.object(webhook, "execute_mt5_order") as mt5, \
                        patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                        patch.object(httpx.HTTPTransport, "handle_request",
                                     side_effect=AssertionError("network prohibited")), \
                        patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                     side_effect=AssertionError("network prohibited")):
                    self.assertEqual(rehearsal_main(["--in-process", "--capture-alert-file",
                                                    str(alert_file), "--output-file", str(ack_file)]), 0)
                mt5.assert_not_called()
                solana.assert_not_awaited()
                code, output, error = self.run_report(alert, ack_file.read_bytes())
                self.assertEqual((code, error), (0, ""))
                report = json.loads(output)
                self.assertEqual(report["source"], "saved_acknowledgement_unverified")
                self.assertEqual(report["status"], "simulated")
                self.assertEqual(report["platform"], platform)
                self.assertEqual(report["context_comparison"], {"status": "matched", "mismatched_fields": []})
                self.assertIn("current_simulation", report["comparison_source"])
                self.assertNotIn("comment", report["simulated_intent"])
                self.assertNotIn("reconciliation_required", report)

    def test_simulated_mismatch_and_invalid_acknowledgements(self):
        for alert, platform, field in (
            (MT5_ALERT.replace(b'"volume":1', b'"volume":2'), "MT5", "requested_volume"),
            (SOLANA_ALERT.replace(b"1.139", b"1.129"), "Solana", "slippage_bps"),
        ):
            with self.subTest(platform=platform):
                code, output, error = self.run_report(alert, simulated_ack(platform))
                self.assertEqual((code, error), (2, ""))
                self.assertEqual(json.loads(output)["context_comparison"], {
                    "status": "mismatched", "mismatched_fields": [field]})
                self.assertNotIn("private", output)
        invalid = simulated_ack("MT5")
        invalid["details"]["mock"] = False
        for alert, ack in ((MT5_ALERT, invalid), (MT5_ALERT, simulated_ack("Solana")),
                           (SOLANA_ALERT, simulated_ack("MT5")),
                           (SOLANA_ALERT, b'{"status":"simulated","status":"simulated"}')):
            with self.subTest(ack=ack):
                code, output, error = self.run_report(alert, ack)
                self.assertEqual((code, output), (1, ""))
                self.assertIn("Archive report failed:", error)
                self.assertNotIn("private", error)

    def test_mismatch_and_invalid_inputs(self):
        for alert, saved, field in (
            (MT5_ALERT.replace(b'"volume":1', b'"volume":2'), mt5_ack(), "requested_volume"),
            (SOLANA_ALERT.replace(b"1.139", b"1.129"), quote_ack(), "slippage_bps"),
        ):
            with self.subTest(field=field):
                code, output, error = self.run_report(alert, saved)
                self.assertEqual((code, error), (2, ""))
                self.assertEqual(json.loads(output)["context_comparison"], {
                    "status": "mismatched", "mismatched_fields": [field]})
        for alert, saved in (
            (b'{"engine":"mt5","engine":"private-value"}', mt5_ack()),
            (MT5_ALERT, b"private-invalid-ack"),
            (MT5_ALERT, quote_ack()),
            (b" " * 16385, mt5_ack()),
        ):
            with self.subTest(alert=alert[:32]):
                code, output, error = self.run_report(alert, saved)
                self.assertEqual((code, output), (1, ""))
                self.assertIn("Archive report failed:", error)
                self.assertNotIn("private", error)


    def run_batch(self, entries, manifest=None, options=()):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = []
            for name, alert, saved in entries:
                (root / f"{name}.alert.json").write_bytes(alert)
                if saved is not None:
                    raw = saved if isinstance(saved, bytes) else json.dumps(saved).encode()
                    (root / f"{name}.ack.json").write_bytes(raw)
                cases.append({"name": name, "alert": f"{name}.alert.json",
                              "ack": None if saved is None else f"{name}.ack.json"})
            path = root / "batch.json"
            path.write_text(json.dumps(cases if manifest is None else manifest), encoding="utf-8")
            before = {p.name: p.read_bytes() for p in root.iterdir()}
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1",
                                         "WEDGE_ENABLE_SOLANA_QUOTES": "1"}), \
                    patch.object(webhook, "execute_mt5_order") as mt5, \
                    patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                    patch.object(httpx.HTTPTransport, "handle_request",
                                 side_effect=AssertionError("network prohibited")) as sync_http, \
                    patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                 side_effect=AssertionError("network prohibited")) as async_http, \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["--manifest", str(path), *options])
            mt5.assert_not_called()
            solana.assert_not_awaited()
            sync_http.assert_not_called()
            async_http.assert_not_called()
            self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)
            return code, stdout.getvalue(), stderr.getvalue()

    def test_review_csv_preserves_case_order_reasons_and_redaction(self):
        entries = [
            ("private-unknown", MT5_ALERT, mt5_ack()),
            ("private-missing", SOLANA_ALERT, None),
            ("private-different", MT5_ALERT.replace(b'"volume":1', b'"volume":2'),
             simulated_ack("MT5")),
            ("private-invalid", MT5_ALERT, b"private-invalid"),
            ("private-clean", SOLANA_ALERT, quote_ack()),
        ]
        manifest = [{"name": name, "alert": f"{name}.alert.json",
                     "ack": None if saved is None else f"{name}.ack.json"}
                    for name, _, saved in entries]
        manifest[0]["correlation"] = {"request_id": "private-id", "acknowledgement_id": "private-id"}
        manifest[1]["correlation"] = {"request_id": "private-id"}
        code, output, error = self.run_batch(entries, manifest, ("--review-csv", "--require-clear-review"))
        self.assertEqual((code, error), (1, ""))
        rows = list(csv.DictReader(io.StringIO(output)))
        self.assertEqual([row["index"] for row in rows], ["1", "2", "3", "4", "5"])
        self.assertEqual([row["status"] for row in rows],
                         ["matched", "missing_acknowledgement", "mismatched", "invalid", "matched"])
        self.assertEqual(rows[0]["review_reasons"], "mt5_reconciliation_required;correlation_reuse")
        self.assertEqual(rows[0]["correlation_reused_with"], "2")
        self.assertEqual(rows[1]["review_reasons"], "missing_acknowledgement;correlation_reuse")
        self.assertEqual(rows[1]["historical_outcome"], "unknown")
        self.assertEqual(rows[1]["correlation_status"], "acknowledgement_missing")
        self.assertEqual(rows[2]["review_reasons"], "intent_mismatch")
        self.assertEqual(rows[3]["review_reasons"], "invalid_pair")
        self.assertEqual(rows[4]["review_reasons"], "")
        for value in ("private", TOKEN, "EURUSD", "9223372036854775807"):
            self.assertNotIn(value, output)

    def test_review_csv_exit_codes_and_option_scope(self):
        for alert, saved, options, expected in (
            (MT5_ALERT, simulated_ack("MT5"), (), 0),
            (MT5_ALERT, mt5_ack(), ("--require-clear-review",), 3),
            (MT5_ALERT, None, (), 3),
            (MT5_ALERT.replace(b'"volume":1', b'"volume":2'), simulated_ack("MT5"), (), 2),
        ):
            with self.subTest(expected=expected):
                code, output, error = self.run_batch([("case", alert, saved)],
                    options=("--review-csv", *options))
                self.assertEqual((code, error), (expected, ""))
                self.assertEqual(len(list(csv.DictReader(io.StringIO(output)))), 1)
        for args in (["--review-csv", "ack.json", "alert.json"],
                     ["--review-csv", "--missing-ack-alert", "alert.json"],
                     ["--review-csv", "--review-summary", "--manifest", "archive.json"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)

    def test_require_correlation_is_opt_in_and_reports_missing_metadata(self):
        entries = [("private-legacy", MT5_ALERT, simulated_ack("MT5")),
                   ("private-correlated", SOLANA_ALERT, quote_ack())]
        manifest = [{"name": name, "alert": f"{name}.alert.json",
                     "ack": f"{name}.ack.json"} for name, _, _ in entries]
        manifest[1]["correlation"] = {"request_id": "private:id",
                                      "acknowledgement_id": "private:id"}
        code, output, error = self.run_batch(
            entries, manifest, ("--require-clear-review",))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["review_queue"], [])
        for options in ((), ("--review-summary",), ("--review-csv",)):
            with self.subTest(options=options):
                code, output, error = self.run_batch(
                    entries, manifest, ("--require-correlation", *options))
                self.assertEqual((code, error), (3, ""))
                if "--review-csv" in options:
                    rows = list(csv.DictReader(io.StringIO(output)))
                    self.assertEqual([row["correlation_status"] for row in rows],
                                     ["not_recorded", "matched"])
                    self.assertEqual([row["review_reasons"] for row in rows],
                                     ["correlation_missing", ""])
                else:
                    report = json.loads(output)
                    self.assertEqual(report["counts"],
                                     {"matched": 2, "mismatched": 0, "invalid": 0})
                    case = report["cases"][0]
                    self.assertEqual(case["correlation_status"], "not_recorded")
                    identity = ({"index": 1} if "--review-summary" in options
                                else {"name": "private-legacy"})
                    self.assertEqual(report["review_queue"],
                                     [{**identity, "reasons": ["correlation_missing"]}])
                self.assertNotIn("private:id", output)
                if options:
                    self.assertNotIn("private-", output)
        manifest[0]["correlation"] = {"request_id": "private:other",
                                      "acknowledgement_id": "private:other"}
        code, output, error = self.run_batch(
            entries, manifest, ("--require-correlation",))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["review_queue"], [])

    def test_require_correlation_preserves_review_and_failure_precedence(self):
        entries = [("absent", MT5_ALERT, None),
                   ("unknown", MT5_ALERT, mt5_ack()),
                   ("different", MT5_ALERT.replace(b'"volume":1', b'"volume":2'),
                    simulated_ack("MT5")),
                   ("broken", MT5_ALERT, b"private-invalid")]
        manifest = [{"name": name, "alert": f"{name}.alert.json",
                     "ack": None if saved is None else f"{name}.ack.json"}
                    for name, _, saved in entries]
        manifest[1]["correlation"] = {"request_id": "private:unknown",
                                      "acknowledgement_id": "private:unknown"}
        expected = [
            ["missing_acknowledgement", "correlation_missing"],
            ["mt5_reconciliation_required"],
            ["intent_mismatch", "correlation_missing"],
            ["invalid_pair", "correlation_missing"],
        ]
        for count, exit_code in ((2, 3), (3, 2), (4, 1)):
            with self.subTest(count=count):
                code, output, error = self.run_batch(
                    entries[:count], manifest[:count],
                    ("--require-correlation", "--review-summary"))
                self.assertEqual((code, error), (exit_code, ""))
                report = json.loads(output)
                self.assertEqual([item["reasons"] for item in report["review_queue"]],
                                 expected[:count])
                self.assertEqual([case["correlation_status"] for case in report["cases"]],
                                 ["not_recorded", "matched", "not_recorded", "not_recorded"][:count])
                self.assertNotIn("private", output)
        # Recorded request ID is enough metadata for an explicitly missing response,
        # but the historical outcome still requires review.
        manifest[0]["correlation"] = {"request_id": "private:absent"}
        code, output, error = self.run_batch(
            entries[:2], manifest[:2], ("--require-correlation", "--review-summary"))
        self.assertEqual((code, error), (3, ""))
        report = json.loads(output)
        self.assertEqual(report["cases"][0]["correlation_status"], "acknowledgement_missing")
        self.assertEqual(report["review_queue"][0]["reasons"], ["missing_acknowledgement"])
        code, output, error = self.run_batch(
            entries[1:2], manifest[1:2], ("--require-correlation",))
        self.assertEqual((code, error), (3, ""))
        self.assertEqual(json.loads(output)["review_queue"][0]["reasons"],
                         ["mt5_reconciliation_required"])

    def test_require_correlation_requires_manifest(self):
        for args in (["--require-correlation", "ack.json", "alert.json"],
                     ["--require-correlation", "--missing-ack-alert", "alert.json"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)

    def test_archive_correlation_detects_mispaired_identical_intent(self):
        entries = [
            ("same", MT5_ALERT, simulated_ack("MT5")),
            ("wrong", MT5_ALERT, simulated_ack("MT5")),
            ("both", MT5_ALERT.replace(b'"volume":1', b'"volume":2'), mt5_ack()),
            ("legacy", SOLANA_ALERT, quote_ack()),
        ]
        manifest = [{"name": name, "alert": f"{name}.alert.json",
                     "ack": f"{name}.ack.json"} for name, _, _ in entries]
        for case, ids in zip(manifest, [
                ("private:same", "private:same"),
                ("private:original", "private:other"),
                ("private:another", "private:wrong")]):
            case["correlation"] = {"request_id": ids[0],
                                   "acknowledgement_id": ids[1]}
        code, output, error = self.run_batch(entries, manifest=manifest)
        self.assertEqual((code, error), (2, ""))
        report = json.loads(output)
        self.assertEqual(report["counts"], {"matched": 2, "mismatched": 2, "invalid": 0})
        self.assertEqual(report["cases"][1]["report"]["context_comparison"]["status"], "matched")
        self.assertEqual(report["cases"][1]["report"]["correlation_comparison"]["status"], "mismatched")
        self.assertNotIn("correlation_comparison", report["cases"][3]["report"])
        self.assertEqual(report["review_queue"], [
            {"name": "wrong", "reasons": ["correlation_mismatch"]},
            {"name": "both", "reasons": ["mt5_reconciliation_required", "intent_mismatch",
                                         "correlation_mismatch"]},
        ])
        for value in ("private:same", "private:original", "private:other",
                      "private:another", "private:wrong"):
            self.assertNotIn(value, output)
        code, output, error = self.run_batch(
            entries, manifest=manifest, options=("--review-summary", "--require-clear-review"))
        self.assertEqual((code, error), (2, ""))
        summary = json.loads(output)
        self.assertEqual(summary["cases"][0]["correlation_status"], "matched")
        self.assertEqual(summary["cases"][1]["correlation_status"], "mismatched")
        self.assertEqual(summary["cases"][1]["mismatched_fields"], [])
        self.assertNotIn("correlation_status", summary["cases"][3])
        self.assertEqual(summary["review_queue"][0],
                         {"index": 2, "reasons": ["correlation_mismatch"]})
        self.assertNotIn("private:", output)

    def test_archive_correlation_reuse_flags_matching_cases_for_review(self):
        entries = [
            ("first", MT5_ALERT, simulated_ack("MT5")),
            ("second", SOLANA_ALERT, quote_ack()),
            ("unrelated", MT5_ALERT, simulated_ack("MT5")),
        ]
        manifest = [{"name": name, "alert": f"{name}.alert.json",
                     "ack": f"{name}.ack.json"} for name, _, _ in entries]
        for case, identifier in zip(manifest, ("private:shared", "private:shared", "private:unique")):
            case["correlation"] = {"request_id": identifier, "acknowledgement_id": identifier}
        for options, expected in (((), 0), (("--require-clear-review",), 3),
                                  (("--review-summary", "--require-clear-review"), 3)):
            with self.subTest(options=options):
                code, output, error = self.run_batch(entries, manifest=manifest, options=options)
                self.assertEqual((code, error), (expected, ""))
                report = json.loads(output)
                self.assertEqual(report["status"], "matched")
                self.assertEqual(report["counts"], {"matched": 3, "mismatched": 0, "invalid": 0})
                self.assertEqual(report["cases"][0]["correlation_reused_with"], [2])
                self.assertEqual(report["cases"][1]["correlation_reused_with"], [1])
                self.assertNotIn("correlation_reused_with", report["cases"][2])
                key = "index" if "--review-summary" in options else "name"
                values = (1, 2) if key == "index" else ("first", "second")
                self.assertEqual(report["review_queue"], [
                    {key: value, "reasons": ["correlation_reuse"]} for value in values])
                self.assertNotIn("private:", output)

    def test_archive_correlation_reuse_includes_cross_role_and_invalid_evidence(self):
        entries = [
            ("first", MT5_ALERT, simulated_ack("MT5")),
            ("broken", MT5_ALERT, b"private-invalid"),
            ("third", MT5_ALERT, mt5_ack()),
        ]
        manifest = [{"name": name, "alert": f"{name}.alert.json",
                     "ack": f"{name}.ack.json"} for name, _, _ in entries]
        for case, (request, ack) in zip(manifest, (
                ("private:a", "private:b"), ("private:c", "private:a"),
                ("private:c", "private:c"))):
            case["correlation"] = {"request_id": request, "acknowledgement_id": ack}
        code, output, error = self.run_batch(
            entries, manifest=manifest, options=("--review-summary", "--require-clear-review"))
        self.assertEqual((code, error), (1, ""))
        report = json.loads(output)
        self.assertEqual(report["counts"], {"matched": 1, "mismatched": 1, "invalid": 1})
        self.assertEqual([case["correlation_reused_with"] for case in report["cases"]],
                         [[2], [1, 3], [2]])
        self.assertEqual(report["review_queue"], [
            {"index": 1, "reasons": ["correlation_mismatch", "correlation_reuse"]},
            {"index": 2, "reasons": ["invalid_pair", "correlation_reuse"]},
            {"index": 3, "reasons": ["mt5_reconciliation_required", "correlation_reuse"]},
        ])
        self.assertNotIn("private", output)

    def test_archive_correlation_rejects_malformed_metadata_without_echo(self):
        entries = [("one", MT5_ALERT, simulated_ack("MT5"))]
        base = {"name": "one", "alert": "one.alert.json", "ack": "one.ack.json"}
        for correlation in (
            None, {}, {"request_id": "private"},
            {"request_id": "private", "acknowledgement_id": True},
            {"request_id": "private", "acknowledgement_id": ""},
            {"request_id": "private", "acknowledgement_id": "bad id"},
            {"request_id": "private", "acknowledgement_id": "a" * 129},
            {"request_id": "private", "acknowledgement_id": "valid", "extra": 1},
        ):
            with self.subTest(correlation=correlation):
                code, output, error = self.run_batch(
                    entries, manifest=[{**base, "correlation": correlation}])
                self.assertEqual((code, output), (1, ""))
                self.assertIn("Manifest case 1", error)
                self.assertNotIn("private", error)

    def test_batch_continues_after_mismatch_and_invalid_record(self):
        code, output, error = self.run_batch([
            ("match", MT5_ALERT, mt5_ack()),
            ("mismatch", SOLANA_ALERT.replace(b"1.139", b"1.129"), quote_ack()),
            ("broken", MT5_ALERT, b"private-invalid-ack"),
            ("last", SOLANA_ALERT, quote_ack()),
        ])
        self.assertEqual(code, 1)
        self.assertNotIn("Archive report failed:", error)
        report = json.loads(output)
        self.assertEqual(report["counts"], {"matched": 2, "mismatched": 1, "invalid": 1})
        self.assertEqual(report["status"], "invalid")
        self.assertEqual([case["name"] for case in report["cases"]],
                         ["match", "mismatch", "broken", "last"])
        self.assertEqual(report["cases"][1]["report"]["context_comparison"]["mismatched_fields"],
                         ["slippage_bps"])
        self.assertTrue(report["cases"][0]["report"]["reconciliation_required"])
        self.assertNotIn("private", output)

    def test_batch_mixes_simulated_and_reconciliation_outcomes(self):
        code, output, error = self.run_batch([
            ("captured", MT5_ALERT, simulated_ack("MT5")),
            ("uncertain", MT5_ALERT, mt5_ack()),
            ("different", SOLANA_ALERT.replace(b"1.139", b"1.129"), simulated_ack("Solana")),
            ("quoted", SOLANA_ALERT, quote_ack()),
        ])
        self.assertEqual((code, error), (2, ""))
        report = json.loads(output)
        self.assertEqual(report["counts"], {"matched": 3, "mismatched": 1, "invalid": 0})
        self.assertEqual([case["report"]["status"] for case in report["cases"]],
                         ["simulated", "execution_unknown", "simulated", "quote_only"])
        self.assertTrue(report["cases"][1]["report"]["reconciliation_required"])
        self.assertNotIn("private", output)

    def test_batch_review_queue_keeps_comparison_and_reconciliation_separate(self):
        code, output, error = self.run_batch([
            ("simulated", MT5_ALERT, simulated_ack("MT5")),
            ("unknown", MT5_ALERT, mt5_ack()),
            ("partial", MT5_ALERT, mt5_ack("partially_executed")),
            ("quote", SOLANA_ALERT, quote_ack()),
        ])
        self.assertEqual((code, error), (0, ""))
        report = json.loads(output)
        self.assertEqual(report["status"], "matched")
        self.assertEqual(report["review_queue"], [
            {"name": "unknown", "reasons": ["mt5_reconciliation_required"]},
            {"name": "partial", "reasons": ["mt5_reconciliation_required"]},
        ])
        code, output, error = self.run_batch([
            ("different", MT5_ALERT.replace(b'"volume":1', b'"volume":2'), mt5_ack()),
            ("broken", MT5_ALERT, b"private-invalid-ack"),
            ("last", SOLANA_ALERT.replace(b"1.139", b"1.129"), quote_ack()),
        ])
        self.assertEqual((code, error), (1, ""))
        self.assertEqual(json.loads(output)["review_queue"], [
            {"name": "different", "reasons": ["mt5_reconciliation_required", "intent_mismatch"]},
            {"name": "broken", "reasons": ["invalid_pair"]},
            {"name": "last", "reasons": ["intent_mismatch"]},
        ])
        self.assertNotIn("private", output)

    def test_require_clear_review_preserves_report_and_comparison_precedence(self):
        cases = [
            (MT5_ALERT, simulated_ack("MT5"), 0),
            (SOLANA_ALERT, quote_ack(), 0),
            (MT5_ALERT, mt5_ack(), 3),
            (MT5_ALERT, mt5_ack("partially_executed"), 3),
            (MT5_ALERT.replace(b'"volume":1', b'"volume":2'), mt5_ack(), 2),
            (MT5_ALERT, b"invalid", 1),
        ]
        for alert, ack, expected in cases:
            with self.subTest(expected=expected, ack=ack):
                default = self.run_report(alert, ack)
                strict = self.run_report(alert, ack, "--require-clear-review")
                self.assertEqual(strict, (expected, *default[1:]))
                entries = [("sample", alert, ack)]
                default = self.run_batch(entries)
                strict = self.run_batch(entries, options=("--require-clear-review",))
                self.assertEqual(strict, (expected, *default[1:]))

    def test_require_clear_review_checks_all_batch_cases(self):
        cases = [("unknown", MT5_ALERT, mt5_ack()),
                 ("good", SOLANA_ALERT, quote_ack())]
        code, output, error = self.run_batch(cases, options=("--require-clear-review",))
        self.assertEqual((code, error), (3, ""))
        self.assertEqual(json.loads(output)["counts"], {
            "matched": 2, "mismatched": 0, "invalid": 0})

    def test_review_summary_omits_values_and_preserves_review_outcomes(self):
        entries = [
            ("private-unknown", MT5_ALERT, mt5_ack()),
            ("private-partial", MT5_ALERT.replace(b'"volume":1', b'"volume":2'),
             mt5_ack("partially_executed")),
            ("private-broken", MT5_ALERT, b"private-invalid-ack"),
            ("private-quote", SOLANA_ALERT, quote_ack()),
            ("private-simulation", MT5_ALERT, simulated_ack("MT5")),
        ]
        code, output, error = self.run_batch(
            entries, options=("--review-summary", "--require-clear-review"))
        self.assertEqual((code, error), (1, ""))
        report = json.loads(output)
        self.assertEqual(report["report_format"], "redacted_review_summary")
        self.assertEqual(report["counts"], {"matched": 3, "mismatched": 1, "invalid": 1})
        self.assertEqual(report["review_queue"], [
            {"index": 1, "reasons": ["mt5_reconciliation_required"]},
            {"index": 2, "reasons": ["mt5_reconciliation_required", "intent_mismatch"]},
            {"index": 3, "reasons": ["invalid_pair"]},
        ])
        self.assertEqual(report["cases"], [
            {"index": 1, "status": "matched", "platform": "MT5",
             "acknowledgement_status": "execution_unknown", "mismatched_fields": []},
            {"index": 2, "status": "mismatched", "platform": "MT5",
             "acknowledgement_status": "partially_executed", "mismatched_fields": ["requested_volume"]},
            {"index": 3, "status": "invalid"},
            {"index": 4, "status": "matched", "platform": "Solana",
             "acknowledgement_status": "quote_only", "mismatched_fields": []},
            {"index": 5, "status": "matched", "platform": "MT5",
             "acknowledgement_status": "simulated", "mismatched_fields": []},
        ])
        for value in ("private", "EURUSD", TOKEN, "9223372036854775807",
                      "18446744073709551615", "reported_fill", "100000000"):
            self.assertNotIn(value, output)

    def test_review_summary_single_and_batch_keep_exit_codes(self):
        for alert, ack, expected in (
            (MT5_ALERT, simulated_ack("MT5"), 0),
            (SOLANA_ALERT, quote_ack(), 0),
            (MT5_ALERT, mt5_ack(), 3),
            (MT5_ALERT.replace(b'"volume":1', b'"volume":2'), mt5_ack(), 2),
        ):
            with self.subTest(expected=expected, ack=ack["status"]):
                options = ("--review-summary", "--require-clear-review")
                single = self.run_report(alert, ack, *options)
                batch = self.run_batch([("private-label", alert, ack)], options=options)
                self.assertEqual((single[0], batch[0]), (expected, expected))
                self.assertEqual((single[2], batch[2]), ("", ""))
                single_report, batch_report = map(json.loads, (single[1], batch[1]))
                self.assertEqual(single_report, batch_report)
                self.assertNotIn("private", single[1] + batch[1])

    def test_batch_exit_codes(self):
        for alert, expected_code, status in (
            (MT5_ALERT, 0, "matched"),
            (MT5_ALERT.replace(b'"volume":1', b'"volume":2'), 2, "mismatched"),
        ):
            with self.subTest(status=status):
                code, output, error = self.run_batch([("sample", alert, mt5_ack())])
                self.assertEqual((code, error), (expected_code, ""))
                self.assertEqual(json.loads(output)["status"], status)

    def test_batch_manifest_structure_and_path_containment(self):
        entries = [("good", MT5_ALERT, mt5_ack())]
        duplicate = {"name": "same", "alert": "good.alert.json", "ack": "good.ack.json"}
        for manifest in ([], [duplicate, duplicate], [{"name": "bad/name", "alert": "a", "ack": "b"}]):
            with self.subTest(manifest=manifest):
                code, output, error = self.run_batch(entries, manifest)
                self.assertEqual((code, output), (1, ""))
                self.assertIn("Archive report failed:", error)
        manifest = [{"name": "escape", "alert": "../private.json", "ack": "good.ack.json"},
                    {"name": "good", "alert": "good.alert.json", "ack": "good.ack.json"}]
        code, output, error = self.run_batch(entries, manifest)
        self.assertEqual((code, error), (1, ""))
        self.assertEqual(json.loads(output)["counts"], {"matched": 1, "mismatched": 0, "invalid": 1})
        self.assertNotIn("private.json", output)

    def test_batch_missing_acknowledgements_require_review_even_without_flag(self):
        entries = [
            ("private-mt5", MT5_ALERT, None),
            ("private-quote", SOLANA_ALERT, quote_ack()),
            ("private-rejected", b'{"engine":"mt5","engine":"private"}', None),
            ("private-solana", SOLANA_ALERT, None),
        ]
        for options in ((), ("--require-clear-review",), ("--review-summary",)):
            with self.subTest(options=options):
                code, output, error = self.run_batch(entries, options=options)
                self.assertEqual((code, error), (3, ""))
                report = json.loads(output)
                self.assertEqual(report["status"], "needs_review")
                self.assertEqual(report["counts"], {
                    "matched": 1, "mismatched": 0, "invalid": 0,
                    "missing_acknowledgement": 3})
                self.assertEqual([c["status"] for c in report["cases"]],
                                 ["missing_acknowledgement", "matched",
                                  "missing_acknowledgement", "missing_acknowledgement"])
                self.assertEqual([item["reasons"] for item in report["review_queue"]],
                                 [["missing_acknowledgement"]] * 3)
                for index, http_status, platform in ((0, 200, "MT5"), (2, 422, None),
                                                      (3, 200, "Solana")):
                    case = report["cases"][index]
                    if "--review-summary" in options:
                        self.assertEqual(case["historical_outcome"], "unknown")
                        self.assertEqual(case["current_http_status"], http_status)
                        self.assertEqual(case["platform"], platform)
                        self.assertIsNone(case["mismatched_fields"])
                    else:
                        detail = case["report"]
                        self.assertEqual(detail["historical_outcome"], "unknown")
                        self.assertTrue(detail["reconciliation_required"])
                        self.assertEqual(detail["current_inspection"]["http_status"], http_status)
                        self.assertNotIn("context_comparison", detail)
                if "--review-summary" in options:
                    self.assertEqual([item["index"] for item in report["review_queue"]], [1, 3, 4])
                    for value in ("private", "EURUSD", TOKEN, "100000000",
                                  "9223372036854775807", "duplicate_json_key"):
                        self.assertNotIn(value, output)

    def test_batch_missing_acknowledgement_preserves_error_precedence(self):
        entries = [("absent", MT5_ALERT, None),
                   ("different", MT5_ALERT.replace(b'"volume":1', b'"volume":2'),
                    simulated_ack("MT5"))]
        for extra, expected in (([], 2), ([("bad", b"", None)], 1)):
            with self.subTest(expected=expected):
                code, output, error = self.run_batch(entries + extra, options=("--review-summary",))
                self.assertEqual((code, error), (expected, ""))
                report = json.loads(output)
                self.assertEqual(report["counts"], {
                    "matched": 0, "mismatched": 1, "invalid": int(expected == 1),
                    "missing_acknowledgement": 1})
                self.assertEqual(report["review_queue"][0], {
                    "index": 1, "reasons": ["missing_acknowledgement"]})

    def test_missing_acknowledgement_request_ids_participate_in_reuse_review(self):
        entries = [
            ("absent", MT5_ALERT, None),
            ("saved", SOLANA_ALERT, quote_ack()),
            ("absent-again", MT5_ALERT, None),
            ("unique", MT5_ALERT, None),
        ]
        manifest = [
            {"name": name, "alert": f"{name}.alert.json",
             "ack": None if saved is None else f"{name}.ack.json",
             "correlation": {"request_id": identifier, **(
                 {"acknowledgement_id": identifier} if saved is not None else {})}}
            for (name, _, saved), identifier in zip(
                entries, ("private:shared", "private:shared", "private:shared", "private:unique"))
        ]
        for options in ((), ("--review-summary", "--require-clear-review")):
            with self.subTest(options=options):
                code, output, error = self.run_batch(entries, manifest=manifest, options=options)
                self.assertEqual((code, error), (3, ""))
                report = json.loads(output)
                self.assertEqual(report["status"], "needs_review")
                self.assertEqual(report["counts"], {
                    "matched": 1, "mismatched": 0, "invalid": 0,
                    "missing_acknowledgement": 3})
                cases = report["cases"]
                self.assertEqual([case.get("correlation_reused_with") for case in cases],
                                 [[2, 3], [1, 3], [1, 2], None])
                redacted = "--review-summary" in options
                statuses = [case["correlation_status"] if redacted else
                            case["report"]["correlation_comparison"]["status"]
                            for case in cases]
                self.assertEqual(statuses, ["acknowledgement_missing", "matched",
                                           "acknowledgement_missing", "acknowledgement_missing"])
                self.assertEqual([item["reasons"] for item in report["review_queue"]], [
                    ["missing_acknowledgement", "correlation_reuse"], ["correlation_reuse"],
                    ["missing_acknowledgement", "correlation_reuse"], ["missing_acknowledgement"]])
                for index in (0, 2, 3):
                    detail = cases[index] if redacted else cases[index]["report"]
                    self.assertEqual(detail["historical_outcome"], "unknown")
                self.assertNotIn("private:", output)

    def test_batch_missing_acknowledgement_requires_explicit_null(self):
        entries = [("one", MT5_ALERT, None)]
        base = {"name": "one", "alert": "one.alert.json", "ack": None}
        code, output, error = self.run_batch(entries, manifest=[{**base, "ack": "absent.json"}])
        self.assertEqual((code, error), (1, ""))
        self.assertEqual(json.loads(output)["counts"], {"matched": 0, "mismatched": 0, "invalid": 1})
        for entry in ({"name": "one", "alert": "one.alert.json"},
                      {**base, "correlation": {"request_id": "id", "acknowledgement_id": "id"}},
                      {**base, "correlation": {"request_id": "id", "acknowledgement_id": None}},
                      {**base, "correlation": {"request_id": "private bad"}},
                      {**base, "correlation": {"request_id": True}},
                      {**base, "correlation": {"request_id": ""}},
                      {**base, "correlation": {"request_id": "a" * 129}},
                      {**base, "correlation": {"acknowledgement_id": "id"}},
                      {**base, "correlation": {}}):
            with self.subTest(entry=entry):
                code, output, error = self.run_batch(entries, manifest=[entry])
                self.assertEqual((code, output), (1, ""))
                self.assertIn("Manifest case 1", error)

    def test_missing_acknowledgement_review(self):
        for alert, current_status, platform, expected_http in (
            (MT5_ALERT, "simulated", "MT5", 200),
            (SOLANA_ALERT, "simulated", "Solana", 200),
            (b'{"engine":"mt5","engine":"private"}', "rejected", None, 422),
            (b'\xff', "rejected", None, 400),
        ):
            with self.subTest(current_status=current_status, platform=platform, http=expected_http):
                for summary in (False, True):
                    with tempfile.TemporaryDirectory() as directory:
                        path = Path(directory) / "private-alert.json"
                        path.write_bytes(alert)
                        stdout, stderr = io.StringIO(), io.StringIO()
                        options = ["--missing-ack-alert", str(path)]
                        if summary:
                            options.append("--review-summary")
                        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1",
                                                     "WEDGE_ENABLE_SOLANA_QUOTES": "1",
                                                     "DISCORD_WEBHOOK_URL": "https://example.invalid"}), \
                                patch.object(webhook, "execute_mt5_order") as mt5, \
                                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                                patch.object(httpx.HTTPTransport, "handle_request",
                                             side_effect=AssertionError("network prohibited")) as sync_http, \
                                patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                             side_effect=AssertionError("network prohibited")) as async_http, \
                                redirect_stdout(stdout), redirect_stderr(stderr):
                            code = main(options)
                        self.assertEqual((code, stderr.getvalue()), (3, ""))
                        mt5.assert_not_called()
                        solana.assert_not_awaited()
                        sync_http.assert_not_called()
                        async_http.assert_not_called()
                        self.assertEqual(path.read_bytes(), alert)
                        self.assertEqual(set(Path(directory).iterdir()), {path})
                        report = json.loads(stdout.getvalue())
                        self.assertEqual(report["status"], "missing_acknowledgement")
                        self.assertEqual(report["historical_outcome"], "unknown")
                        self.assertTrue(report["reconciliation_required"])
                        self.assertEqual(report["review_reasons"], ["missing_acknowledgement"])
                        current = report["current_inspection"]
                        self.assertEqual(current["status"], current_status)
                        self.assertEqual(current["http_status"], expected_http)
                        self.assertEqual(current.get("platform"), platform)
                        self.assertNotIn("context_comparison", report)
                        if summary:
                            self.assertEqual(set(current), {"status", "http_status", "platform"})
                            for value in ("private", "EURUSD", TOKEN, "9223372036854775807",
                                          "100000000", "details", "issues"):
                                self.assertNotIn(value, stdout.getvalue())
                        elif platform == "MT5":
                            self.assertEqual(current["details"]["magic_number"], "9223372036854775807")
                        elif platform == "Solana":
                            self.assertEqual(current["details"]["slippage_bps"], 113)

    def test_missing_acknowledgement_invalid_file_and_conflicting_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-alert.json"
            for data in (None, b"", b"x" * 16385):
                if data is not None:
                    path.write_bytes(data)
                with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                    code = main(["--missing-ack-alert", str(path)])
                self.assertEqual((code, stdout.getvalue()), (1, ""))
                self.assertNotIn("private-alert", stderr.getvalue())
            for options in (["--manifest", str(path)], [str(path), str(path)]):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                    main(["--missing-ack-alert", str(path), *options])
                self.assertEqual(exc.exception.code, 2)
