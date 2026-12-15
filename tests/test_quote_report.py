import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from quote_report import MAX_QUOTE_ACK_BYTES, QuoteReportError, main, report_from_bytes


WSOL = "So11111111111111111111111111111111111111112"
TOKEN = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def simulated():
    return {"status": "simulated", "platform": "Solana", "details": {
        "mock": True, "input_mint": WSOL, "output_mint": TOKEN,
        "amount": 100000000, "slippage_bps": 113, "comment": "private comment",
    }}


def quoted():
    output = 2**64 - 1
    return {"status": "quote_only", "platform": "Solana", "details": {
        "status": "quote_only", "info": "private info", "quote": {
            "inputMint": WSOL, "outputMint": TOKEN, "inAmount": "100000000",
            "outAmount": str(output), "otherAmountThreshold": str(output * 9887 // 10000),
            "swapMode": "ExactIn", "slippageBps": 113, "routePlan": [{"secret": "private route"}],
        },
    }}


def encode(body):
    return json.dumps(body).encode("utf-8")


class QuoteReportTests(unittest.TestCase):
    def test_matched_report_preserves_unsigned_64_bit_amounts_without_network(self):
        with patch("solana_executor.httpx.AsyncClient", side_effect=AssertionError("network prohibited")):
            report = report_from_bytes(encode(quoted()), encode(simulated()))
        self.assertEqual(report["source"], "saved_acknowledgement_unverified")
        self.assertEqual(report["status"], "quote_only")
        self.assertEqual(report["context_comparison"], {"status": "matched", "mismatched_fields": []})
        self.assertEqual(report["quoted_out_amount"], str(2**64 - 1))
        self.assertEqual(report["minimum_out_amount"], str((2**64 - 1) * 9887 // 10000))
        self.assertNotIn("private", json.dumps(report))

    def test_valid_different_intent_reports_all_fields(self):
        simulation = simulated()
        simulation["details"].update(input_mint=TOKEN, output_mint=WSOL, amount=1, slippage_bps=100)
        report = report_from_bytes(encode(quoted()), encode(simulation))
        self.assertEqual(report["context_comparison"], {
            "status": "mismatched",
            "mismatched_fields": ["input_mint", "output_mint", "amount", "slippage_bps"],
        })

    def test_invalid_quotes_are_not_misclassified_as_mismatches(self):
        for field, value in (
            ("inputMint", TOKEN), ("outputMint", "not-a-mint"), ("inAmount", "01"),
            ("inAmount", str(2**53)), ("inAmount", 1), ("inAmount", "0"),
            ("slippageBps", True), ("slippageBps", 10001), ("swapMode", "ExactOut"),
            ("outAmount", "0"), ("outAmount", str(2**64)), ("otherAmountThreshold", "0"),
            ("otherAmountThreshold", str(2**64)), ("error", "private error"),
        ):
            with self.subTest(field=field, value=value):
                body = quoted()
                body["details"]["quote"][field] = value
                with self.assertRaises(QuoteReportError):
                    report_from_bytes(encode(body), encode(simulated()))

    def test_invalid_simulation_and_saved_wire_data(self):
        for field, value in (
            ("mock", False), ("amount", True), ("amount", 1.0), ("amount", 2**53),
            ("slippage_bps", 10001), ("slippage_bps", False), ("output_mint", WSOL),
        ):
            with self.subTest(field=field, value=value):
                body = simulated()
                body["details"][field] = value
                with self.assertRaises(QuoteReportError):
                    report_from_bytes(encode(quoted()), encode(body))
        for raw in (b"", b" " * (MAX_QUOTE_ACK_BYTES + 1), b'{"a":1,"a":2}',
                    b'{"a":NaN}', b'{"a":1e999}', b'{"a":' + b'9'*641 + b'}',
                    b"[" * 67 + b"]" * 67, b'\xef\xbb\xbf{}'):
            with self.subTest(raw=raw[:32]), self.assertRaises(QuoteReportError):
                report_from_bytes(raw, encode(simulated()))
        for body in (simulated(), {"status": "quote_only", "platform": "MT5", "details": {}}):
            with self.assertRaises(QuoteReportError):
                report_from_bytes(encode(body), encode(simulated()))

    def test_cli_match_mismatch_and_invalid_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            quote_path = Path(directory) / "quote.json"
            simulation_path = Path(directory) / "simulation.json"
            quote_path.write_bytes(encode(quoted()))
            simulation = simulated()
            for expected, comparison in ((0, "matched"), (2, "mismatched")):
                simulation_path.write_bytes(encode(simulation))
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    self.assertEqual(main([str(quote_path), str(simulation_path)]), expected)
                self.assertEqual(json.loads(output.getvalue())["context_comparison"]["status"], comparison)
                self.assertEqual(error.getvalue(), "")
                simulation["details"]["amount"] = 1
            quote_path.write_bytes(b"private-invalid-value")
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main([str(quote_path), str(simulation_path)]), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn("private-invalid-value", error.getvalue())

    def test_explicit_quote_only_inspection_without_saved_simulation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quote.json"
            raw = encode(quoted())
            path.write_bytes(raw)
            output, error = io.StringIO(), io.StringIO()
            with patch("solana_executor.httpx.AsyncClient", side_effect=AssertionError("network prohibited")), \
                    redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main([str(path), "--inspect-only"]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["source"], "saved_acknowledgement_unverified")
            self.assertEqual(report["context_comparison"], {
                "status": "not_compared", "mismatched_fields": None,
            })
            self.assertEqual(report["quoted_out_amount"], str(2**64 - 1))
            self.assertEqual(report["minimum_out_amount"], str((2**64 - 1) * 9887 // 10000))
            self.assertNotIn("private", output.getvalue())
            self.assertEqual(error.getvalue(), "")
            self.assertEqual(path.read_bytes(), raw)

    def test_inspection_requires_explicit_mode_and_valid_quote(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quote.json"
            path.write_bytes(encode(quoted()))
            for args in ([str(path)], [str(path), str(path), "--inspect-only"]):
                with self.subTest(args=args), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as exc:
                        main(args)
                    self.assertEqual(exc.exception.code, 2)
            body = quoted()
            body["details"]["quote"]["otherAmountThreshold"] = "1"
            path.write_bytes(encode(body))
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main([str(path), "--inspect-only"]), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn("private", error.getvalue())

    def test_batch_quote_review_retains_all_outcomes_and_redacts_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            quote_path = root / "private-quote.json"
            simulation_path = root / "private-simulation.json"
            changed_path = root / "private-changed.json"
            invalid_path = root / "private-invalid.json"
            manifest = root / "private-manifest.json"
            quote_path.write_bytes(encode(quoted()))
            simulation_path.write_bytes(encode(simulated()))
            changed = simulated()
            changed["details"]["amount"] = 1
            changed_path.write_bytes(encode(changed))
            invalid_path.write_bytes(b"private-invalid-body")
            entries = [
                {"quote": quote_path.name, "simulation": simulation_path.name},
                {"quote": quote_path.name, "simulation": None},
                {"quote": quote_path.name, "simulation": changed_path.name},
                {"quote": invalid_path.name, "simulation": None},
                {"quote": quote_path.name, "simulation": invalid_path.name},
                {"quote": "../private-outside.json", "simulation": None},
                {"quote": quote_path.name, "simulation": simulation_path.name},
            ]
            for selection, expected_exit, expected_status in (
                (entries, 1, "invalid"), (entries[:3], 2, "mismatched"),
                (entries[:2], 3, "not_compared"), (entries[:1], 0, "matched"),
            ):
                with self.subTest(expected_status=expected_status):
                    manifest.write_bytes(encode(selection))
                    before = {p.name: p.read_bytes() for p in root.iterdir()}
                    output, error = io.StringIO(), io.StringIO()
                    with patch("solana_executor.httpx.AsyncClient", side_effect=AssertionError("network prohibited")), \
                            redirect_stdout(output), redirect_stderr(error):
                        self.assertEqual(main(["--manifest", str(manifest)]), expected_exit)
                    report = json.loads(output.getvalue())
                    self.assertEqual(report["status"], expected_status)
                    self.assertEqual(sum(report["counts"].values()), len(selection))
                    self.assertEqual([case["index"] for case in report["cases"]],
                                     list(range(1, len(selection) + 1)))
                    self.assertEqual(error.getvalue(), "")
                    for secret in ("private", TOKEN, WSOL, str(2**64 - 1), "100000000"):
                        self.assertNotIn(secret, output.getvalue())
                    self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)
                    if len(selection) == 7:
                        self.assertEqual(report["counts"], {
                            "matched": 2, "mismatched": 1, "not_compared": 1, "invalid": 3,
                        })
                        self.assertEqual(report["cases"][2]["mismatched_fields"], ["amount"])
                        self.assertEqual([case.get("invalid_side") for case in report["cases"][3:6]],
                                         ["quote", "simulation", "quote"])
                        self.assertEqual(report["cases"][-1]["status"], "matched")
                    xml_output, xml_error = io.StringIO(), io.StringIO()
                    with patch("solana_executor.httpx.AsyncClient", side_effect=AssertionError("network prohibited")), \
                            redirect_stdout(xml_output), redirect_stderr(xml_error):
                        self.assertEqual(main(["--manifest", str(manifest), "--review-junit"]), expected_exit)
                    suite = ET.fromstring(xml_output.getvalue())
                    self.assertEqual(suite.attrib, {
                        "name": "quote-review", "tests": str(len(selection)),
                        "failures": str(report["counts"]["mismatched"] + report["counts"]["not_compared"]),
                        "errors": str(report["counts"]["invalid"]),
                    })
                    self.assertEqual([case.attrib["name"] for case in suite],
                                     [f"case-{i:02d}" for i in range(1, len(selection) + 1)])
                    expected_types = {"matched": None, "not_compared": "missing_simulation",
                                      "mismatched": "intent_mismatch", "invalid": "invalid_evidence"}
                    for case, item in zip(suite, report["cases"]):
                        if item["status"] == "matched":
                            self.assertEqual(len(case), 0)
                        else:
                            self.assertEqual(len(case), 1)
                            self.assertEqual(case[0].attrib["type"], expected_types[item["status"]])
                            self.assertEqual(case[0].tag, "error" if item["status"] == "invalid" else "failure")
                            if item["status"] == "invalid":
                                self.assertEqual(case[0].attrib["message"], f"side={item['invalid_side']}")
                            elif item["status"] == "mismatched":
                                self.assertEqual(case[0].attrib["message"], "fields=amount")
                    self.assertEqual(xml_error.getvalue(), "")
                    for secret in ("private", TOKEN, WSOL, str(2**64 - 1), "100000000"):
                        self.assertNotIn(secret, xml_output.getvalue())
                    self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_batch_rejects_invalid_manifest_and_conflicting_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "private-manifest.json"
            for raw in (b"[]", b" " * (16 * 1024 + 1), b"[{}]",
                        b'[{"quote":"a","quote":"b","simulation":null}]',
                        encode([{"quote": "a", "simulation": None}] * 33),
                        b"[" * 65 + b"]" * 65):
                with self.subTest(raw=raw[:32]):
                    manifest.write_bytes(raw)
                    output, error = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(error):
                        self.assertEqual(main(["--manifest", str(manifest)]), 1)
                    self.assertEqual(output.getvalue(), "")
                    self.assertNotIn("private", error.getvalue())
            for args in (["--manifest", str(manifest), "--inspect-only"],
                         ["--manifest", str(manifest), "quote.json"],
                         ["--manifest", str(manifest), "quote.json", "simulation.json"]):
                with self.subTest(args=args), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as exc:
                        main(args)
                    self.assertEqual(exc.exception.code, 2)

    def test_junit_invalid_manifest_and_invalid_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-manifest.json"
            path.write_bytes(b"private-invalid-body")
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main(["--manifest", str(path), "--review-junit"]), 1)
            suite = ET.fromstring(output.getvalue())
            self.assertEqual(suite.attrib, {"name": "quote-review", "tests": "1", "failures": "0", "errors": "1"})
            self.assertEqual(suite[0].attrib["name"], "quote-setup")
            self.assertEqual(suite[0][0].attrib["type"], "invalid_manifest")
            self.assertNotIn("private", output.getvalue() + error.getvalue())
            for args in ([str(path), "--inspect-only", "--review-junit"],
                         [str(path), str(path), "--review-junit"]):
                with self.subTest(args=args), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as exc:
                        main(args)
                    self.assertEqual(exc.exception.code, 2)

    def test_shipped_quote_review_example_is_a_negative_control(self):
        root = Path(__file__).resolve().parents[1] / "examples" / "archive"
        before = {p.name: p.read_bytes() for p in root.iterdir()}
        output, error = io.StringIO(), io.StringIO()
        with patch("solana_executor.httpx.AsyncClient", side_effect=AssertionError("network prohibited")), \
                redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(main(["--manifest", str(root / "quote-review.json")]), 3)
        report = json.loads(output.getvalue())
        self.assertEqual(report["counts"], {"matched": 1, "mismatched": 0, "not_compared": 1, "invalid": 0})
        self.assertEqual([case["status"] for case in report["cases"]], ["matched", "not_compared"])
        self.assertEqual(error.getvalue(), "")
        self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)
