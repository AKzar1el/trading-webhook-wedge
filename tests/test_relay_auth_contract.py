"""Verify the relay admission contract without dispatch or external requests."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import httpx
import fastapi.testclient  # Load optional dependency before capturing CLI stderr.

from relay_rehearsal import RehearsalError, check_auth_contract, main, preflight


class RelayAuthContractTests(unittest.TestCase):
    def test_all_credential_variants_and_safe_routes(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(403, json={"detail": "Invalid X-Wedge-Key."},
                                  headers={"Cache-Control": "no-store"})

        with httpx.Client(base_url="http://127.0.0.1:8000",
                          transport=httpx.MockTransport(handler)) as client:
            self.assertEqual(check_auth_contract(client, "private-key"),
                             {"status": "passed", "checks": 12})

        for path, method in (("/capabilities", "GET"), ("/webhook/validate", "POST"),
                             ("/webhook/simulate", "POST")):
            group = [request for request in requests if request.url.path == path]
            self.assertEqual([request.method for request in group], [method] * 4)
            self.assertEqual([request.headers.get_list("X-Wedge-Key") for request in group],
                             [[], ["private-key-invalid"], ["private-key", "private-key"],
                              ["private-key,private-key"]])
            for request in group:
                if method == "POST":
                    self.assertEqual(request.content, b"\xff")
                    self.assertTrue(request.headers.get("X-Wedge-Request-ID"))
                else:
                    self.assertEqual(request.content, b"")

    def test_contract_violations_fail_with_redacted_diagnostic(self):
        cases = (
            (200, {"detail": "private-key"}, {"Cache-Control": "no-store"}),
            (403, {"detail": "private-key"}, {"Cache-Control": "no-store"}),
            (403, {"detail": "Invalid X-Wedge-Key."}, {}),
            (403, {"detail": "Invalid X-Wedge-Key."},
             {"Cache-Control": "no-store", "X-Wedge-Request-ID": "private-key"}),
            (302, {}, {"Location": "https://example.invalid"}),
        )
        for status, body, headers in cases:
            with self.subTest(status=status, headers=headers):
                def handler(request):
                    return httpx.Response(status, json=body, headers=headers)

                with httpx.Client(base_url="http://127.0.0.1:8000",
                                  transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaises(RehearsalError) as error:
                        check_auth_contract(client, "private-key")
                self.assertNotIn("private-key", str(error.exception))

    def test_auth_probes_are_skipped_if_preflight_modes_are_not_simulated(self):
        requests = []
        responses = {
            "/health": {"status": "online"},
            "/ready": {"status": "ready"},
            "/capabilities": {"mt5": "simulated", "solana": "quote_only"},
        }

        def handler(request):
            requests.append((request.method, request.url.path))
            return httpx.Response(200, json=responses[request.url.path],
                                  headers={"Cache-Control": "no-store"})

        with httpx.Client(base_url="http://127.0.0.1:8000",
                          transport=httpx.MockTransport(handler)) as client:
            report = preflight(client, "private-key", check_auth=True)
        self.assertEqual(report["status"], "failed")
        self.assertNotIn("auth_contract", report)
        self.assertEqual(requests, [("GET", path) for path in responses])

    def test_in_process_preflight_and_option_guard(self):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(main(["--in-process", "--preflight", "--check-auth"]), 0)
        self.assertEqual(error.getvalue(), "")
        self.assertEqual(json.loads(output.getvalue())["auth_contract"],
                         {"status": "passed", "checks": 12})

        with patch("relay_rehearsal._in_process_client") as client, \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            main(["--in-process", "--check-auth"])
        self.assertEqual(exc.exception.code, 2)
        client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
