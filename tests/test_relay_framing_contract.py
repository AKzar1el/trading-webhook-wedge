"""Verify bounded synthetic transport rejections on the safe relay routes."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import httpx
import fastapi.testclient  # Load optional dependency before capturing CLI stderr.

from relay_rehearsal import RehearsalError, check_framing_contract, main, preflight


class RelayFramingContractTests(unittest.TestCase):
    def test_all_variants_use_only_safe_routes_and_invalid_synthetic_bytes(self):
        requests = []

        def handler(request):
            requests.append(request)
            types = request.headers.get_list("Content-Type")
            encodings = request.headers.get_list("Content-Encoding")
            headers = {"Cache-Control": "no-store",
                       "X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]}
            if encodings:
                status, detail = 415, "Unsupported webhook content encoding."
                headers["Accept-Encoding"] = "identity"
            elif types != ["application/json"]:
                status, detail = 415, "Unsupported webhook media type."
            elif "Content-Range" in request.headers:
                status, detail = 400, "Invalid webhook body framing."
            else:
                status, detail = 413, "Webhook body exceeds 16384 bytes."
            return httpx.Response(status, json={"detail": detail}, headers=headers)

        with httpx.Client(base_url="http://127.0.0.1:8000",
                          transport=httpx.MockTransport(handler)) as client:
            self.assertEqual(check_framing_contract(client, "synthetic-key"),
                             {"status": "passed", "checks": 14})

        for path in ("/webhook/validate", "/webhook/simulate"):
            group = [request for request in requests if request.url.path == path]
            self.assertEqual(len(group), 7)
            self.assertEqual([r.headers.get_list("Content-Type") for r in group],
                             [["text/plain"], ["application/json"] * 2]
                             + [["application/json"]] * 5)
            self.assertEqual([r.headers.get_list("Content-Encoding") for r in group],
                             [[], [], ["gzip"], ["identity"] * 2, [], [], []])
            self.assertEqual(group[4].headers["Content-Range"], "bytes 0-0/2")
            self.assertEqual(group[5].headers["Content-Length"], "16385")
            self.assertEqual(group[6].headers["Transfer-Encoding"], "chunked")
            self.assertNotIn("Content-Length", group[6].headers)
            for index, request in enumerate(group):
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.headers["X-Wedge-Key"], "synthetic-key")
                self.assertTrue(request.headers["X-Wedge-Request-ID"])
                self.assertEqual(request.content, b"\xff" * (1 if index < 5 else 16385))

    def test_mismatched_response_fails_without_exposing_values(self):
        for status, body, cache, correlation, hint in (
            (200, {"detail": "Unsupported webhook media type."}, True, True, False),
            (415, {"detail": "synthetic-key"}, True, True, False),
            (415, {"detail": "Unsupported webhook media type."}, False, True, False),
            (415, {"detail": "Unsupported webhook media type."}, True, False, False),
            (415, {"detail": "Unsupported webhook media type."}, True, True, True),
        ):
            with self.subTest(status=status, cache=cache, correlation=correlation, hint=hint):
                def handler(request):
                    headers = {}
                    if cache:
                        headers["Cache-Control"] = "no-store"
                    if correlation:
                        headers["X-Wedge-Request-ID"] = request.headers["X-Wedge-Request-ID"]
                    if hint:
                        headers["Accept-Encoding"] = "identity"
                    return httpx.Response(status, json=body, headers=headers)

                with httpx.Client(base_url="http://127.0.0.1:8000",
                                  transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaises(RehearsalError) as error:
                        check_framing_contract(client, "synthetic-key")
                self.assertIn("/webhook/validate", str(error.exception))
                self.assertNotIn("synthetic-key", str(error.exception))

    def test_framing_probes_skipped_if_modes_are_not_simulated(self):
        responses = {"/health": {"status": "online"}, "/ready": {"status": "ready"},
                     "/capabilities": {"mt5": "simulated", "solana": "quote_only"}}
        requests = []

        def handler(request):
            requests.append((request.method, request.url.path))
            return httpx.Response(200, json=responses[request.url.path],
                                  headers={"Cache-Control": "no-store"})

        with httpx.Client(base_url="http://127.0.0.1:8000",
                          transport=httpx.MockTransport(handler)) as client:
            report = preflight(client, "synthetic-key", check_framing=True)
        self.assertEqual(report["status"], "failed")
        self.assertNotIn("framing_contract", report)
        self.assertEqual(requests, [("GET", path) for path in responses])

    def test_in_process_preflight_and_option_guard(self):
        import app as webhook

        output, error = io.StringIO(), io.StringIO()
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap") as solana, \
                patch.object(webhook, "notify_safely") as notify, \
                patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("network prohibited")), \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("network prohibited")), \
                redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(main(["--in-process", "--preflight", "--check-auth", "--check-framing"]), 0)
        for guard in (mt5, solana, notify):
            guard.assert_not_called()
        self.assertEqual(error.getvalue(), "")
        report = json.loads(output.getvalue())
        self.assertEqual(report["auth_contract"], {"status": "passed", "checks": 12})
        self.assertEqual(report["framing_contract"], {"status": "passed", "checks": 14})
        with patch("relay_rehearsal._in_process_client") as client, \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            main(["--in-process", "--check-framing"])
        self.assertEqual(exc.exception.code, 2)
        client.assert_not_called()
