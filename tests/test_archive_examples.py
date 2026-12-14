"""Verify the shipped synthetic archive examples through the actual offline CLI."""

import io
import json
import os
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as webhook
import httpx
from archive_report import main


class ArchiveExamplesTests(unittest.TestCase):
    def test_junit_archive_review_is_strict_and_redacted(self):
        root = Path(__file__).resolve().parents[1] / "examples" / "archive"
        before = {p.name: p.read_bytes() for p in root.iterdir()}
        cases = (
            ("clean", [], 0, 2, {}, {}),
            ("review", [], 3, 3, {3: "mt5_reconciliation_required"}, {}),
            ("mismatch", [], 2, 4,
             {3: "mt5_reconciliation_required", 4: "intent_mismatch"}, {}),
            ("mixed", [], 1, 5,
             {3: "mt5_reconciliation_required", 4: "intent_mismatch"}, {5: "invalid_pair"}),
            ("rejections", [], 2, 3, {2: "validation_mismatch"}, {}),
            ("correlation", [], 2, 3, {2: "correlation_mismatch"}, {}),
            ("correlation-reuse", [], 3, 3,
             {1: "correlation_reuse", 2: "correlation_reuse"}, {}),
            ("missing-correlation", [], 3, 2,
             {1: "missing_acknowledgement; correlation_reuse", 2: "correlation_reuse"}, {}),
            ("missing", [], 3, 3,
             {1: "missing_acknowledgement", 3: "missing_acknowledgement"}, {}),
            ("clean", ["--require-correlation"], 3, 2,
             {1: "correlation_missing", 2: "correlation_missing"}, {}),
        )
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch.object(httpx.HTTPTransport, "handle_request",
                             side_effect=AssertionError("network prohibited")) as sync_http, \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                             side_effect=AssertionError("network prohibited")) as async_http:
            for name, options, code, count, failures, errors in cases:
                with self.subTest(manifest=name, options=options):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        actual = main(["--manifest", str(root / f"{name}.json"),
                                       "--review-junit", *options])
                    self.assertEqual((actual, stderr.getvalue()), (code, ""))
                    xml = stdout.getvalue()
                    suite = ET.fromstring(xml)
                    self.assertEqual(suite.attrib, {
                        "name": "archive-review", "tests": str(count),
                        "failures": str(len(failures)), "errors": str(len(errors)),
                    })
                    for index, case in enumerate(suite.findall("testcase"), 1):
                        self.assertEqual(case.attrib, {
                            "classname": "archive-review", "name": f"case-{index:02d}",
                        })
                        for tag, expected in (("failure", failures), ("error", errors)):
                            node = case.find(tag)
                            if index in expected:
                                self.assertEqual(node.attrib, {"message": expected[index]})
                            else:
                                self.assertIsNone(node)
                    self.assertEqual(len(suite.findall("testcase")), count)
                    for entry in json.loads(before[f"{name}.json"]):
                        self.assertNotIn(entry["name"], xml)
                        self.assertNotIn(entry["alert"], xml)
                        if entry["ack"] is not None:
                            self.assertNotIn(entry["ack"], xml)
                        for value in entry.get("correlation", {}).values():
                            self.assertNotIn(value, xml)
            stdout, stderr = io.StringIO(), io.StringIO()
            missing = root / "private-missing-manifest.json"
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(main(["--manifest", str(missing), "--review-junit"]), 1)
            suite = ET.fromstring(stdout.getvalue())
            self.assertEqual(suite.attrib, {"name": "archive-review", "tests": "1",
                                           "failures": "0", "errors": "1"})
            self.assertEqual(suite.find("testcase").get("name"), "archive-setup")
            self.assertIsNotNone(suite.find("testcase/error"))
            self.assertNotIn(str(missing), stdout.getvalue() + stderr.getvalue())
            mt5.assert_not_called()
            solana.assert_not_awaited()
            sync_http.assert_not_called()
            async_http.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_junit_archive_review_single_record(self):
        root = Path(__file__).resolve().parents[1] / "examples" / "archive"
        before = {p.name: p.read_bytes() for p in root.iterdir()}
        def pair(ack, alert):
            return [str(root / ack), str(root / alert)]

        cases = (
            (pair("mt5-simulated.json", "mt5-alert.json"), 0, None, None),
            (pair("solana-quote.json", "solana-alert.json"), 0, None, None),
            (pair("mt5-rejected-ack.json", "mt5-rejected-alert.json"), 0, None, None),
            (pair("mt5-unknown.json", "mt5-alert.json"), 3, "failure", "mt5_reconciliation_required"),
            (pair("mt5-simulated.json", "mt5-changed-alert.json"), 2, "failure", "intent_mismatch"),
            (pair("mt5-simulated.json", "mt5-rejected-alert.json") + ["--detect-validation-drift"],
             2, "failure", "validation_mismatch"),
            (["--missing-ack-alert", str(root / "mt5-alert.json")], 3, "failure", "missing_acknowledgement"),
            (["--missing-ack-alert", str(root / "mt5-rejected-alert.json")], 3, "failure", "missing_acknowledgement"),
            (pair("private-missing.json", "mt5-alert.json"), 1, "error", "Archive review could not run."),
            (["--missing-ack-alert", str(root / "private-missing.json")], 1, "error", "Archive review could not run."),
        )
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch.object(httpx.HTTPTransport, "handle_request",
                             side_effect=AssertionError("network prohibited")) as sync_http, \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                             side_effect=AssertionError("network prohibited")) as async_http:
            for args, code, tag, message in cases:
                with self.subTest(args=args):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        actual = main([*args, "--review-junit"])
                    self.assertEqual(actual, code)
                    xml = stdout.getvalue()
                    suite = ET.fromstring(xml)
                    self.assertEqual(suite.attrib, {
                        "name": "archive-review", "tests": "1",
                        "failures": str(int(tag == "failure")), "errors": str(int(tag == "error")),
                    })
                    case, = suite.findall("testcase")
                    self.assertEqual(case.attrib, {"classname": "archive-review",
                                                  "name": "archive-setup" if tag == "error" else "case-01"})
                    if tag is None:
                        self.assertEqual(len(case), 0)
                    else:
                        self.assertEqual(len(case), 1)
                        self.assertEqual(case[0].tag, tag)
                        self.assertEqual(case[0].attrib, {"message": message})
                    for private in ("EURUSD", "9223372036854775807", "Synthetic example", "private-missing", str(root)):
                        self.assertNotIn(private, xml)
                        self.assertNotIn(private, stderr.getvalue())
            mt5.assert_not_called()
            solana.assert_not_awaited()
            sync_http.assert_not_called()
            async_http.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_junit_archive_review_requires_input_and_exclusive_format(self):
        root = Path(__file__).resolve().parents[1] / "examples" / "archive"
        for args in (
            ["--review-junit"],
            [str(root / "mt5-simulated.json"), "--review-junit"],
            ["--missing-ack-alert", str(root / "mt5-alert.json"), "--review-junit", "--manifest", str(root / "clean.json")],
            ["--manifest", str(root / "clean.json"), "--review-junit", "--review-csv"],
            ["--manifest", str(root / "clean.json"), "--review-junit", "--review-summary"],
        ):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    main(args)
                self.assertEqual(exc.exception.code, 2)

    def test_examples_cover_review_and_comparison_exit_codes(self):
        root = Path(__file__).resolve().parents[1] / "examples" / "archive"
        before = {p.name: p.read_bytes() for p in root.iterdir()}
        review = [{"name": "mt5-unknown", "reasons": ["mt5_reconciliation_required"]}]
        mismatch = review + [{"name": "mt5-changed-intent", "reasons": ["intent_mismatch"]}]
        mixed = mismatch + [{"name": "invalid-evidence", "reasons": ["invalid_pair"]}]
        cases = [
            ("clean", 0, (2, 0, 0), []),
            ("review", 3, (3, 0, 0), review),
            ("mismatch", 2, (3, 1, 0), mismatch),
            ("mixed", 1, (3, 1, 1), mixed),
            ("rejections", 2, (2, 1, 0),
             [{"name": "changed-validation", "reasons": ["validation_mismatch"]}]),
            ("correlation", 2, (2, 1, 0),
             [{"name": "wrong-id", "reasons": ["correlation_mismatch"]}]),
            ("correlation-reuse", 3, (3, 0, 0), [
                {"name": "mt5-shared", "reasons": ["correlation_reuse"]},
                {"name": "solana-shared", "reasons": ["correlation_reuse"]},
            ]),
            ("missing-correlation", 3, (1, 0, 0, 1), [
                {"name": "mt5-missing", "reasons": ["missing_acknowledgement", "correlation_reuse"]},
                {"name": "solana-shared", "reasons": ["correlation_reuse"]},
            ]),
            ("missing", 3, (1, 0, 0, 2), [
                {"name": "mt5-missing", "reasons": ["missing_acknowledgement"]},
                {"name": "rejected-now-missing", "reasons": ["missing_acknowledgement"]},
            ]),
        ]
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1",
                                     "WEDGE_ENABLE_SOLANA_QUOTES": "1"}), \
                patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch.object(httpx.HTTPTransport, "handle_request",
                             side_effect=AssertionError("network prohibited")) as sync_http, \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                             side_effect=AssertionError("network prohibited")) as async_http:
            for name, code, counts, queue in cases:
                with self.subTest(manifest=name):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        actual = main(["--manifest", str(root / f"{name}.json"),
                                       "--require-clear-review"])
                    self.assertEqual(actual, code)
                    self.assertNotIn("Archive report failed:", stderr.getvalue())
                    report = json.loads(stdout.getvalue())
                    self.assertEqual(report["counts"], dict(zip(
                        ("matched", "mismatched", "invalid", "missing_acknowledgement"), counts)))
                    self.assertEqual(report["review_queue"], queue)
                    self.assertEqual([case["name"] for case in report["cases"]],
                                     [case["name"] for case in json.loads(before[f"{name}.json"])])
                    if name == "correlation-reuse":
                        self.assertEqual(report["cases"][0]["correlation_reused_with"], [2])
                        self.assertEqual(report["cases"][1]["correlation_reused_with"], [1])
                        self.assertNotIn("correlation_reused_with", report["cases"][2])
                    if name == "missing-correlation":
                        self.assertEqual(report["cases"][0]["correlation_reused_with"], [2])
                        self.assertEqual(report["cases"][1]["correlation_reused_with"], [1])
                        self.assertEqual(report["cases"][0]["report"]["correlation_comparison"],
                                         {"status": "acknowledgement_missing"})
                    if name == "missing":
                        self.assertEqual(report["status"], "needs_review")
                        self.assertEqual(report["cases"][0]["report"]["historical_outcome"], "unknown")
                        self.assertEqual(report["cases"][2]["report"]["current_inspection"]["http_status"], 422)
                    if name in ("mismatch", "mixed"):
                        self.assertEqual(report["cases"][3]["report"]["context_comparison"],
                                         {"status": "mismatched", "mismatched_fields": ["requested_volume"]})
            mt5.assert_not_called()
            solana.assert_not_awaited()
            sync_http.assert_not_called()
            async_http.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)
