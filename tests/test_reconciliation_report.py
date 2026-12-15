import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from reconciliation_report import ReportError, main, report_from_bytes


def acknowledgement(status="execution_unknown"):
    details = {
        "symbol": "EURUSD", "action": "buy", "requested_volume": 1.0,
        "magic_number": str(2**63 - 1),
    }
    if status == "partially_executed":
        details.update(ticket=2**64 - 1, volume=0.25, price=1.2,
                       comment="partial", retcode=10010, partial=True)
    else:
        details["message"] = "Check the terminal."
    return {"status": status, "platform": "MT5", "details": details}


def encode(body):
    return json.dumps(body).encode("utf-8")


def simulated_acknowledgement():
    return {"status": "simulated", "platform": "MT5", "details": {
        "mock": True, "symbol": "EURUSD", "action": "buy", "volume": 1.0,
        "magic_number": str(2**63 - 1), "comment": "private simulation comment",
    }}


class ReconciliationReportTests(unittest.TestCase):
    def test_batch_review_is_redacted_and_preserves_every_outcome(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "private-unknown.json").write_bytes(encode(acknowledgement()))
            (root / "partial.json").write_bytes(encode(acknowledgement("partially_executed")))
            simulation = simulated_acknowledgement()
            (root / "sim.json").write_bytes(encode(simulation))
            simulation["details"]["symbol"] = "GBPUSD"
            (root / "different.json").write_bytes(encode(simulation))
            manifest = root / "manifest.json"
            entries = [
                {"ack": "private-unknown.json", "simulation": "sim.json"},
                {"ack": "partial.json", "simulation": "different.json"},
                {"ack": "partial.json", "simulation": None},
                {"ack": "private-unknown.json", "simulation": "missing.json"},
                {"ack": "../outside.json", "simulation": None},
            ]
            for size, exit_code, status in ((1, 3, "needs_review"), (2, 2, "mismatched"),
                                             (3, 2, "mismatched"), (5, 1, "invalid")):
                manifest.write_bytes(encode(entries[:size]))
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    self.assertEqual(main(["--manifest", str(manifest)]), exit_code)
                self.assertEqual(error.getvalue(), "")
                report = json.loads(output.getvalue())
                self.assertEqual(report["status"], status)
                self.assertEqual(len(report["cases"]), size)
                self.assertEqual(report["cases"][0], {
                    "index": 1, "acknowledgement_status": "execution_unknown",
                    "status": "matched", "mismatched_fields": [],
                    "reconciliation_required": True,
                })
                for secret in ("EURUSD", "GBPUSD", "private-unknown", "9223372036854775807",
                               "18446744073709551615", "private simulation comment"):
                    self.assertNotIn(secret, output.getvalue())
                if size >= 2:
                    self.assertEqual(report["cases"][1]["mismatched_fields"], ["symbol"])
                if size >= 3:
                    self.assertEqual(report["cases"][2]["status"], "not_compared")
                    self.assertIsNone(report["cases"][2]["mismatched_fields"])
                if size == 5:
                    self.assertEqual(report["counts"], {
                        "matched": 1, "mismatched": 1, "not_compared": 1, "invalid": 2,
                    })
                    self.assertEqual(report["cases"][3]["invalid_side"], "simulation")
                    self.assertEqual(report["cases"][4]["invalid_side"], "ack")
                    self.assertTrue(all(case["reconciliation_required"] for case in report["cases"]))
                junit, junit_error = io.StringIO(), io.StringIO()
                with redirect_stdout(junit), redirect_stderr(junit_error):
                    self.assertEqual(main(["--manifest", str(manifest), "--review-junit"]), exit_code)
                self.assertEqual(junit_error.getvalue(), "")
                xml = ET.fromstring(junit.getvalue())
                errors = report["counts"]["invalid"]
                self.assertEqual(xml.attrib, {"name": "mt5-reconciliation-review", "tests": str(size),
                                             "failures": str(size - errors), "errors": str(errors)})
                cases = xml.findall("testcase")
                self.assertEqual([case.get("name") for case in cases],
                                 [f"case-{index:02d}" for index in range(1, size + 1)])
                self.assertEqual([list(case)[0].get("type") for case in cases],
                                 ["reconciliation_required", "intent_mismatch", "missing_simulation",
                                  "invalid_evidence", "invalid_evidence"][:size])
                self.assertEqual(cases[0].find("failure").get("message"),
                                 "acknowledgement=execution_unknown; matching intent is not execution evidence")
                if size >= 2:
                    self.assertEqual(cases[1].find("failure").get("message"),
                                     "acknowledgement=partially_executed; fields=symbol")
                if size == 5:
                    self.assertEqual(cases[3].find("error").get("message"), "side=simulation")
                    self.assertEqual(cases[4].find("error").get("message"), "side=ack")
                for secret in ("EURUSD", "GBPUSD", "private-unknown", "9223372036854775807",
                               "18446744073709551615", "private simulation comment", str(root)):
                    self.assertNotIn(secret, junit.getvalue())

    def test_batch_manifest_rejects_bad_structure_and_combined_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            for raw in (b"[]", b'[{"ack":"a","ack":"b","simulation":null}]',
                        b'[{"ack":"a"}]', b" " * 16385,
                        encode([{"ack": "a", "simulation": None}] * 33)):
                manifest.write_bytes(raw)
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    self.assertEqual(main(["--manifest", str(manifest)]), 1)
                self.assertEqual(output.getvalue(), "")
                self.assertNotIn(str(manifest), error.getvalue())
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    self.assertEqual(main(["--manifest", str(manifest), "--review-junit"]), 1)
                xml = ET.fromstring(output.getvalue())
                self.assertEqual(xml.attrib, {"name": "mt5-reconciliation-review", "tests": "1",
                                             "failures": "0", "errors": "1"})
                self.assertEqual(xml.find("testcase/error").get("type"), "invalid_manifest")
                self.assertNotIn(str(manifest), output.getvalue() + error.getvalue())
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(["--manifest", str(manifest), "ack.json"])
            self.assertEqual(exc.exception.code, 2)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(["ack.json", "--review-junit"])
            self.assertEqual(exc.exception.code, 2)

    def test_partial_report_preserves_identifiers(self):
        report = report_from_bytes(encode(acknowledgement("partially_executed")))
        self.assertEqual(report["source"], "saved_acknowledgement_unverified")
        self.assertTrue(report["reconciliation_required"])
        self.assertEqual(report["magic_number"], str(2**63 - 1))
        self.assertEqual(report["reported_fill"], {
            "ticket": str(2**64 - 1), "volume": 0.25, "price": 1.2,
        })
        self.assertNotIn("comment", report["reported_fill"])

    def test_unknown_does_not_invent_fill(self):
        report = report_from_bytes(encode(acknowledgement()))
        self.assertTrue(report["reconciliation_required"])
        self.assertEqual(report["status"], "execution_unknown")
        self.assertNotIn("reported_fill", report)
        self.assertNotIn("ticket", report)

    def test_rejects_mismatched_or_invalid_acknowledgements(self):
        for field, value in (("ticket", True), ("ticket", -1), ("ticket", 2**64),
                             ("volume", 1.0), ("volume", 0), ("price", float("inf")),
                             ("retcode", 10009), ("partial", 1),
                             ("magic_number", str(2**63)), ("requested_volume", True)):
            with self.subTest(field=field, value=value):
                body = acknowledgement("partially_executed")
                body["details"][field] = value
                with self.assertRaises(ReportError):
                    report_from_bytes(encode(body))
        for status in ("success", "simulated", "quote_only"):
            with self.subTest(status=status), self.assertRaises(ReportError):
                report_from_bytes(encode(acknowledgement(status)))
        body = acknowledgement()
        body["details"]["ticket"] = 42
        with self.assertRaises(ReportError):
            report_from_bytes(encode(body))

    def test_rejects_ambiguous_or_malformed_json(self):
        for raw in (b'', b'[]', b'\xef\xbb\xbf{}', b'{"status":"a","status":"b"}',
                    b'[' * 65 + b']' * 65, b' ' * 65537, b'{"x":NaN}'):
            with self.subTest(raw=raw[:32]), self.assertRaises(ReportError):
                report_from_bytes(raw)

    def test_saved_mt5_context_rejects_symbols_ingress_cannot_accept(self):
        for symbol in ("EUR\nUSD", "EUR\x00USD", "EUR\u2028USD", "EUR\u202eUSD",
                       "EUR\ud800USD", "X" * 129, " EURUSD", "EURUSD "):
            for status in ("execution_unknown", "partially_executed"):
                with self.subTest(symbol=repr(symbol), status=status):
                    ack = acknowledgement(status)
                    simulation = simulated_acknowledgement()
                    ack["details"]["symbol"] = symbol
                    simulation["details"]["symbol"] = symbol
                    with self.assertRaises(ReportError):
                        report_from_bytes(encode(ack), encode(simulation))
                    with self.assertRaises(ReportError):
                        report_from_bytes(encode(acknowledgement(status)), encode(simulation))

    def test_valid_normalized_unicode_and_broker_symbols_still_match(self):
        for symbol in ("EURUSD.pro", "Index Cash", "\u00c9URO", "X" * 128):
            with self.subTest(symbol=symbol):
                ack = acknowledgement()
                simulation = simulated_acknowledgement()
                ack["details"]["symbol"] = symbol
                simulation["details"]["symbol"] = symbol
                report = report_from_bytes(encode(ack), encode(simulation))
                self.assertEqual(report["context_comparison"]["status"], "matched")
                self.assertTrue(report["reconciliation_required"])

    def test_saved_acknowledgements_reject_unrenderable_omitted_metadata(self):
        for status, field in (("execution_unknown", "message"), ("partially_executed", "comment")):
            with self.subTest(status=status):
                ack = acknowledgement(status)
                ack["details"][field] = "\ud800"
                with self.assertRaises(ReportError):
                    report_from_bytes(encode(ack))
        simulation = simulated_acknowledgement()
        simulation["details"]["comment"] = "\ud800"
        with self.assertRaises(ReportError):
            report_from_bytes(encode(acknowledgement()), encode(simulation))

    def test_cli_writes_only_report_and_redacts_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ack.json"
            path.write_bytes(encode(acknowledgement()))
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main([str(path)]), 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "execution_unknown")
            self.assertEqual(error.getvalue(), "")
            path.write_bytes(b'private-invalid-value')
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main([str(path)]), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn("private-invalid-value", error.getvalue())

    def test_compare_simulation_context_matches_both_reconciliation_outcomes(self):
        for status in ("execution_unknown", "partially_executed"):
            with self.subTest(status=status):
                report = report_from_bytes(
                    encode(acknowledgement(status)), encode(simulated_acknowledgement()))
                self.assertEqual(report["context_comparison"], {
                    "status": "matched", "mismatched_fields": [],
                })
                self.assertTrue(report["reconciliation_required"])
                self.assertNotIn("private simulation comment", json.dumps(report))

    def test_comparison_lists_all_mismatched_context_fields(self):
        simulation = simulated_acknowledgement()
        simulation["details"].update(symbol="GBPUSD", action="sell", volume=0.5,
                                     magic_number="0")
        report = report_from_bytes(encode(acknowledgement()), encode(simulation))
        self.assertEqual(report["context_comparison"], {
            "status": "mismatched",
            "mismatched_fields": ["symbol", "action", "requested_volume", "magic_number"],
        })
        self.assertNotIn("GBPUSD", json.dumps(report))
        self.assertTrue(report["reconciliation_required"])

    def test_compare_rejects_non_simulated_or_invalid_context(self):
        for field, value in (("mock", False), ("volume", True), ("volume", 0),
                             ("symbol", ""), ("magic_number", 42),
                             ("magic_number", str(2**63)), ("action", "close")):
            with self.subTest(field=field, value=value):
                simulation = simulated_acknowledgement()
                simulation["details"][field] = value
                with self.assertRaises(ReportError):
                    report_from_bytes(encode(acknowledgement()), encode(simulation))
        for field, value in (("status", "success"), ("platform", "Solana")):
            simulation = simulated_acknowledgement()
            simulation[field] = value
            with self.assertRaises(ReportError):
                report_from_bytes(encode(acknowledgement()), encode(simulation))
        for raw in (b'', b'{"status":"a","status":"b"}', b' ' * 65537):
            with self.assertRaises(ReportError):
                report_from_bytes(encode(acknowledgement()), raw)

    def test_cli_comparison_exit_codes_and_redacted_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            ack = Path(directory) / "ack.json"
            simulation = Path(directory) / "simulation.json"
            ack.write_bytes(encode(acknowledgement()))
            body = simulated_acknowledgement()
            for expected, expected_status in ((0, "matched"), (2, "mismatched")):
                simulation.write_bytes(encode(body))
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    self.assertEqual(main([str(ack), "--simulation-file", str(simulation)]), expected)
                self.assertEqual(json.loads(output.getvalue())["context_comparison"]["status"],
                                 expected_status)
                self.assertEqual(error.getvalue(), "")
                body["details"]["symbol"] = "GBPUSD"
            simulation.write_bytes(b'private-invalid-value')
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main([str(ack), "--simulation-file", str(simulation)]), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn("private-invalid-value", error.getvalue())
