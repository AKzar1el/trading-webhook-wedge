"""Verify the shipped synthetic archive examples through the actual offline CLI."""

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as webhook
import httpx
from archive_report import main


class ArchiveExamplesTests(unittest.TestCase):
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
