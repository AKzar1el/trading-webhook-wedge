import io
import json
import tempfile
import unittest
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


class ReconciliationReportTests(unittest.TestCase):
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
