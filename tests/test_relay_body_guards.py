import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import relay_rehearsal as relay


class RelayBodyGuardTests(unittest.TestCase):
    def _case(self, payload, reason):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            alert = root / "alert.json"
            expected = root / "expected.json"
            alert.write_bytes(payload)
            expected.write_text(json.dumps({"body_error": reason}), encoding="utf-8")
            return relay.load_custom_case(alert, expected)

    def test_actual_ingress_rejects_each_body_guard(self):
        for payload, reason in (
            (b"\xef\xbb\xbf{}", "invalid_utf8"),
            (b"[" * 65 + b"]" * 65, "json_depth"),
            (b'{"volume":' + b"9" * 641 + b"}", "integer_digits"),
        ):
            with self.subTest(reason=reason):
                case = self._case(payload, reason)
                with relay._in_process_client() as (client, key), \
                        patch("app.execute_mt5_order") as mt5, \
                        patch("app.execute_solana_swap") as solana:
                    report = relay.rehearse(client, key, (case,))[0]
                    self.assertEqual(report["status"], "rejected")
                    self.assertEqual(report["http_status"], 400)
                    self.assertEqual(report["body_error"], reason)
                    mt5.assert_not_called()
                    solana.assert_not_called()

    def test_wrong_expected_guard_and_unknown_guard_fail(self):
        with self.assertRaises(relay.RehearsalError):
            self._case(b"{}", "other")
        case = self._case(b"[" * 65 + b"]" * 65, "invalid_utf8")
        with relay._in_process_client() as (client, key):
            with self.assertRaises(relay.RehearsalError):
                relay.rehearse(client, key, (case,))

    def test_both_endpoints_and_correlation_are_checked(self):
        case = self._case(b"\xef\xbb\xbf{}", "invalid_utf8")
        expected = {"detail": "Webhook body must be UTF-8 JSON without a BOM."}
        for status, body, echo in (
            (200, expected, True),
            (422, expected, True),
            (400, {"detail": "private text"}, True),
            (400, {**expected, "input": "private text"}, True),
            (400, expected, False),
        ):
            paths = []

            def handler(request):
                paths.append(request.url.path)
                self.assertEqual(request.content, case.payload)
                first = len(paths) == 1
                headers = {"X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]} if first or echo else {}
                return httpx.Response(400 if first else status,
                                      json=expected if first else body, headers=headers)

            with self.subTest(status=status, body=body, echo=echo), httpx.Client(
                base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(handler),
            ) as client:
                with self.assertRaises(relay.RehearsalError) as error:
                    relay.rehearse(client, "test-only", (case,))
                self.assertNotIn("private text", str(error.exception))
                self.assertEqual(paths, ["/webhook/validate", "/webhook/simulate"])
