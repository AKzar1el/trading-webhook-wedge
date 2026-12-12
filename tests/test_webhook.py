import asyncio
import io
import json
import logging
import os
import tempfile
import unittest
from decimal import Decimal, DefaultContext, InvalidOperation, ROUND_UP, localcontext
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from xml.etree import ElementTree as ET

import anyio
import httpx
from fastapi.testclient import TestClient

import app as webhook
import mt5_executor
import solana_executor
from http_framing import HTTPBodyTooLarge, InvalidHTTPFraming, declared_body_length
from reconciliation_report import report_from_bytes
from quote_report import report_from_bytes as quote_report_from_bytes


MT5_PAYLOAD = {"engine": "mt5", "symbol": "EURUSD", "action": "buy", "volume": 0.1}
SOLANA_PAYLOAD = {
    "engine": "solana",
    "symbol": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "action": "buy",
    "volume": 100000000,
}
UNSAFE_SYMBOL_FORMATTING = (
    "\u2028", "\u2029", "\u061c", "\u200e", "\u200f",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
)


def setUpModule():
    # Local test runs must be as isolated from live configuration as CI runs.
    guards = (
        patch.dict(os.environ, {
            "WEDGE_ENABLE_LIVE_MT5": "0",
            "WEDGE_ENABLE_SOLANA_QUOTES": "0",
        }),
        patch.multiple(webhook, API_KEY="", DISCORD_WEBHOOK_URL="",
                       TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID=""),
        patch.object(mt5_executor, "MT5_AVAILABLE", False),
        patch.object(mt5_executor, "mt5", None, create=True),
    )
    for guard in guards:
        guard.start()
        unittest.addModuleCleanup(guard.stop)

    # ASGITransport and MockTransport remain usable; real HTTP must never run.
    for transport, method in ((httpx.HTTPTransport, "handle_request"),
                              (httpx.AsyncHTTPTransport, "handle_async_request")):
        guard = patch.object(transport, method, side_effect=AssertionError("Unexpected real HTTP request"))
        blocked = guard.start()
        unittest.addModuleCleanup(guard.stop)
        # Fail the suite even if application error handling catches the assertion.
        unittest.addModuleCleanup(blocked.assert_not_called)


def quote_for_request(request):
    params = request.url.params
    bps = int(params["slippageBps"])
    return {
        "inputMint": params["inputMint"],
        "outputMint": params["outputMint"],
        "inAmount": str(params["amount"]),
        "outAmount": "123",
        "otherAmountThreshold": str(123 * (10000 - bps) // 10000),
        "swapMode": "ExactIn",
        "slippageBps": bps,
    }


def mock_quote_client(handler, *, follow_redirects=False):
    # Use the real HTTPX streaming path while keeping all requests offline.
    real_client = httpx.AsyncClient
    return patch.object(solana_executor.httpx, "AsyncClient", side_effect=lambda: real_client(
        transport=httpx.MockTransport(handler), follow_redirects=follow_redirects
    ))


class QuoteBodyStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.read_count = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk

    async def aclose(self):
        self.closed = True


class HTTPFramingTests(unittest.TestCase):
    def test_shared_parser_accepts_only_unambiguous_bounded_lengths(self):
        for maximum in (webhook.MAX_WEBHOOK_BODY_BYTES, solana_executor.MAX_QUOTE_BODY_BYTES):
            for lengths, transfers, expected in (
                ([], [], None), ([], ["\tCHUNKED "], None),
                (["0"], [], 0), (["0" * 5000 + str(maximum)], [], maximum),
                ([f" \t{maximum}\t "], [], maximum),
            ):
                with self.subTest(maximum=maximum, lengths=lengths, transfers=transfers):
                    self.assertEqual(declared_body_length(lengths, transfers, maximum), expected)
            for lengths, transfers in (
                (["1"], ["chunked"]), (["1", "1"], []), (["1, 1"], []),
                ([""], []), (["+1"], []), (["\u0661"], []), (["1\n"], []),
                ([], ["chun\u212aed"]), ([], ["chunked", "chunked"]),
                ([], ["chunked, gzip"]), ([], [""]),
            ):
                with self.subTest(maximum=maximum, lengths=lengths, transfers=transfers):
                    with self.assertRaises(InvalidHTTPFraming):
                        declared_body_length(lengths, transfers, maximum)
            for length in (str(maximum + 1), "9" * 5000):
                with self.subTest(maximum=maximum, prefix=length[:16]):
                    with self.assertRaises(HTTPBodyTooLarge):
                        declared_body_length([length], [], maximum)


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(webhook.app)
        self.addCleanup(self.client.close)
        self.headers = {"X-Wedge-Key": "unit-test-only"}
        self.env = patch.dict(os.environ, {
            "WEDGE_ENABLE_LIVE_MT5": "0",
            "WEDGE_ENABLE_SOLANA_QUOTES": "0",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.key = patch.object(webhook, "API_KEY", "unit-test-only")
        self.key.start()
        self.addCleanup(self.key.stop)
        self.notify = patch.object(webhook, "send_notification", new_callable=AsyncMock)
        self.notification = self.notify.start()
        self.addCleanup(self.notify.stop)

    def test_health_is_available_without_key(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "online"})

    def test_capabilities_reports_effective_modes_without_dispatch(self):
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for flag, available, mt5_mode, solana_mode in (
                ("0", False, "simulated", "simulated"),
                ("true", True, "simulated", "simulated"),
                (" 1 ", True, "simulated", "simulated"),
                ("1", False, "live_unavailable", "quote_only"),
                ("1", True, "live_enabled", "quote_only"),
            ):
                with self.subTest(flag=flag, available=available), patch.dict(os.environ, {
                    "WEDGE_ENABLE_LIVE_MT5": flag, "WEDGE_ENABLE_SOLANA_QUOTES": flag,
                }), patch.object(mt5_executor, "MT5_AVAILABLE", available):
                    response = self.client.get("/capabilities", headers=self.headers)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"mt5": mt5_mode, "solana": solana_mode})
                    self.assertEqual(response.headers["cache-control"], "no-store")
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_capabilities_requires_single_valid_key_and_never_redirects(self):
        for root_path in ("", "/edge"):
            with TestClient(webhook.app, root_path=root_path, follow_redirects=False) as client:
                for path in ("/capabilities", "/capabilities/"):
                    for method in ("GET", "HEAD"):
                        for headers, expected in (
                            ({}, 403), ({"X-Wedge-Key": "wrong"}, 403),
                            ([("X-Wedge-Key", "unit-test-only")] * 2, 403), (self.headers, 200),
                        ):
                            with self.subTest(root_path=root_path, path=path, method=method, expected=expected):
                                response = client.request(method, root_path + path, headers=headers)
                                self.assertEqual(response.status_code, expected)
                                self.assertEqual(response.headers["cache-control"], "no-store")
                                self.assertNotIn("location", response.headers)
                                if method == "HEAD":
                                    self.assertEqual(response.content, b"")
                        with patch.object(webhook, "API_KEY", ""):
                            response = client.request(method, root_path + path, headers=self.headers)
                            self.assertEqual(response.status_code, 503)
                            self.assertEqual(response.headers["cache-control"], "no-store")

    def test_openapi_documents_capabilities(self):
        schema = self.client.get("/openapi.json").json()
        operation = schema["paths"]["/capabilities"]["get"]
        self.assertIn("security", operation)
        self.assertEqual(set(operation["responses"]), {"200", "403", "503"})
        for response in operation["responses"].values():
            self.assertIn("Cache-Control", response["headers"])
        modes = schema["components"]["schemas"]["AdapterCapabilities"]["properties"]
        self.assertEqual(set(modes["mt5"]["enum"]), {"simulated", "live_enabled", "live_unavailable"})
        self.assertEqual(set(modes["solana"]["enum"]), {"simulated", "quote_only"})

    def test_validate_webhook_never_dispatches_even_with_opt_ins(self):
        with patch.dict(os.environ, {
            "WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1",
        }), patch.object(mt5_executor, "MT5_AVAILABLE", True), \
                patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for root_path in ("", "/edge"):
                with TestClient(webhook.app, root_path=root_path, follow_redirects=False) as client:
                    for path in ("/webhook/validate", "/webhook/validate/"):
                        for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                            with self.subTest(path=path, root_path=root_path, engine=payload["engine"]):
                                response = client.post(root_path + path, json=payload, headers=self.headers)
                                self.assertEqual(response.status_code, 200, response.text)
                                self.assertEqual(response.json(), {"status": "valid", "engine": payload["engine"]})
                                self.assertEqual(response.headers["cache-control"], "no-store")
                                self.assertNotIn("location", response.headers)
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_relay_request_id_correlates_authenticated_webhook_responses(self):
        header = "X-Wedge-Request-ID"
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for root_path in ("", "/edge"):
                with TestClient(webhook.app, root_path=root_path, follow_redirects=False) as client:
                    for path in ("/webhook", "/webhook/validate", "/webhook/simulate"):
                        for suffix in ("", "/"):
                            url = root_path + path + suffix
                            for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                                with self.subTest(url=url, engine=payload["engine"]):
                                    # Invalid payloads must be attributable without echoing their contents.
                                    response = client.post(url, json={**payload, "volume": 0},
                                                           headers={**self.headers, header: "relay:alert-01"})
                                    self.assertEqual(response.status_code, 422)
                                    self.assertEqual(response.headers[header], "relay:alert-01")
                                    self.assertEqual(response.headers["cache-control"], "no-store")
                                    if path != "/webhook":
                                        response = client.post(url, json=payload,
                                                               headers={**self.headers, header: "B" * 128})
                                        self.assertEqual(response.status_code, 200)
                                        self.assertEqual(response.headers[header], "B" * 128)
                                        response = client.post(url, json=payload, headers=self.headers)
                                        self.assertNotIn(header, response.headers)
                        unsupported = client.post(root_path + path, content=b"x",
                                                  headers={**self.headers, header: "relay-02", "Content-Type": "text/plain"})
                        self.assertEqual(unsupported.status_code, 415)
                        self.assertEqual(unsupported.headers[header], "relay-02")
                    self.assertNotIn(header, client.get(root_path + "/health", headers={header: "relay-02"}).headers)
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_invalid_or_unauthenticated_relay_request_ids_are_not_echoed(self):
        header = "X-Wedge-Request-ID"
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for path in ("/webhook", "/webhook/validate", "/webhook/simulate"):
                for values in (("",), ("a b",), ("a,b",), ("x" * 129,), ("id!",), ("same", "same")):
                    with self.subTest(path=path, values=values):
                        headers = list(self.headers.items()) + [(header, value) for value in values]
                        response = self.client.post(path, json=MT5_PAYLOAD, headers=headers)
                        self.assertEqual(response.status_code, 400)
                        self.assertNotIn(header, response.headers)
                        self.assertEqual(response.json(), {"detail": "Invalid webhook request ID."})
                response = self.client.post(path, json=MT5_PAYLOAD, headers={header: "relay-01"})
                self.assertEqual(response.status_code, 403)
                self.assertNotIn(header, response.headers)
                with patch.object(webhook, "API_KEY", ""):
                    response = self.client.post(path, json=MT5_PAYLOAD, headers={**self.headers, header: "relay-01"})
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(header, response.headers)
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_openapi_documents_optional_relay_request_id(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        for path in ("/webhook", "/webhook/validate", "/webhook/simulate"):
            operation = paths[path]["post"]
            param = next(p for p in operation["parameters"] if p["name"] == "X-Wedge-Request-ID")
            self.assertEqual(param["in"], "header")
            self.assertFalse(param["required"])
            self.assertEqual(param["schema"]["maxLength"], 128)
            for status, response in operation["responses"].items():
                headers = response["headers"]
                if status in ("403", "503"):
                    self.assertNotIn("X-Wedge-Request-ID", headers)
                else:
                    self.assertIn("X-Wedge-Request-ID", headers)
                    self.assertFalse(headers["X-Wedge-Request-ID"].get("required", False))

    def test_explicit_simulation_matches_offline_ack_without_dispatch(self):
        cases = (MT5_PAYLOAD, {**MT5_PAYLOAD, "symbol": " EURUSD.m ", "action": "sell"},
                 SOLANA_PAYLOAD, {**SOLANA_PAYLOAD, "action": "sell"})
        expected = [self.client.post("/webhook", json=payload, headers=self.headers).json()
                    for payload in cases]
        self.notification.reset_mock()
        with patch.dict(os.environ, {
            "WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1",
        }), patch.object(mt5_executor, "MT5_AVAILABLE", True), \
                patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for root_path in ("", "/edge"):
                with TestClient(webhook.app, root_path=root_path, follow_redirects=False) as client:
                    for path in ("/webhook/simulate", "/webhook/simulate/"):
                        for payload, ack in zip(cases, expected):
                            with self.subTest(path=path, root_path=root_path, payload=payload):
                                response = client.post(root_path + path, json=payload, headers=self.headers)
                                self.assertEqual(response.status_code, 200, response.text)
                                self.assertEqual(response.json(), ack)
                                self.assertEqual(response.json()["status"], "simulated")
                                self.assertEqual(response.headers["cache-control"], "no-store")
                                self.assertNotIn("location", response.headers)
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_relay_preflight_reports_modes_without_dispatch(self):
        from relay_rehearsal import preflight

        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            report = preflight(self.client, self.headers["X-Wedge-Key"])
            self.assertEqual(report, {"status": "passed", "health": "online",
                                      "readiness": "ready", "capabilities": {
                                          "mt5": "simulated", "solana": "simulated"}})
            with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1",
                                         "WEDGE_ENABLE_SOLANA_QUOTES": "1"}):
                report = preflight(self.client, self.headers["X-Wedge-Key"])
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["capabilities"], {"mt5": "live_unavailable",
                                                         "solana": "quote_only"})
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_relay_preflight_cli_and_option_conflicts(self):
        from relay_rehearsal import main

        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["--preflight", "--in-process"]), 0)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["status"], "passed")
            self.assertEqual(report["transport"], "in_process")
        with patch.dict(os.environ, {"WEDGE_API_KEY": self.headers["X-Wedge-Key"],
                                     "WEDGE_ENABLE_SOLANA_QUOTES": "1"}), \
                patch("relay_rehearsal.httpx.Client", return_value=self.client), \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["--preflight"]), 1)
            self.assertEqual(json.loads(stdout.getvalue())["capabilities"]["solana"], "quote_only")
        for extra in (["--suite-file", "suite.json"], ["--alert-file", "alert.json"],
                      ["--capture-alert-file", "alert.json"], ["--output-file", "out.json"]):
            with self.subTest(extra=extra), patch("sys.stderr", new_callable=io.StringIO), \
                    self.assertRaises(SystemExit) as exc:
                main(["--preflight", *extra])
            self.assertEqual(exc.exception.code, 2)

    def test_relay_preflight_rejects_bad_probe_without_forwarding_key(self):
        from relay_rehearsal import RehearsalError, preflight

        for path, code, body, cache in (
            ("/health", 307, {"secret": "sensitive body"}, "no-store"),
            ("/ready", 503, {"secret": "sensitive body"}, "no-store"),
            ("/capabilities", 403, {"secret": "sensitive body"}, "no-store"),
            ("/capabilities", 200, {"mt5": "sensitive body", "solana": "simulated"}, "no-store"),
            ("/health", 200, {"status": "online"}, "public"),
        ):
            calls = []

            def handler(request):
                calls.append(request.url.path)
                self.assertEqual(request.method, "GET")
                self.assertEqual(request.headers.get("X-Wedge-Key"),
                                 "unit-test-only" if request.url.path == "/capabilities" else None)
                if request.url.path == path:
                    return httpx.Response(code, json=body, headers={"Location": "/webhook", "Cache-Control": cache})
                return httpx.Response(200, json={"status": "online" if request.url.path == "/health" else "ready"},
                                      headers={"Cache-Control": "no-store"})

            with self.subTest(path=path, code=code, cache=cache), httpx.Client(
                base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(handler), follow_redirects=True,
            ) as client:
                with self.assertRaises(RehearsalError) as exc:
                    preflight(client, "unit-test-only")
                self.assertNotIn("sensitive body", str(exc.exception))
                self.assertEqual(calls, ["/health", "/ready", "/capabilities"][:
                    ["/health", "/ready", "/capabilities"].index(path) + 1])

    def test_relay_rehearsal_checks_both_adapters_without_dispatch(self):
        from relay_rehearsal import rehearse

        with patch.dict(os.environ, {
            "WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1",
        }), patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            results = rehearse(self.client, self.headers["X-Wedge-Key"])
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()
        self.assertEqual([item["platform"] for item in results], ["MT5", "Solana"])
        self.assertEqual(results[0]["details"]["magic_number"], str(2**63 - 1))
        self.assertEqual(results[1]["details"]["slippage_bps"], 113)
        self.assertNotEqual(results[0]["request_id"], results[1]["request_id"])

    def test_relay_rehearsal_in_process_uses_disposable_configuration(self):
        from relay_rehearsal import main

        original_key = webhook.API_KEY
        with patch.dict(os.environ, {
            "WEDGE_API_KEY": "", "WEDGE_ENABLE_LIVE_MT5": "1",
            "WEDGE_ENABLE_SOLANA_QUOTES": "1",
        }), patch.object(webhook, "DISCORD_WEBHOOK_URL", "https://example.invalid/notification"), \
                patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["--in-process"]), 0)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["status"], "passed")
            self.assertEqual(report["transport"], "in_process")
            self.assertEqual([a["platform"] for a in report["alerts"]], ["MT5", "Solana"])
            self.assertEqual(webhook.API_KEY, original_key)
            self.assertEqual(webhook.DISCORD_WEBHOOK_URL, "https://example.invalid/notification")
            self.assertEqual(os.environ["WEDGE_API_KEY"], "")
            self.assertEqual(os.environ["WEDGE_ENABLE_LIVE_MT5"], "1")
            self.assertEqual(os.environ["WEDGE_ENABLE_SOLANA_QUOTES"], "1")
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as exc:
            main(["--in-process", "--port", "8000"])
        self.assertEqual(exc.exception.code, 2)

    def test_relay_rehearsal_stops_on_bad_response_without_leaking_body(self):
        from relay_rehearsal import RehearsalError, rehearse

        for status, body, echo in (
            (307, {"detail": "sensitive body"}, True),
            (403, {"detail": "sensitive body"}, False),
            (200, {"status": "valid", "engine": "mt5"}, False),
            (200, {"detail": "sensitive body"}, True),
        ):
            requests = []

            def handler(request):
                requests.append(request.url.path)
                headers = {"Location": "/webhook"}
                if echo:
                    headers["X-Wedge-Request-ID"] = request.headers["X-Wedge-Request-ID"]
                return httpx.Response(status, json=body, headers=headers)

            with self.subTest(status=status, echo=echo, body=body), httpx.Client(
                base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(handler),
                follow_redirects=True,
            ) as client:
                with self.assertRaises(RehearsalError) as error:
                    rehearse(client, "unit-test-only")
                self.assertNotIn("sensitive body", str(error.exception))
                self.assertEqual(requests, ["/webhook/validate"])

    def test_relay_rehearsal_cli_checks_custom_raw_alert(self):
        from relay_rehearsal import main

        body = json.dumps(SOLANA_PAYLOAD)[:-1] + ',"slippage":0.289999999999999999999999999999}'
        details = {
            "mock": True, "input_mint": "So11111111111111111111111111111111111111112",
            "output_mint": SOLANA_PAYLOAD["symbol"], "amount": 100000000, "slippage_bps": 28,
        }
        with tempfile.TemporaryDirectory() as directory:
            alert = Path(directory) / "alert.json"
            expected = Path(directory) / "expected.json"
            alert.write_bytes(body.encode("utf-8"))
            expected.write_text(json.dumps({"platform": "Solana", "details": details}), encoding="utf-8")
            argv = ["--alert-file", str(alert), "--expect-file", str(expected)]
            with patch.dict(os.environ, {
                "WEDGE_API_KEY": self.headers["X-Wedge-Key"],
                "WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1",
            }), patch.object(webhook, "execute_mt5_order") as mt5, \
                    patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                    patch("relay_rehearsal.httpx.Client", return_value=self.client) as client, \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(main(argv), 0)
                output = json.loads(stdout.getvalue())
                self.assertEqual(output["status"], "passed")
                self.assertEqual(len(output["alerts"]), 1)
                self.assertEqual(output["alerts"][0]["details"], details)
                self.assertEqual(client.call_args.kwargs["base_url"], "http://127.0.0.1:8000")
                self.assertFalse(client.call_args.kwargs["trust_env"])
                mt5.assert_not_called()
                solana.assert_not_awaited()
            self.notification.assert_not_awaited()

            details["slippage_bps"] = 29
            expected.write_text(json.dumps({"platform": "Solana", "details": details}), encoding="utf-8")
            with patch.dict(os.environ, {"WEDGE_API_KEY": self.headers["X-Wedge-Key"]}), \
                    patch("relay_rehearsal.httpx.Client", return_value=self.client), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                    patch("sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(main(argv), 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("simulated intent mismatch: slippage_bps", stderr.getvalue())
                self.assertNotIn(SOLANA_PAYLOAD["symbol"], stderr.getvalue())

    def test_relay_rehearsal_custom_mt5_intent_and_duplicate_payload(self):
        from relay_rehearsal import RehearsalError, load_custom_case, rehearse

        with tempfile.TemporaryDirectory() as directory:
            alert = Path(directory) / "alert.json"
            expected = Path(directory) / "expected.json"
            body = {**MT5_PAYLOAD, "action": "sell", "volume": 1, "magic_number": 2**63 - 1}
            details = {"mock": True, "symbol": "EURUSD", "action": "sell", "volume": 1,
                       "magic_number": str(2**63 - 1)}
            alert.write_text(json.dumps(body), encoding="utf-8")
            expected.write_text(json.dumps({"platform": "MT5", "details": details}), encoding="utf-8")
            case = load_custom_case(alert, expected)
            self.assertIs(type(case[2]["volume"]), float)
            result = rehearse(self.client, self.headers["X-Wedge-Key"], (case,))
            self.assertEqual(result[0]["details"], details)
            alert.write_text(json.dumps(body)[:-1] + ',"action":"sell"}', encoding="utf-8")
            with self.assertRaisesRegex(RehearsalError, "validate: unexpected HTTP 422"):
                rehearse(self.client, self.headers["X-Wedge-Key"], (load_custom_case(alert, expected),))

    def test_relay_rehearsal_cli_rejects_bad_fixture_before_http(self):
        from relay_rehearsal import main

        with tempfile.TemporaryDirectory() as directory:
            alert = Path(directory) / "alert.json"
            expected = Path(directory) / "expected.json"
            alert.write_text(json.dumps(MT5_PAYLOAD), encoding="utf-8")
            for content in (
                '{"platform":"MT5","details":{"secret":"sensitive"}}',
                '{"platform":"MT5","platform":"MT5","details":{}}',
                '{"issues":[]}',
                '{"issues":[{"loc":["body",true],"type":"invalid"}]}',
                '{"issues":[{"loc":["body"],"type":"invalid","msg":"sensitive"}]}',
                ' ' * (16 * 1024 + 1),
            ):
                expected.write_text(content, encoding="utf-8")
                with patch("relay_rehearsal.httpx.Client") as client, \
                        patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual(main(["--alert-file", str(alert), "--expect-file", str(expected)]), 1)
                    self.assertNotIn("sensitive", stderr.getvalue())
                    client.assert_not_called()

    def test_relay_rehearsal_cli_verifies_expected_rejections_without_dispatch(self):
        from relay_rehearsal import main

        cases = (
            (json.dumps(MT5_PAYLOAD)[:-1] + ',"action":"sell"}', ["body"], "duplicate_json_key"),
            (json.dumps(SOLANA_PAYLOAD).replace("100000000", "100000000.00000000001"),
             ["body", "volume"], "solana_raw_amount"),
            ('{"engine":', ["body", 10], "json_invalid"),
        )
        with tempfile.TemporaryDirectory() as directory:
            alert = Path(directory) / "alert.json"
            expected = Path(directory) / "expected.json"
            argv = ["--alert-file", str(alert), "--expect-file", str(expected)]
            with patch.dict(os.environ, {
                "WEDGE_API_KEY": self.headers["X-Wedge-Key"],
                "WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1",
            }), patch.object(webhook, "execute_mt5_order") as mt5, \
                    patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                    patch("relay_rehearsal.httpx.Client", return_value=self.client):
                for payload, loc, code in cases:
                    with self.subTest(code=code):
                        alert.write_text(payload, encoding="utf-8")
                        expected.write_text(json.dumps({"issues": [{"loc": loc, "type": code}]}),
                                            encoding="utf-8")
                        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                            self.assertEqual(main(argv), 0)
                            result = json.loads(stdout.getvalue())["alerts"][0]
                            self.assertEqual(result["status"], "rejected")
                            self.assertEqual(result["http_status"], 422)
                            self.assertEqual(result["issue_count"], 1)
                            self.assertNotIn("detail", result)
                mt5.assert_not_called()
                solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_relay_rehearsal_suite_reports_all_cases_without_dispatch(self):
        from relay_rehearsal import main

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            details = {"mock": True, "symbol": "EURUSD", "action": "buy", "volume": 0.1,
                       "magic_number": "123456"}
            cases = [
                ("mt5", {**MT5_PAYLOAD, "magic_number": 123456},
                 {"platform": "MT5", "details": details}),
                ("wrong-intent", {**MT5_PAYLOAD, "magic_number": 123456},
                 {"platform": "MT5", "details": {**details, "action": "sell"}}),
                ("duplicate", '{"engine":"mt5","engine":"mt5"}',
                 {"issues": [{"loc": ["body"], "type": "duplicate_json_key"}]}),
                ("solana", json.dumps(SOLANA_PAYLOAD)[:-1] + ',"slippage":0.289999999999999999999}',
                 {"platform": "Solana", "details": {
                     "mock": True, "input_mint": "So11111111111111111111111111111111111111112",
                     "output_mint": SOLANA_PAYLOAD["symbol"], "amount": 100000000,
                     "slippage_bps": 28,
                 }}),
            ]
            manifest = []
            for name, payload, expected in cases:
                alert = root / f"{name}.json"
                expectation = root / f"{name}.expected.json"
                alert.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                                 encoding="utf-8")
                expectation.write_text(json.dumps(expected), encoding="utf-8")
                manifest.append({"name": name, "alert": alert.name, "expect": expectation.name})
            suite = root / "suite.json"
            suite.write_text(json.dumps(manifest), encoding="utf-8")
            with patch.dict(os.environ, {
                "WEDGE_API_KEY": self.headers["X-Wedge-Key"],
                "WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1",
            }), patch.object(webhook, "execute_mt5_order") as mt5, \
                    patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                    patch("relay_rehearsal.httpx.Client", return_value=self.client) as client, \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(main(["--suite-file", str(suite)]), 1)
                result = json.loads(stdout.getvalue())
                self.assertEqual((result["status"], result["passed"], result["failed"]),
                                 ("failed", 3, 1))
                self.assertEqual([a["case"] for a in result["alerts"]],
                                 ["mt5", "wrong-intent", "duplicate", "solana"])
                self.assertEqual([a["status"] for a in result["alerts"]],
                                 ["simulated", "failed", "rejected", "simulated"])
                self.assertIn("simulated intent mismatch: action", result["alerts"][1]["error"])
                self.assertNotIn("EURUSD", result["alerts"][1]["error"])
                self.assertNotEqual(result["alerts"][0]["request_id"],
                                    result["alerts"][2]["request_id"])
                self.assertEqual(result["alerts"][3]["details"]["slippage_bps"], 28)
                self.assertFalse(client.call_args.kwargs["trust_env"])
                mt5.assert_not_called()
                solana.assert_not_awaited()
            self.notification.assert_not_awaited()
            # The same suite must work without the loopback HTTP client.
            with patch.dict(os.environ, {"WEDGE_API_KEY": ""}), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(main(["--in-process", "--suite-file", str(suite)]), 1)
                offline = json.loads(stdout.getvalue())
                self.assertEqual(offline["transport"], "in_process")
                self.assertEqual((offline["passed"], offline["failed"]), (3, 1))
                self.assertEqual([a["status"] for a in offline["alerts"]],
                                 ["simulated", "failed", "rejected", "simulated"])
            self.notification.assert_not_awaited()
            with patch.dict(os.environ, {"WEDGE_API_KEY": ""}), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(main(["--in-process", "--suite-file", str(suite), "--junit"]), 1)
                xml = stdout.getvalue()
                report = ET.fromstring(xml)
                self.assertEqual(report.tag, "testsuite")
                self.assertEqual((report.get("tests"), report.get("failures"), report.get("errors")),
                                 ("4", "1", "0"))
                nodes = report.findall("testcase")
                self.assertEqual([node.get("name") for node in nodes],
                                 ["case-01", "case-02", "case-03", "case-04"])
                self.assertEqual([node.find("failure") is not None for node in nodes],
                                 [False, True, False, False])
                for private in ("wrong-intent", "duplicate", "EURUSD", "123456", "rehearsal-"):
                    self.assertNotIn(private, xml)
            self.notification.assert_not_awaited()
            suite.write_text(json.dumps([manifest[0], manifest[2], manifest[3]]), encoding="utf-8")
            with patch.dict(os.environ, {"WEDGE_API_KEY": ""}), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(main(["--in-process", "--suite-file", str(suite)]), 0)
                offline = json.loads(stdout.getvalue())
                self.assertEqual((offline["passed"], offline["failed"]), (3, 0))
            with patch.dict(os.environ, {"WEDGE_API_KEY": self.headers["X-Wedge-Key"]}), \
                    patch("relay_rehearsal.httpx.Client", return_value=self.client), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(main(["--suite-file", str(suite)]), 0)
                report = json.loads(stdout.getvalue())
                self.assertEqual((report["status"], report["passed"], report["failed"]),
                                 ("passed", 3, 0))

    def test_capture_simulation_is_directly_consumable_by_saved_ack_reports(self):
        from relay_rehearsal import main

        alerts = (
            (b'{"engine":"mt5","symbol":" EURUSD ","action":"buy","volume":1,'
             b'"magic_number":9223372036854775807}', "MT5"),
            (b'{"engine":"solana","symbol":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",'
             b'"action":"buy","volume":100000000,"slippage":1.139}', "Solana"),
        )
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "WEDGE_API_KEY": "", "WEDGE_ENABLE_LIVE_MT5": "1",
            "WEDGE_ENABLE_SOLANA_QUOTES": "1",
        }), patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for raw, platform in alerts:
                with self.subTest(platform=platform):
                    alert = Path(directory) / "alert.json"
                    target = Path(directory) / (platform + ".json")
                    alert.write_bytes(raw)
                    self.assertEqual(main(["--in-process", "--capture-alert-file", str(alert),
                                           "--output-file", str(target)]), 0)
                    captured = target.read_bytes()
                    body = json.loads(captured)
                    self.assertEqual(set(body), {"status", "platform", "details"})
                    self.assertEqual((body["status"], body["platform"]), ("simulated", platform))
                    self.assertEqual(alert.read_bytes(), raw)
                    if platform == "MT5":
                        saved = {"status": "execution_unknown", "platform": "MT5", "details": {
                            "symbol": "EURUSD", "action": "buy", "requested_volume": 1,
                            "magic_number": "9223372036854775807", "message": "Review records.",
                        }}
                        report = report_from_bytes(json.dumps(saved).encode(), captured)
                        self.assertTrue(report["reconciliation_required"])
                    else:
                        saved = {"status": "quote_only", "platform": "Solana", "details": {
                            "status": "quote_only", "info": "Synthetic fixture",
                            "quote": {"inputMint": solana_executor.WSOL_MINT,
                                      "outputMint": SOLANA_PAYLOAD["symbol"],
                                      "inAmount": "100000000", "outAmount": "10000",
                                      "otherAmountThreshold": "9887", "swapMode": "ExactIn",
                                      "slippageBps": 113},
                        }}
                        report = quote_report_from_bytes(json.dumps(saved).encode(), captured)
                    self.assertEqual(report["context_comparison"]["status"], "matched")
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_capture_simulation_fails_closed_without_overwriting_files(self):
        from relay_rehearsal import main

        with tempfile.TemporaryDirectory() as directory:
            alert = Path(directory) / "alert.json"
            target = Path(directory) / "simulation.json"
            args = ["--in-process", "--capture-alert-file", str(alert), "--output-file", str(target)]
            alert.write_bytes(b'{"engine":"mt5","engine":"private-value"}')
            with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(main(args), 1)
                self.assertNotIn("private-value", stderr.getvalue())
            self.assertFalse(target.exists())
            alert.write_text(json.dumps(MT5_PAYLOAD), encoding="utf-8")
            target.write_bytes(b"existing file")
            with patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(main(args), 1)
            self.assertEqual(target.read_bytes(), b"existing file")
            with patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(main(args[:-1] + [str(alert)]), 1)
            self.assertEqual(json.loads(alert.read_bytes()), MT5_PAYLOAD)
            for invalid in (args[1:], args[:-2], args + ["--suite-file", "suite.json"],
                            ["--in-process", "--output-file", str(target)]):
                with self.subTest(args=invalid), patch("sys.stderr", new_callable=io.StringIO), \
                        self.assertRaises(SystemExit) as exc:
                    main(invalid)
                self.assertEqual(exc.exception.code, 2)

    def test_checked_in_relay_rehearsal_suite(self):
        from relay_rehearsal import main

        suite = Path(__file__).resolve().parents[1] / "examples" / "relay" / "suite.json"
        with patch.dict(os.environ, {
            "WEDGE_API_KEY": "", "WEDGE_ENABLE_LIVE_MT5": "1",
            "WEDGE_ENABLE_SOLANA_QUOTES": "1",
        }), patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["--in-process", "--suite-file", str(suite)]), 0)
            report = json.loads(stdout.getvalue())
            self.assertEqual((report["status"], report["passed"], report["failed"]),
                             ("passed", 6, 0))
            self.assertEqual(report["transport"], "in_process")
            self.assertEqual([(a["case"], a["status"]) for a in report["alerts"]], [
                ("mt5-normalized", "simulated"), ("solana-buy", "simulated"),
                ("solana-sell", "simulated"), ("duplicate-member", "rejected"),
                ("fractional-raw-amount", "rejected"), ("json-depth", "rejected"),
            ])
            self.assertEqual(report["alerts"][-1]["http_status"], 400)
            self.assertEqual(report["alerts"][-1]["body_error"], "json_depth")
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_relay_junit_checked_in_suite_and_setup_error(self):
        from relay_rehearsal import main

        suite = Path(__file__).resolve().parents[1] / "examples" / "relay" / "suite.json"
        with patch.dict(os.environ, {"WEDGE_API_KEY": ""}), \
                patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(main(["--in-process", "--suite-file", str(suite), "--junit"]), 0)
            report = ET.fromstring(stdout.getvalue())
            self.assertEqual((report.get("tests"), report.get("failures"), report.get("errors")),
                             ("6", "0", "0"))
            self.assertEqual(len(report.findall("testcase")), 6)
            self.assertFalse(report.findall(".//failure"))
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()
        with tempfile.TemporaryDirectory() as directory:
            bad_suite = Path(directory) / "suite.json"
            bad_suite.write_text(json.dumps([{"name": "private-label", "alert": "missing.json",
                                             "expect": "missing.json"}]), encoding="utf-8")
            with patch("relay_rehearsal.httpx.Client") as client, \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                    patch("sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(main(["--suite-file", str(bad_suite), "--junit"]), 1)
                report = ET.fromstring(stdout.getvalue())
                self.assertEqual((report.get("tests"), report.get("failures"), report.get("errors")),
                                 ("1", "0", "1"))
                self.assertIsNotNone(report.find("testcase/error"))
                self.assertNotIn("private-label", stdout.getvalue() + stderr.getvalue())
                self.assertNotIn("missing.json", stdout.getvalue() + stderr.getvalue())
                client.assert_not_called()
        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as exc:
            main(["--in-process", "--junit"])
        self.assertEqual(exc.exception.code, 2)

    def test_relay_rehearsal_suite_validates_every_fixture_before_http(self):
        from relay_rehearsal import main

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "alert.json").write_text(json.dumps(MT5_PAYLOAD), encoding="utf-8")
            (root / "expected.json").write_text(json.dumps({
                "platform": "MT5", "details": {"mock": True, "symbol": "EURUSD",
                    "action": "buy", "volume": 0.1, "magic_number": "0"},
            }), encoding="utf-8")
            (root / "bad.json").write_text('{"secret":"sensitive"}', encoding="utf-8")
            valid = {"name": "valid", "alert": "alert.json", "expect": "expected.json"}
            suite = root / "suite.json"
            invalid_suites = [
                [],
                [dict(valid, name=f"case-{i}") for i in range(33)],
                [valid, valid],
                [valid, {**valid, "name": "bad", "expect": "bad.json"}],
                [valid, {**valid, "name": "bad", "alert": "../sensitive.json"}],
                [valid, {**valid, "name": "bad", "alert": str(root / "alert.json")}],
                [{**valid, "name": "bad\nname"}],
                [{**valid, "extra": True}],
            ]
            for manifest in invalid_suites:
                with self.subTest(manifest=manifest):
                    suite.write_text(json.dumps(manifest), encoding="utf-8")
                    with patch("relay_rehearsal.httpx.Client") as client, \
                            patch("sys.stderr", new_callable=io.StringIO) as stderr:
                        self.assertEqual(main(["--suite-file", str(suite)]), 1)
                        self.assertNotIn("sensitive", stderr.getvalue())
                        client.assert_not_called()
            suite.write_text('[{"name":"valid","name":"duplicate","alert":"alert.json",'
                             '"expect":"expected.json"}]', encoding="utf-8")
            with patch("relay_rehearsal.httpx.Client") as client, \
                    patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(main(["--suite-file", str(suite)]), 1)
                client.assert_not_called()
            with patch("relay_rehearsal.httpx.Client") as client, \
                    patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as exc:
                main(["--suite-file", str(suite), "--alert-file", "alert.json",
                      "--expect-file", "expected.json"])
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()

    def test_relay_rehearsal_rejection_contract_rejects_mismatches(self):
        from collections import Counter
        from relay_rehearsal import RejectedAlert, RehearsalError, rehearse

        case = RejectedAlert(b'{"engine":', Counter({(("body", 10), "json_invalid"): 1}))
        issue = {"loc": ["body", 10], "type": "json_invalid", "msg": "sensitive"}
        valid = {"detail": [issue]}
        for status, body, echo in (
            (200, valid, True), (403, valid, True), (422, valid, False),
            (422, {"detail": [{**issue, "loc": ["body", "volume"]}]}, True),
            (422, {"detail": [{**issue, "type": "other"}]}, True),
            (422, {"detail": [issue, issue]}, True),
            (422, {"detail": [{**issue, "loc": ["body", True]}]}, True),
            (422, {"detail": [{**issue, "input": "sensitive"}]}, True),
        ):
            requests = []

            def handler(request):
                requests.append(request.url.path)
                self.assertEqual(request.content, case.payload)
                first = len(requests) == 1
                headers = {"X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]} if first or echo else {}
                return httpx.Response(422 if first else status, json=valid if first else body, headers=headers)

            with self.subTest(status=status, body=body, echo=echo), httpx.Client(
                base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(handler),
            ) as client:
                with self.assertRaises(RehearsalError) as error:
                    rehearse(client, "unit-test-only", (case,))
                self.assertNotIn("sensitive", str(error.exception))
                self.assertEqual(requests, ["/webhook/validate", "/webhook/simulate"])

    def test_relay_rehearsal_matches_multiple_issues_independent_of_order(self):
        from relay_rehearsal import load_custom_case, rehearse

        with tempfile.TemporaryDirectory() as directory:
            alert = Path(directory) / "alert.json"
            expected = Path(directory) / "expected.json"
            alert.write_text('{"engine":"mt5"}', encoding="utf-8")
            expected.write_text(json.dumps({"issues": [
                {"loc": ["body", field], "type": "missing"}
                for field in ("volume", "action", "symbol")
            ]}), encoding="utf-8")
            result = rehearse(self.client, self.headers["X-Wedge-Key"],
                              (load_custom_case(alert, expected),))
            self.assertEqual(result[0]["status"], "rejected")
            self.assertEqual(result[0]["issue_count"], 3)
        self.notification.assert_not_awaited()

    def test_simulation_exposes_exact_adapter_intent(self):
        headers = {**self.headers, "Content-Type": "application/json"}
        mt5_body = json.dumps({**MT5_PAYLOAD, "magic_number": 2**63 - 1})
        solana_body = json.dumps(SOLANA_PAYLOAD)[:-1] + ',"slippage":0.289999999999999999999999999999}'
        cases = ((mt5_body, "magic_number", str(2**63 - 1)),
                 (solana_body, "slippage_bps", 28),
                 (json.dumps(MT5_PAYLOAD), "magic_number", "123456"),
                 (json.dumps(SOLANA_PAYLOAD), "slippage_bps", 100))
        for body, field, expected in cases:
            with self.subTest(field=field, expected=expected):
                ordinary = self.client.post("/webhook", content=body, headers=headers)
                self.assertEqual(ordinary.status_code, 200, ordinary.text)
                self.assertEqual(ordinary.json()["details"][field], expected)
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1", "WEDGE_ENABLE_SOLANA_QUOTES": "1"}), \
                        patch.object(webhook, "execute_mt5_order") as mt5, \
                        patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
                    self.notification.reset_mock()
                    rehearsal = self.client.post("/webhook/simulate", content=body, headers=headers)
                    self.assertEqual(rehearsal.status_code, 200, rehearsal.text)
                    self.assertEqual(rehearsal.json(), ordinary.json())
                    mt5.assert_not_called()
                    solana.assert_not_awaited()
                    self.notification.assert_not_awaited()

    def test_openapi_simulation_contract_describes_each_platform_acknowledgement(self):
        schema = self.client.get("/openapi.json").json()
        response_schema = schema["paths"]["/webhook/simulate"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
        schemas = schema["components"]["schemas"]
        discriminator = response_schema["discriminator"]
        self.assertEqual(discriminator["propertyName"], "platform")
        self.assertEqual(set(discriminator["mapping"]), {"MT5", "Solana"})
        self.assertEqual({variant["$ref"] for variant in response_schema["oneOf"]},
                         set(discriminator["mapping"].values()))

        for payload, platform, detail_types in (
            ({**MT5_PAYLOAD, "magic_number": 2**63 - 1}, "MT5",
             {"symbol": "string", "action": "string", "volume": "number", "magic_number": "string"}),
            ({**SOLANA_PAYLOAD, "volume": solana_executor.MAX_SAFE_RAW_AMOUNT, "slippage": 100}, "Solana",
             {"input_mint": "string", "output_mint": "string", "amount": "integer", "slippage_bps": "integer"}),
        ):
            with self.subTest(platform=platform):
                result = self.client.post("/webhook/simulate", json=payload, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.text)
                body = result.json()
                variant = schemas[discriminator["mapping"][platform].rsplit("/", 1)[-1]]
                self.assertEqual(set(variant["required"]), set(body))
                self.assertEqual(variant["properties"]["platform"]["const"], platform)
                self.assertEqual(variant["properties"]["status"]["const"], "simulated")
                details = schemas[variant["properties"]["details"]["$ref"].rsplit("/", 1)[-1]]
                self.assertEqual(set(details["required"]), set(body["details"]))
                self.assertEqual(set(details["properties"]), set(detail_types) | {"mock", "comment"})
                self.assertIs(details["properties"]["mock"]["const"], True)
                for field, json_type in detail_types.items():
                    self.assertEqual(details["properties"][field]["type"], json_type)
                if platform == "MT5":
                    self.assertRegex(body["details"]["magic_number"], details["properties"]["magic_number"]["pattern"])
                else:
                    self.assertEqual(details["properties"]["amount"]["maximum"], solana_executor.MAX_SAFE_RAW_AMOUNT)
                    self.assertEqual(details["properties"]["slippage_bps"]["maximum"], 10000)

    def test_validate_webhook_matches_ingress_rejections(self):
        headers = {**self.headers, "Content-Type": "application/json"}
        valid = json.dumps(MT5_PAYLOAD).encode()
        fractional = json.dumps(SOLANA_PAYLOAD).replace("100000000", "100000000.0000000001").encode()
        cases = (
            (valid, {}, 403),
            (valid, [("X-Wedge-Key", "unit-test-only")] * 2, 403),
            (valid, {**headers, "Content-Encoding": "gzip"}, 415),
            (valid, {**headers, "Content-Type": "text/plain"}, 415),
            (valid, {**headers, "Content-Range": "bytes 0-5/6"}, 400),
            (b"x" * (webhook.MAX_WEBHOOK_BODY_BYTES + 1), headers, 413),
            (b"\xff", headers, 400),
            (b"{", headers, 422),
            (valid[:-1] + b', "action": "sell"}', headers, 422),
            (fractional, headers, 422),
            (valid[:-1] + b', "private_field": true}', headers, 422),
        )
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for body, request_headers, status in cases:
                with self.subTest(status=status, headers=request_headers, prefix=body[:20]):
                    execution = self.client.post("/webhook", content=body, headers=request_headers)
                    self.assertEqual(execution.status_code, status)
                    for path in ("/webhook/validate", "/webhook/simulate"):
                        validation = self.client.post(path, content=body, headers=request_headers)
                        self.assertEqual(validation.status_code, status, path)
                        self.assertEqual(validation.json(), execution.json())
                        self.assertEqual(validation.headers["cache-control"], "no-store")
                        self.assertEqual(validation.headers.get("accept-encoding"), execution.headers.get("accept-encoding"))
            with patch.object(webhook, "API_KEY", ""):
                for path in ("/webhook/validate", "/webhook/simulate"):
                    response = self.client.post(path, content=valid, headers=headers)
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.headers["cache-control"], "no-store")
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_validate_webhook_rejects_unauthenticated_and_oversized_uploads_before_reading(self):
        for path, root_path in (("/webhook/validate", ""), ("/edge/webhook/validate/", "/edge"),
                                ("/webhook/simulate", ""), ("/edge/webhook/simulate/", "/edge")):
            for key, status in ((b"wrong", 403), (b"unit-test-only", 413)):
                with self.subTest(path=path, status=status):
                    downstream = AsyncMock()
                    middleware = webhook.WebhookBodyLimitMiddleware(downstream)
                    receive = AsyncMock(side_effect=AssertionError("Body must not be read"))
                    send = AsyncMock()
                    asyncio.run(middleware({
                        "type": "http", "method": "POST", "path": path, "root_path": root_path,
                        "headers": [(b"x-wedge-key", key), (b"content-length", b"16385")],
                    }, receive, send))
                    receive.assert_not_awaited()
                    downstream.assert_not_awaited()
                    self.assertEqual(send.await_args_list[0].args[0]["status"], status)
                    self.assertIn((b"cache-control", b"no-store"), send.await_args_list[0].args[0]["headers"])

    def test_validate_webhook_openapi_reuses_payload_and_ingress_contract(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        execution = paths["/webhook"]["post"]
        for path in ("/webhook/validate", "/webhook/simulate"):
            self.assertNotIn(path + "/", paths)
            operation = paths[path]["post"]
            self.assertEqual(operation["requestBody"], execution["requestBody"])
            self.assertEqual(operation["security"], execution["security"])
            self.assertEqual(set(operation["responses"]), set(execution["responses"]) - {"500"})
            for status in operation["responses"].keys() - {"200"}:
                self.assertEqual(operation["responses"][status], execution["responses"][status])
            self.assertIn("Cache-Control", operation["responses"]["200"]["headers"])

    def test_probe_methods_and_slash_aliases_do_not_redirect_or_dispatch(self):
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for root_path in ("", "/edge"):
                with TestClient(webhook.app, root_path=root_path, follow_redirects=False) as client:
                    for key in ("unit-test-only", ""):
                        with patch.object(webhook, "API_KEY", key):
                            for path in ("/health", "/health/", "/ready", "/ready/"):
                                with self.subTest(root_path=root_path, configured=bool(key), path=path):
                                    expected = 503 if path.startswith("/ready") and not key else 200
                                    get = client.get(root_path + path)
                                    head = client.head(root_path + path)
                                    for response in (get, head):
                                        self.assertEqual(response.status_code, expected)
                                        self.assertEqual(response.headers.get("cache-control"), "no-store")
                                        self.assertNotIn("location", response.headers)
                                    self.assertEqual(head.content, b"")
                                    self.assertEqual(head.headers.get("content-length"), get.headers.get("content-length"))
            mt5.assert_not_called()
            solana.assert_not_awaited()
        self.notification.assert_not_awaited()

    def test_webhook_trailing_slash_dispatches_without_redirect(self):
        for root_path in ("", "/edge"):
            with self.subTest(root_path=root_path), TestClient(
                webhook.app, root_path=root_path, follow_redirects=False
            ) as client, patch.object(webhook, "execute_mt5_order", return_value={"mock": True}) as executor:
                path = root_path + "/webhook/"
                response = client.post(path, json=MT5_PAYLOAD)
                self.assertEqual(response.status_code, 403)
                response = client.post(path, content=b"x" * (webhook.MAX_WEBHOOK_BODY_BYTES + 1), headers=self.headers)
                self.assertEqual(response.status_code, 413)
                executor.assert_not_called()

                response = client.post(path, json=MT5_PAYLOAD, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "simulated")
                self.assertEqual(response.headers.get("cache-control"), "no-store")
                self.assertNotIn("location", response.headers)
                executor.assert_called_once_with(symbol="EURUSD", action="buy", volume=0.1, magic=123456)

    def test_openapi_documents_webhook_outcomes_and_authentication(self):
        schema = self.client.get("/openapi.json").json()
        self.assertNotIn("/webhook/", schema["paths"])
        operation = schema["paths"]["/webhook"]["post"]
        responses = operation["responses"]
        validation = responses["422"]
        self.assertIn("duplicate JSON members", validation["description"])
        self.assertIn("omit submitted values", validation["description"])
        self.assertEqual(validation["content"]["application/json"]["schema"], {
            "$ref": "#/components/schemas/WebhookValidationError"
        })
        models = schema["components"]["schemas"]
        validation_error = models["WebhookValidationError"]
        self.assertEqual(validation_error["required"], ["detail"])
        self.assertEqual(validation_error["properties"]["detail"]["items"], {
            "$ref": "#/components/schemas/WebhookValidationIssue"
        })
        issue = models["WebhookValidationIssue"]
        self.assertEqual(set(issue["required"]), {"loc", "msg", "type"})
        self.assertEqual(set(issue["properties"]), {"loc", "msg", "type"})
        for status in ("400", "403", "408", "413", "415", "500", "503"):
            with self.subTest(status=status):
                self.assertEqual(responses[status]["content"]["application/json"]["schema"], {
                    "$ref": "#/components/schemas/WebhookError"
                })
        error_schema = schema["components"]["schemas"]["WebhookError"]
        self.assertEqual(error_schema["properties"]["detail"]["type"], "string")
        self.assertIn("detail", error_schema["required"])
        for status in ("simulated", "quote_only", "success", "partially_executed", "execution_unknown"):
            self.assertIn(status, responses["200"]["description"])
        self.assertIn("Reconcile", responses["200"]["description"])
        self.assertEqual(responses["200"]["content"]["application/json"]["schema"], {
            "$ref": "#/components/schemas/WebhookAcknowledgement"
        })
        acknowledgement = schema["components"]["schemas"]["WebhookAcknowledgement"]
        variants = {}
        for variant_ref in acknowledgement["anyOf"]:
            variant = models[variant_ref["$ref"].rsplit("/", 1)[-1]]
            self.assertEqual(set(variant["required"]), {"status", "platform", "details"})
            properties = variant["properties"]
            key = (properties["status"]["const"], properties["platform"]["const"])
            self.assertNotIn(key, variants)
            variants[key] = models[properties["details"]["$ref"].rsplit("/", 1)[-1]]
        self.assertEqual(set(variants), {
            ("simulated", "MT5"), ("simulated", "Solana"), ("quote_only", "Solana"),
            ("success", "MT5"), ("partially_executed", "MT5"), ("execution_unknown", "MT5"),
        })
        partial = variants[("partially_executed", "MT5")]
        unknown = variants[("execution_unknown", "MT5")]
        context = {"symbol", "action", "requested_volume", "magic_number"}
        self.assertEqual(set(partial["required"]), context | {
            "ticket", "volume", "price", "retcode", "comment", "partial",
        })
        self.assertEqual(set(unknown["required"]), context | {"message"})
        self.assertNotIn("ticket", unknown["properties"])
        self.assertEqual(unknown["properties"]["magic_number"]["type"], "string")
        quote_details = variants[("quote_only", "Solana")]
        quote = models[quote_details["properties"]["quote"]["$ref"].rsplit("/", 1)[-1]]
        self.assertEqual(set(quote["required"]), {
            "inputMint", "outputMint", "inAmount", "outAmount", "otherAmountThreshold",
            "swapMode", "slippageBps",
        })
        self.assertTrue(quote["additionalProperties"])
        for field in ("inAmount", "outAmount", "otherAmountThreshold"):
            self.assertEqual(quote["properties"][field]["type"], "string")
        # The schema is documentation only: do not introduce a new validation
        # failure after an order may already have been submitted.
        route = next(route for route in webhook.app.routes if route.path == "/webhook")
        self.assertIsNone(route.response_model)
        self.assertEqual(operation["security"], [{"APIKeyHeader": []}])
        self.assertEqual(schema["components"]["securitySchemes"]["APIKeyHeader"]["name"], "X-Wedge-Key")

    def test_openapi_explains_safe_webhook_usage_and_probe_scope(self):
        schema = self.client.get("/openapi.json").json()
        self.assertIn("simulation", schema["info"]["description"].lower())
        self.assertIn("never signs or submits", schema["info"]["description"])
        security = schema["components"]["securitySchemes"]["APIKeyHeader"]
        self.assertEqual(security["in"], "header")
        self.assertIn("exactly one", security["description"].lower())
        self.assertIn("not a cryptographic signature", security["description"])
        self.assertIn("trusted relay", security["description"])
        description = schema["paths"]["/webhook"]["post"]["description"]
        for warning in ("simulation-only", "no durable deduplication", "before retrying",
                        "UTF-8 JSON", str(webhook.MAX_WEBHOOK_BODY_BYTES)):
            self.assertIn(warning, description)
        for path in ("/health", "/ready"):
            probe = schema["paths"][path]["get"]["description"]
            self.assertIn("does not contact", probe)
        self.assertIn("authentication", schema["paths"]["/ready"]["get"]["description"])

    def test_openapi_documents_engine_specific_request_constraints(self):
        schema = self.client.get("/openapi.json").json()
        request = schema["paths"]["/webhook"]["post"]["requestBody"]
        self.assertEqual(request["content"]["application/json"]["schema"], {
            "$ref": "#/components/schemas/AlertPayload"
        })
        payload = schema["components"]["schemas"]["AlertPayload"]
        properties = payload["properties"]
        self.assertEqual(set(payload["required"]), {"engine", "symbol", "action", "volume"})
        self.assertFalse(payload["additionalProperties"])
        self.assertIn("base58-encoded 32-byte", properties["symbol"]["description"])
        self.assertIn("wrapped SOL", properties["symbol"]["description"])
        self.assertIn("lot size", properties["volume"]["description"])
        self.assertIn("raw input units", properties["volume"]["description"])
        self.assertIn(str(solana_executor.MAX_SAFE_RAW_AMOUNT), properties["volume"]["description"])
        self.assertIn("wrapped SOL for buys", properties["volume"]["description"])
        self.assertIn("rounded down", properties["slippage"]["description"])
        self.assertIn("not used by MT5", properties["slippage"]["description"])
        self.assertIn("not used by Solana", properties["magic_number"]["description"])
        # OpenAPI serialization can round large numeric bounds to a float.
        self.assertIn(str(mt5_executor.MAX_MT5_MAGIC_NUMBER), properties["magic_number"]["description"])
        self.assertEqual(properties["magic_number"]["format"], "int64")
        self.assertEqual(float(properties["magic_number"]["maximum"]), float(mt5_executor.MAX_MT5_MAGIC_NUMBER))
        self.assertEqual(properties["slippage"]["minimum"], 0)
        self.assertEqual(properties["slippage"]["maximum"], 100)
        self.assertEqual(properties["volume"]["exclusiveMinimum"], 0)

    def test_openapi_request_examples_are_valid_simulation_payloads(self):
        schema = self.client.get("/openapi.json").json()
        examples = schema["components"]["schemas"]["AlertPayload"]["examples"]
        self.assertEqual(examples, [MT5_PAYLOAD, SOLANA_PAYLOAD])
        for example, platform in zip(examples, ("MT5", "Solana")):
            with self.subTest(engine=example["engine"]):
                response = self.client.post("/webhook", json=example, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "simulated")
                self.assertEqual(response.json()["platform"], platform)
                self.assertTrue(response.json()["details"]["mock"])

    def test_openapi_documents_probe_response_contracts(self):
        schema = self.client.get("/openapi.json").json()
        models = schema["components"]["schemas"]
        for path, model, status in (
            ("/health", "HealthResponse", "online"),
            ("/ready", "ReadinessResponse", "ready"),
        ):
            with self.subTest(path=path):
                operation = schema["paths"][path]["get"]
                response = operation["responses"]["200"]["content"]["application/json"]["schema"]
                self.assertEqual(response, {"$ref": f"#/components/schemas/{model}"})
                self.assertEqual(models[model]["required"], ["status"])
                self.assertEqual(models[model]["properties"]["status"]["const"], status)
                self.assertEqual(self.client.get(path).json(), {"status": status})
                self.assertNotIn("security", operation)
        error = schema["paths"]["/ready"]["get"]["responses"]["503"]
        self.assertEqual(error["content"]["application/json"]["schema"], {
            "$ref": "#/components/schemas/WebhookError"
        })
        with patch.object(webhook, "API_KEY", ""):
            response = self.client.get("/ready")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json(), {"detail": "Webhook authentication is not configured."})

    def test_openapi_documents_operational_response_headers(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        for path, method, statuses in (
            ("/webhook", "post", ("200", "400", "403", "408", "413", "415", "422", "500", "503")),
            ("/health", "get", ("200",)),
            ("/ready", "get", ("200", "503")),
        ):
            responses = paths[path][method]["responses"]
            for status in statuses:
                with self.subTest(path=path, status=status):
                    header = responses[status]["headers"]["Cache-Control"]
                    self.assertEqual(header["schema"], {"type": "string", "enum": ["no-store"]})
                    self.assertTrue(header["required"])

        encoding_hint = paths["/webhook"]["post"]["responses"]["415"]["headers"]["Accept-Encoding"]
        self.assertEqual(encoding_hint["schema"], {"type": "string", "enum": ["identity"]})
        self.assertFalse(encoding_hint.get("required", False))
        self.assertIn("encoding", encoding_hint["description"].lower())
        with patch.object(webhook, "execute_mt5_order") as executor:
            unsupported_encoding = self.client.post(
                "/webhook", json=MT5_PAYLOAD, headers={**self.headers, "Content-Encoding": "gzip"},
            )
            unsupported_media = self.client.post(
                "/webhook", content=b"x", headers={**self.headers, "Content-Type": "text/plain"},
            )
            for response in (unsupported_encoding, unsupported_media):
                self.assertEqual(response.status_code, 415)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(unsupported_encoding.headers["Accept-Encoding"], "identity")
            self.assertNotIn("Accept-Encoding", unsupported_media.headers)
            executor.assert_not_called()
        self.notification.assert_not_awaited()

    def test_operational_responses_are_not_cacheable(self):
        # A cached readiness result can conceal a configuration failure, and
        # webhook responses may contain execution details.
        for root_path in ("", "/edge"):
            with self.subTest(root_path=root_path), TestClient(webhook.app, root_path=root_path) as client:
                for path in ("/health", "/ready"):
                    response = client.get(root_path + path)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers.get("cache-control"), "no-store")
                with patch.object(webhook, "API_KEY", ""):
                    response = client.get(root_path + "/ready")
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.headers.get("cache-control"), "no-store")
                    response = client.post(root_path + "/webhook", json=MT5_PAYLOAD, headers=self.headers)
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.headers.get("cache-control"), "no-store")

                for body, headers, expected in (
                    (MT5_PAYLOAD, self.headers, 200),
                    (SOLANA_PAYLOAD, self.headers, 200),
                    (MT5_PAYLOAD, {}, 403),
                    ({}, self.headers, 422),
                ):
                    response = client.post(root_path + "/webhook", json=body, headers=headers)
                    self.assertEqual(response.status_code, expected)
                    self.assertEqual(response.headers.get("cache-control"), "no-store")
                response = client.post(
                    root_path + "/webhook", content=b"x" * (webhook.MAX_WEBHOOK_BODY_BYTES + 1),
                    headers=self.headers,
                )
                self.assertEqual(response.status_code, 413)
                self.assertEqual(response.headers.get("cache-control"), "no-store")
                with patch.object(webhook, "execute_mt5_order", side_effect=RuntimeError("test failure")):
                    response = client.post(root_path + "/webhook", json=MT5_PAYLOAD, headers=self.headers)
                    self.assertEqual(response.status_code, 500)
                    self.assertEqual(response.headers.get("cache-control"), "no-store")
                self.assertNotIn("cache-control", client.get(root_path + "/openapi.json").headers)

    def test_readiness_distinguishes_liveness_from_auth_configuration(self):
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for key in ("", " ", "default-secure-wedge-key", "your-super-secure-webhook-key",
                        "invalid,key", "invalid key", "caf\u00e9", "unit-test-only"):
                with self.subTest(key=key), patch.object(webhook, "API_KEY", key):
                    health = self.client.get("/health")
                    readiness = self.client.get("/ready")
                    self.assertEqual(health.status_code, 200)
                    if key == "unit-test-only":
                        self.assertEqual(readiness.status_code, 200)
                        self.assertEqual(readiness.json(), {"status": "ready"})
                        self.assertNotIn(key, readiness.text)
                    else:
                        self.assertEqual(readiness.status_code, 503)
                        self.assertEqual(readiness.json(), {
                            "detail": "Webhook authentication is not configured."
                        })
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_unrelated_post_routes_are_rejected_without_reading_body(self):
        async def unread_body():
            self.fail("Unrelated POST body must not be consumed")
            yield b""

        async def check_routes():
            for root_path in ("", "/edge"):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=webhook.app, root_path=root_path),
                    base_url="http://test",
                ) as client:
                    for path, expected in (("/not-a-webhook", 404), ("/health", 405)):
                        with self.subTest(root_path=root_path, path=path):
                            response = await client.post(root_path + path, content=unread_body())
                            self.assertEqual(response.status_code, expected)

        asyncio.run(check_routes())
        self.notification.assert_not_awaited()

    def test_health_remains_available_when_worker_thread_pool_is_saturated(self):
        async def check_health():
            limiter = anyio.to_thread.current_default_thread_limiter()
            original_tokens = limiter.total_tokens
            borrower = object()
            limiter.total_tokens = 1
            limiter.acquire_on_behalf_of_nowait(borrower)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=webhook.app), base_url="http://test"
                ) as client:
                    response = await asyncio.wait_for(client.get("/health"), timeout=1.0)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"status": "online"})
            finally:
                limiter.release_on_behalf_of(borrower)
                limiter.total_tokens = original_tokens

        asyncio.run(check_health())

    def test_oversized_webhook_body_is_rejected_before_dispatch(self):
        body = json.dumps(MT5_PAYLOAD).encode() + b" " * (16 * 1024)
        with patch.object(webhook, "execute_mt5_order") as executor:
            response = self.client.post(
                "/webhook", content=body,
                headers={**self.headers, "Content-Type": "application/json"},
            )
            self.assertEqual(response.status_code, 413)
            self.assertEqual(response.json(), {"detail": "Webhook body exceeds 16384 bytes."})
            executor.assert_not_called()
            self.notification.assert_not_awaited()

    def test_webhook_body_at_limit_remains_valid(self):
        body = json.dumps(MT5_PAYLOAD).encode()
        body += b" " * (16 * 1024 - len(body))
        response = self.client.post(
            "/webhook", content=body,
            headers={**self.headers, "Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "simulated")

    def test_declared_oversized_body_is_rejected_without_receiving_bytes(self):
        for length in (b"16385", b"00016385", b"9" * 5000):
            for key, expected_status in ((b"unit-test-only", 413), (b"wrong", 403)):
                with self.subTest(length=length[:16], key=key):
                    downstream = AsyncMock()
                    middleware = webhook.WebhookBodyLimitMiddleware(downstream)
                    receive = AsyncMock(side_effect=AssertionError("Body must not be read"))
                    send = AsyncMock()
                    asyncio.run(middleware({
                        "type": "http", "method": "POST", "path": "/webhook",
                        "headers": [(b"x-wedge-key", key), (b"content-length", length)],
                    }, receive, send))
                    receive.assert_not_awaited()
                    downstream.assert_not_awaited()
                    self.assertEqual(send.await_args_list[0].args[0]["status"], expected_status)

    def test_unsupported_webhook_encoding_is_rejected_without_receiving_bytes(self):
        encodings = ([b"gzip"], [b"br"], [b""], [b"identity, gzip"], [b"identity", b"identity"])
        for values in encodings:
            for key, configured_key, expected in (
                (b"unit-test-only", "unit-test-only", 415),
                (b"wrong", "unit-test-only", 403),
                (b"unit-test-only", "", 503),
            ):
                with self.subTest(encodings=values, expected=expected), patch.object(webhook, "API_KEY", configured_key):
                    downstream = AsyncMock()
                    middleware = webhook.WebhookBodyLimitMiddleware(downstream)
                    receive = AsyncMock(side_effect=AssertionError("Body must not be read"))
                    send = AsyncMock()
                    asyncio.run(middleware({
                        "type": "http", "method": "POST", "path": "/webhook",
                        "headers": [(b"x-wedge-key", key)]
                        + [(b"content-encoding", value) for value in values],
                    }, receive, send))
                    receive.assert_not_awaited()
                    downstream.assert_not_awaited()
                    start = send.await_args_list[0].args[0]
                    self.assertEqual(start["status"], expected)
                    self.assertIn((b"cache-control", b"no-store"), start["headers"])
                    if expected == 415:
                        self.assertIn((b"accept-encoding", b"identity"), start["headers"])
                        self.assertEqual(json.loads(send.await_args_list[1].args[0]["body"]), {
                            "detail": "Unsupported webhook content encoding."
                        })

    def test_identity_webhook_encoding_remains_compatible(self):
        for headers in (self.headers, {**self.headers, "Content-Encoding": "Identity"}):
            with self.subTest(headers=headers):
                response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "simulated")

    def test_unsupported_webhook_media_types_are_rejected_without_receiving_bytes(self):
        media_types = (
            [b"text/plain"], [b"application/xml"], [b""],
            [b"application/\xe2\x84\xaa+json"],
            [b"application/json", b"application/json"],
            [b"application/json", b"text/plain"],
            [b"application/json, text/plain"],
            [b"application/json; charset=utf-8, text/plain"],
            [b"application/json; charset"],
            [b"application/json; charset="],
            [b'application/json; profile="unterminated'],
            [b"application/json; charset=utf-8; CHARSET=latin-1"],
            [b"application/json; profile=one; profile=one"],
            [b"application/json; profile=bad\x00value"],
        )
        for values in media_types:
            for key, configured_key, expected in (
                (b"unit-test-only", "unit-test-only", 415),
                (b"wrong", "unit-test-only", 403),
                (b"unit-test-only", "", 503),
            ):
                with self.subTest(media_types=values, expected=expected), patch.object(webhook, "API_KEY", configured_key):
                    downstream = AsyncMock()
                    receive = AsyncMock(side_effect=AssertionError("Body must not be read"))
                    send = AsyncMock()
                    asyncio.run(webhook.WebhookBodyLimitMiddleware(downstream)({
                        "type": "http", "method": "POST", "path": "/webhook",
                        "headers": [(b"x-wedge-key", key)]
                        + [(b"content-type", value) for value in values],
                    }, receive, send))
                    receive.assert_not_awaited()
                    downstream.assert_not_awaited()
                    start = send.await_args_list[0].args[0]
                    self.assertEqual(start["status"], expected)
                    self.assertIn((b"cache-control", b"no-store"), start["headers"])
                    if expected == 415:
                        self.assertEqual(json.loads(send.await_args_list[1].args[0]["body"]), {
                            "detail": "Unsupported webhook media type."
                        })

    def test_json_webhook_media_types_remain_compatible(self):
        for media_type in ("application/json", "Application/JSON; charset=utf-8",
                           "application/vnd.wedge+json",
                           'application/json; profile="a;b"; charset="utf-8"',
                           'application/json; profile="a\\"b"'):
            with self.subTest(media_type=media_type):
                headers = {**self.headers, "Content-Type": media_type}
                response = self.client.post("/webhook", content=json.dumps(MT5_PAYLOAD), headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "simulated")

    def test_webhook_rejects_non_utf8_wire_bodies_before_dispatch(self):
        payload = {**MT5_PAYLOAD, "symbol": "EURUSD.\u00e9"}
        text = json.dumps(payload, ensure_ascii=False)
        bodies = [text.encode(encoding) for encoding in (
            "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be",
            "utf-32", "utf-32-le", "utf-32-be", "latin-1",
        )]
        bodies.append(text.encode("utf-8") + b"\x00")
        with patch.object(webhook, "execute_mt5_order", return_value={"mock": True}) as mt5, patch.object(
            webhook, "execute_solana_swap", new_callable=AsyncMock
        ) as solana:
            for body in bodies:
                with self.subTest(prefix=body[:12]):
                    response = self.client.post(
                        "/webhook", content=body,
                        headers={**self.headers, "Content-Type": "application/json"},
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json(), {"detail": "Webhook body must be UTF-8 JSON without a BOM."})
                    self.assertEqual(response.headers["cache-control"], "no-store")
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_webhook_accepts_utf8_multibyte_body(self):
        body = json.dumps({**MT5_PAYLOAD, "symbol": "EURUSD.\u00e9"}, ensure_ascii=False).encode("utf-8")
        response = self.client.post(
            "/webhook", content=body,
            headers={**self.headers, "Content-Type": "application/json; charset=utf-8"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "simulated")

    def test_webhook_rejects_excessive_json_depth_before_dispatch(self):
        headers = {**self.headers, "Content-Type": "application/json"}
        with patch.object(webhook, "execute_mt5_order") as mt5, patch.object(
            webhook, "execute_solana_swap", new_callable=AsyncMock
        ) as solana:
            for opening, closing in (("[", "]"), ('{"a":', "}")):
                for depth in (64, 65, 1100):
                    with self.subTest(opening=opening, depth=depth):
                        body = json.dumps(MT5_PAYLOAD)[:-1] + ',"extra":' + opening * depth + '"private"' + closing * depth + "}"
                        response = self.client.post("/webhook", content=body, headers=headers)
                        self.assertEqual(response.status_code, 400)
                        self.assertEqual(response.json(), {"detail": "Webhook JSON exceeds 64 nesting levels."})
                        self.assertEqual(response.headers["cache-control"], "no-store")
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_webhook_depth_boundary_and_escaped_strings(self):
        headers = {**self.headers, "Content-Type": "application/json"}
        nested = json.dumps(MT5_PAYLOAD)[:-1] + ',"extra":' + "[" * 63 + "0" + "]" * 63 + "}"
        response = self.client.post("/webhook", content=nested, headers=headers)
        self.assertEqual(response.status_code, 422)  # Normal extra-field validation.
        symbol = 'EURUSD.\\"' + "[" * 70
        response = self.client.post("/webhook", json={**MT5_PAYLOAD, "symbol": symbol}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "simulated")

    def test_streamed_oversized_body_stops_at_limit_without_content_length(self):
        downstream = AsyncMock()
        middleware = webhook.WebhookBodyLimitMiddleware(downstream)
        receive = AsyncMock(side_effect=[
            {"type": "http.request", "body": b"a" * 8192, "more_body": True},
            {"type": "http.request", "body": b"b" * 8193, "more_body": True},
            {"type": "http.request", "body": b"remaining", "more_body": False},
        ])
        send = AsyncMock()
        asyncio.run(middleware({
            "type": "http", "method": "POST", "path": "/webhook",
            "headers": [(b"x-wedge-key", b"unit-test-only")],
        }, receive, send))
        self.assertEqual(receive.await_count, 2)
        downstream.assert_not_awaited()
        self.assertEqual(send.await_args_list[0].args[0]["status"], 413)

    def test_understated_content_length_cannot_bypass_actual_byte_limit(self):
        for lengths in ([b"1"], [b"16384"]):
            with self.subTest(lengths=lengths):
                downstream = AsyncMock()
                middleware = webhook.WebhookBodyLimitMiddleware(downstream)
                receive = AsyncMock(return_value={
                    "type": "http.request", "body": b"x" * (webhook.MAX_WEBHOOK_BODY_BYTES + 1),
                    "more_body": False,
                })
                send = AsyncMock()
                asyncio.run(middleware({
                    "type": "http", "method": "POST", "path": "/webhook",
                    "headers": [(b"x-wedge-key", b"unit-test-only")]
                    + [(b"content-length", length) for length in lengths],
                }, receive, send))
                receive.assert_awaited_once()
                downstream.assert_not_awaited()
                self.assertEqual(send.await_args_list[0].args[0]["status"], 413)

    def test_streamed_body_rejects_understated_length_without_waiting_for_more(self):
        for declared_length, chunks in ((b"0", [b"a"]), (b"3", [b"abc", b"d"])):
            with self.subTest(declared_length=declared_length):
                downstream, send = AsyncMock(), AsyncMock()
                receive = AsyncMock(side_effect=[
                    *({"type": "http.request", "body": chunk, "more_body": True} for chunk in chunks),
                    AssertionError("Must not read after detecting invalid framing"),
                ])
                asyncio.run(webhook.WebhookBodyLimitMiddleware(downstream)({
                    "type": "http", "method": "POST", "path": "/webhook",
                    "headers": [(b"x-wedge-key", b"unit-test-only"), (b"content-length", declared_length)],
                }, receive, send))
                self.assertEqual(receive.await_count, len(chunks))
                downstream.assert_not_awaited()
                self.assertEqual(send.await_args_list[0].args[0]["status"], 400)
                self.assertIn((b"cache-control", b"no-store"), send.await_args_list[0].args[0]["headers"])
                self.assertEqual(json.loads(send.await_args_list[1].args[0]["body"]), {
                    "detail": "Invalid webhook body framing."
                })

    def test_invalid_framing_is_rejected_before_receiving_bytes(self):
        for framing in (
            [(b"content-length", b"invalid")],
            [(b"content-length", b"")],
            [(b"content-length", b"-1")],
            [(b"content-length", b"1, 1")],
            [(b"content-length", b"1"), (b"content-length", b"1")],
            [(b"content-length", b"1"), (b"content-length", b"16385")],
            [(b"content-length", b"1"), (b"transfer-encoding", b"chunked")],
            [(b"transfer-encoding", b"")],
            [(b"transfer-encoding", b"identity")],
            [(b"transfer-encoding", b"gzip")],
            [(b"transfer-encoding", b"gzip, chunked")],
            [(b"transfer-encoding", b"chunked, chunked")],
            [(b"transfer-encoding", b"chunked; foo=bar")],
            [(b"transfer-encoding", b"chun\xe2\x84\xaaed")],
            [(b"transfer-encoding", b"chunked"), (b"transfer-encoding", b"chunked")],
            [(b"content-length", b"1"), (b"transfer-encoding", b"")],
            [(b"content-range", b"bytes 0-63/1000")],
            [(b"content-range", b"")],
            [(b"content-range", b"bytes 0-63/1000"), (b"content-range", b"bytes 0-63/1000")],
            [(b"content-range", b"bytes 0-63/1000"), (b"content-length", b"64")],
        ):
            for key, expected_status in ((b"unit-test-only", 400), (b"wrong", 403)):
                with self.subTest(framing=framing, key=key):
                    downstream, receive, send = AsyncMock(), AsyncMock(), AsyncMock()
                    middleware = webhook.WebhookBodyLimitMiddleware(downstream)
                    asyncio.run(middleware({
                        "type": "http", "method": "POST", "path": "/webhook",
                        "headers": [(b"x-wedge-key", key)] + framing,
                    }, receive, send))
                    receive.assert_not_awaited()
                    downstream.assert_not_awaited()
                    self.assertEqual(send.await_args_list[0].args[0]["status"], expected_status)
                    if expected_status == 400:
                        self.assertEqual(json.loads(send.await_args_list[1].args[0]["body"]), {
                            "detail": "Invalid webhook body framing."
                        })

    def test_webhook_content_range_never_dispatches_even_valid_json(self):
        with patch.object(webhook, "execute_mt5_order", return_value={"mock": True}) as mt5, patch.object(
            webhook, "execute_solana_swap", new_callable=AsyncMock, return_value={"mock": True}
        ) as solana:
            for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                with self.subTest(engine=payload["engine"]):
                    response = self.client.post("/webhook", json=payload, headers={
                        **self.headers, "Content-Range": "bytes 0-63/1000",
                    })
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json(), {"detail": "Invalid webhook body framing."})
                    self.assertEqual(response.headers["cache-control"], "no-store")
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_declared_length_must_match_complete_webhook_body(self):
        body = json.dumps({**MT5_PAYLOAD, "symbol": "EURUSD.\u00e9"}, ensure_ascii=False).encode("utf-8")
        with patch.object(webhook, "execute_mt5_order", return_value={"mock": True}) as execute:
            for offset in (-1, 1):
                with self.subTest(offset=offset):
                    response = self.client.post("/webhook", content=body, headers={
                        **self.headers, "Content-Type": "application/json",
                        "Content-Length": str(len(body) + offset),
                    })
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json(), {"detail": "Invalid webhook body framing."})
                    self.assertEqual(response.headers["cache-control"], "no-store")
            execute.assert_not_called()
            self.notification.assert_not_awaited()
            response = self.client.post("/webhook", content=body, headers={
                **self.headers, "Content-Type": "application/json",
                "Content-Length": "000" + str(len(body)),
            })
            self.assertEqual(response.status_code, 200)
            execute.assert_called_once()

    def test_chunked_webhook_without_content_length_is_accepted(self):
        body = json.dumps(MT5_PAYLOAD).encode("utf-8")
        for encoding in ("chunked", "Chunked", "\tCHUNKED "):
            with self.subTest(encoding=encoding), patch.object(
                webhook, "execute_mt5_order", return_value={"mock": True}
            ) as execute:
                response = self.client.post("/webhook", content=iter((body[:10], body[10:])), headers={
                    **self.headers, "Content-Type": "application/json", "Transfer-Encoding": encoding,
                })
                self.assertEqual(response.status_code, 200)
                execute.assert_called_once()

    def test_streamed_valid_body_reaches_downstream_unchanged(self):
        async def downstream(scope, receive, send):
            self.assertEqual(await receive(), {
                "type": "http.request", "body": b"abc\xc3\xa9def", "more_body": False,
            })
            self.assertEqual(await receive(), {"type": "http.disconnect"})

        for framing in ([], [(b"content-length", b"8")]):
            with self.subTest(framing=framing):
                middleware = webhook.WebhookBodyLimitMiddleware(downstream)
                receive = AsyncMock(side_effect=[
                    {"type": "http.request", "body": b"abc\xc3", "more_body": True},
                    {"type": "http.request", "body": b"\xa9def", "more_body": False},
                    {"type": "http.disconnect"},
                ])
                asyncio.run(middleware({
                    "type": "http", "method": "POST", "path": "/webhook",
                    "headers": [(b"x-wedge-key", b"unit-test-only")] + framing,
                }, receive, AsyncMock()))
                self.assertEqual(receive.await_count, 3)

    def test_slow_streamed_body_times_out_before_dispatch(self):
        downstream = AsyncMock()
        middleware = webhook.WebhookBodyLimitMiddleware(downstream)
        send = AsyncMock()
        chunks = 0
        cancelled = False

        async def receive():
            nonlocal chunks, cancelled
            try:
                # Each chunk arrives within the timeout, but the whole body does not.
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                cancelled = True
                raise
            chunks += 1
            return {"type": "http.request", "body": b"a", "more_body": chunks < 10}

        with patch.object(webhook, "WEBHOOK_BODY_TIMEOUT_SECONDS", 0.08, create=True):
            asyncio.run(middleware({
                "type": "http", "method": "POST", "path": "/webhook",
                "headers": [(b"x-wedge-key", b"unit-test-only")],
            }, receive, send))

        self.assertTrue(cancelled)
        downstream.assert_not_awaited()
        self.assertEqual(send.await_count, 2)
        self.assertEqual(send.await_args_list[0].args[0]["status"], 408)
        self.assertEqual(json.loads(send.await_args_list[1].args[0]["body"]), {
            "detail": "Webhook body read timed out."
        })

    def test_disconnected_stream_is_not_dispatched_or_answered(self):
        downstream = AsyncMock()
        middleware = webhook.WebhookBodyLimitMiddleware(downstream)
        receive = AsyncMock(side_effect=[
            {"type": "http.request", "body": b"partial", "more_body": True},
            {"type": "http.disconnect"},
        ])
        send = AsyncMock()
        asyncio.run(middleware({
            "type": "http", "method": "POST", "path": "/webhook",
            "headers": [(b"x-wedge-key", b"unit-test-only")],
        }, receive, send))
        downstream.assert_not_awaited()
        send.assert_not_awaited()

    def test_prefixed_webhook_keeps_authentication_and_body_limits(self):
        async def check_routes():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=webhook.app, root_path="/edge"),
                base_url="http://test",
            ) as client:
                for path in ("/webhook", "/edge/webhook"):
                    with self.subTest(path=path):
                        response = await client.post(path, json=MT5_PAYLOAD)
                        self.assertEqual(response.status_code, 403)
                        response = await client.post(
                            path, content=b"x" * (webhook.MAX_WEBHOOK_BODY_BYTES + 1),
                            headers=self.headers,
                        )
                        self.assertEqual(response.status_code, 413)
                        response = await client.post(path, json=MT5_PAYLOAD, headers=self.headers)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json()["status"], "simulated")

        asyncio.run(check_routes())

    def test_missing_or_placeholder_configuration_fails_closed(self):
        for key in ("", " ", "default-secure-wedge-key", "your-super-secure-webhook-key"):
            with self.subTest(key=key), patch.object(webhook, "API_KEY", key):
                with patch.object(webhook, "execute_mt5_order") as mt5, \
                        patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
                    for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                        for headers in ({"X-Wedge-Key": key}, {}):
                            response = self.client.post("/webhook", json=payload, headers=headers)
                            self.assertEqual(response.status_code, 503)
                            self.assertEqual(response.json(), {"detail": "Webhook authentication is not configured."})
                    mt5.assert_not_called()
                    solana.assert_not_awaited()
                    self.notification.assert_not_awaited()

    def test_wrong_and_missing_keys_do_not_dispatch(self):
        with patch.object(webhook, "execute_mt5_order") as executor:
            for headers in ({}, {"X-Wedge-Key": "wrong"}):
                self.assertEqual(self.client.post("/webhook", json=MT5_PAYLOAD, headers=headers).status_code, 403)
            executor.assert_not_called()

    def test_ambiguous_or_unusable_key_configuration_fails_before_body_read(self):
        cases = (
            "alpha,beta", "default-secure-wedge-key ", " leading-space", "internal space",
            "tab\tkey", "newline\nkey", "control\x00key", "delete\x7fkey", "caf\u00e9",
        )
        for key in cases:
            with self.subTest(key=key), patch.object(webhook, "API_KEY", key):
                downstream = AsyncMock()
                middleware = webhook.WebhookBodyLimitMiddleware(downstream)
                receive = AsyncMock(return_value={"type": "http.request", "body": b"{"})
                send = AsyncMock()
                asyncio.run(middleware({
                    "type": "http", "method": "POST", "path": "/webhook",
                    "headers": [(b"x-wedge-key", key.encode("latin-1"))],
                }, receive, send))
                receive.assert_not_awaited()
                downstream.assert_not_awaited()
                self.assertEqual(send.await_args_list[0].args[0]["status"], 503)
                self.assertEqual(json.loads(send.await_args_list[1].args[0]["body"]), {
                    "detail": "Webhook authentication is not configured."
                })

    def test_printable_single_header_key_remains_supported(self):
        key = "unit-test_+/.=~!"
        with patch.object(webhook, "API_KEY", key):
            response = self.client.post("/webhook", json=MT5_PAYLOAD, headers={"X-Wedge-Key": key})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "simulated")
            for wrong_key in (key + ",other", key.lower() + "x"):
                response = self.client.post("/webhook", json=MT5_PAYLOAD, headers={"X-Wedge-Key": wrong_key})
                self.assertEqual(response.status_code, 403)

    def test_unauthorized_webhooks_are_rejected_without_reading_body(self):
        cases = (
            ("unit-test-only", [], 403),
            ("unit-test-only", [(b"x-wedge-key", b"wrong")], 403),
            ("unit-test-only", [(b"x-wedge-key", b"unit-test-only")] * 2, 403),
            ("", [(b"x-wedge-key", b"unit-test-only")], 503),
            ("your-super-secure-webhook-key", [(b"x-wedge-key", b"your-super-secure-webhook-key")], 503),
        )
        for path, root_path in (("/webhook", ""), ("/edge/webhook", "/edge"), ("/webhook/", "")):
            for key, headers, status in cases:
                with self.subTest(path=path, status=status, headers=headers), patch.object(webhook, "API_KEY", key):
                    downstream = AsyncMock()
                    middleware = webhook.WebhookBodyLimitMiddleware(downstream)
                    receive = AsyncMock(return_value={"type": "http.request", "body": b"{"})
                    send = AsyncMock()
                    asyncio.run(middleware({
                        "type": "http", "method": "POST", "path": path,
                        "root_path": root_path, "headers": headers,
                    }, receive, send))
                    receive.assert_not_awaited()
                    downstream.assert_not_awaited()
                    self.assertEqual(send.await_args_list[0].args[0]["status"], status)

    def test_authentication_precedes_malformed_or_oversized_body(self):
        for body in (b"{", b"x" * (webhook.MAX_WEBHOOK_BODY_BYTES + 1)):
            with self.subTest(size=len(body)):
                response = self.client.post("/webhook", content=body, headers={"Content-Type": "application/json"})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json(), {"detail": "Invalid X-Wedge-Key."})
        response = self.client.post("/webhook", content=b"{", headers={**self.headers, "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.post("/not-a-webhook", json={}).status_code, 404)

    def test_duplicate_authentication_headers_do_not_dispatch(self):
        cases = (
            [("X-Wedge-Key", "unit-test-only"), ("X-Wedge-Key", "wrong")],
            [("X-Wedge-Key", "wrong"), ("x-wedge-key", "unit-test-only")],
            [("X-Wedge-Key", "unit-test-only"), ("x-wedge-key", "unit-test-only")],
        )
        with patch.object(webhook, "execute_mt5_order", return_value={"mock": True}) as mt5, patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock, return_value={"mock": True}) as solana:
            for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                for headers in cases:
                    with self.subTest(engine=payload["engine"], headers=headers):
                        response = self.client.post("/webhook", json=payload, headers=headers)
                        self.assertEqual(response.status_code, 403, response.text)
                        self.assertEqual(response.json(), {"detail": "Invalid X-Wedge-Key."})
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_duplicate_json_members_do_not_dispatch(self):
        fragments = (
            '"action":"sell"',
            '"action":"buy"',
            r'"\u0061ction":"sell"',
            '"volume":2',
            '"symbol":"synthetic-private-value"',
            '"nested":{"synthetic-private-key":1,"synthetic-private-key":2}',
        )
        expected = {"detail": [{
            "loc": ["body"],
            "msg": "Duplicate JSON object members are not permitted",
            "type": "duplicate_json_key",
        }]}
        with patch.object(webhook, "execute_mt5_order", return_value={"mock": True}) as mt5, patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock, return_value={"mock": True}) as solana:
            for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                for fragment in fragments + (f'"engine":"{payload["engine"]}"',):
                    with self.subTest(engine=payload["engine"], fragment=fragment):
                        body = json.dumps(payload)[:-1] + "," + fragment + "}"
                        response = self.client.post(
                            "/webhook", content=body,
                            headers={**self.headers, "Content-Type": "application/json"},
                        )
                        self.assertEqual(response.status_code, 422, response.text)
                        self.assertEqual(response.json(), expected)
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_duplicate_json_members_preserve_authentication_precedence(self):
        body = json.dumps(MT5_PAYLOAD)[:-1] + ',"action":"sell"}'
        with patch.object(webhook, "execute_mt5_order") as executor:
            response = self.client.post(
                "/webhook", content=body, headers={"Content-Type": "application/json"},
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json(), {"detail": "Invalid X-Wedge-Key."})
            executor.assert_not_called()
            self.notification.assert_not_awaited()

    def test_invalid_payloads_do_not_dispatch(self):
        invalid = [
            {"engine": "unknown"}, {"action": "hold"}, {"action": "BUY"},
            {"volume": 0}, {"volume": -1}, {"volume": True}, {"volume": "1"},
            {"symbol": " "}, {"slippage": -1}, {"slippage": 101},
            {"magic_number": -1}, {"magic_number": None}, {"magic_number": True},
            {"magic_number": 1.0}, {"magic_number": 2**63}, {"unexpected": True},
        ]
        with patch.object(webhook, "execute_mt5_order") as executor:
            for changes in invalid:
                with self.subTest(changes=changes):
                    response = self.client.post("/webhook", json={**MT5_PAYLOAD, **changes}, headers=self.headers)
                    self.assertEqual(response.status_code, 422, response.text)
            executor.assert_not_called()

    def test_non_finite_json_returns_422(self):
        expected = {"detail": [{
            "loc": ["body"], "msg": "Invalid JSON body", "type": "json_invalid",
        }]}
        headers = {**self.headers, "Content-Type": "application/json"}
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for value in ("NaN", "Infinity", "-Infinity"):
                for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                    bodies = (
                        json.dumps({**payload, "volume": 1}).replace('"volume": 1', '"volume": ' + value),
                        json.dumps(payload)[:-1] + ',"private-field":[' + value + ']}',
                        value,
                    )
                    for body in bodies:
                        with self.subTest(engine=payload["engine"], body=body):
                            response = self.client.post("/webhook", content=body, headers=headers)
                            self.assertEqual(response.status_code, 422, response.text)
                            self.assertEqual(response.json(), expected)
                            self.assertEqual(response.headers.get("cache-control"), "no-store")
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_unrepresentable_json_decimals_are_rejected_independently_of_context(self):
        expected = {"detail": [{
            "loc": ["body"], "msg": "Invalid JSON body", "type": "json_invalid",
        }]}
        headers = {**self.headers, "Content-Type": "application/json"}
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for trap in (True, False):
                with localcontext() as context:
                    context.traps[InvalidOperation] = trap
                    for exponent in ("9" * 32, "-" + "9" * 32):
                        number = "1e" + exponent
                        for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                            bodies = (
                                json.dumps(payload)[:-1] + ',"slippage":' + number + '}',
                                json.dumps(payload)[:-1] + ',"private-field":[' + number + ']}',
                                number,
                            )
                            for body in bodies:
                                with self.subTest(trap=trap, body=body):
                                    response = self.client.post("/webhook", content=body, headers=headers)
                                    self.assertEqual(response.status_code, 422, response.text)
                                    self.assertEqual(response.json(), expected)
                                    self.assertEqual(response.headers.get("cache-control"), "no-store")
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_quoted_non_finite_tokens_remain_valid_symbols(self):
        for symbol in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(symbol=symbol):
                response = self.client.post("/webhook", json={**MT5_PAYLOAD, "symbol": symbol}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["details"]["symbol"], symbol)

    def test_webhook_integer_digit_limit_is_enforced_before_decoding(self):
        headers = {**self.headers, "Content-Type": "application/json"}
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                for digits in (641, 4301):
                    for sign in ("", "-"):
                        with self.subTest(engine=payload["engine"], digits=digits, sign=sign):
                            body = json.dumps(payload)[:-1] + ',"magic_number":' + sign + '9' * digits + '}'
                            response = self.client.post("/webhook", content=body, headers=headers)
                            self.assertEqual(response.status_code, 400, response.text)
                            self.assertEqual(response.json(), {"detail": "Webhook JSON exceeds the integer digit limit."})
                            self.assertEqual(response.headers.get("cache-control"), "no-store")
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_webhook_integer_limit_preserves_other_json_tokens(self):
        headers = {**self.headers, "Content-Type": "application/json"}
        base = json.dumps(MT5_PAYLOAD)[:-1]
        # A boundary-sized integer is handled by ordinary field validation.
        response = self.client.post("/webhook", content=base + ',"magic_number":' + '9' * 640 + '}', headers=headers)
        self.assertEqual(response.status_code, 422, response.text)
        # Digits within strings (including escaped quotes) are not integer tokens.
        response = self.client.post("/webhook", content=base + ',"unknown":' + json.dumps('"' + '9' * 641) + '}', headers=headers)
        self.assertEqual(response.status_code, 422, response.text)
        # Decimal and exponent notation retain the existing numeric validation.
        for value in ("1." + "0" * 641, "1e" + "0" * 641):
            with self.subTest(notation=value[:4]):
                response = self.client.post("/webhook", content=base + ',"slippage":' + value + '}', headers=headers)
                self.assertEqual(response.status_code, 200, response.text)

    def test_mt5_control_characters_never_reach_executor(self):
        with patch.object(webhook, "execute_mt5_order", return_value={"mock": True}) as executor:
            for char in ("\x00", "\n", "\r", "\t", "\x7f", "\x85", "\ud800"):
                with self.subTest(char=repr(char)):
                    body = json.dumps({**MT5_PAYLOAD, "symbol": "EURUSD" + char + "private-suffix"})
                    response = self.client.post("/webhook", content=body, headers={**self.headers, "Content-Type": "application/json"})
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertNotIn("private-suffix", response.text)
            executor.assert_not_called()
            self.notification.assert_not_awaited()

    def test_mt5_broker_symbol_suffixes_remain_supported(self):
        for symbol in ("EURUSD.a", "US30-DEC", "GOLD#", "Index 100", "EURUSD.\u6771\u4eac"):
            with self.subTest(symbol=symbol):
                response = self.client.post("/webhook", json={**MT5_PAYLOAD, "symbol": symbol}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["details"]["symbol"], symbol)

    def test_unicode_line_and_bidi_controls_do_not_dispatch(self):
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana:
            for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                original = payload["symbol"]
                for char in UNSAFE_SYMBOL_FORMATTING:
                    for symbol in (char + original, original[:3] + char + original[3:], original + char):
                        with self.subTest(engine=payload["engine"], symbol=repr(symbol)):
                            response = self.client.post("/webhook", json={**payload, "symbol": symbol}, headers=self.headers)
                            self.assertEqual(response.status_code, 422, response.text)
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_symbol_edge_control_characters_do_not_dispatch(self):
        with patch.object(webhook, "execute_mt5_order", return_value={"mock": True}) as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock, return_value={"mock": True}) as solana:
            for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                for char in ("\n", "\r", "\t", "\x0b", "\x0c", "\x85"):
                    for symbol in (char + payload["symbol"], payload["symbol"] + char):
                        with self.subTest(engine=payload["engine"], symbol=repr(symbol)):
                            response = self.client.post("/webhook", json={**payload, "symbol": symbol}, headers=self.headers)
                            self.assertEqual(response.status_code, 422, response.text)
            mt5.assert_not_called()
            solana.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_symbol_ordinary_space_padding_remains_supported(self):
        for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
            with self.subTest(engine=payload["engine"]):
                response = self.client.post("/webhook", json={**payload, "symbol": " " + payload["symbol"] + " "}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                details = response.json()["details"]
                field = "symbol" if payload["engine"] == "mt5" else "output_mint"
                self.assertEqual(details[field], payload["symbol"])

    def test_unknown_fields_are_redacted_without_hiding_known_field_errors(self):
        payload = {
            **MT5_PAYLOAD, "volume": 0,
            "synthetic-private-field": "synthetic-private-value",
            "another-private-field": {"nested": "sensitive"},
        }
        with patch.object(webhook, "execute_mt5_order") as executor:
            response = self.client.post("/webhook", json=payload, headers=self.headers)
            self.assertEqual(response.status_code, 422)
            for value in ("synthetic-private-field", "synthetic-private-value", "another-private-field", "sensitive"):
                self.assertNotIn(value, response.text)
            errors = response.json()["detail"]
            extra_errors = [error for error in errors if error["type"] == "extra_forbidden"]
            self.assertEqual(len(extra_errors), 1)
            self.assertEqual(extra_errors[0]["loc"], ["body"])
            self.assertTrue(any(error["loc"] == ["body", "volume"] for error in errors))
            executor.assert_not_called()
            self.notification.assert_not_awaited()

    def test_invalid_solana_raw_units_and_mints_do_not_dispatch(self):
        with patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as executor:
            for changes in (
                {"volume": 0.5}, {"volume": 2**53}, {"symbol": "not-a-mint"},
                {"symbol": "2" * 32}, {"symbol": "1" * 33}, {"symbol": "z" * 44},
            ):
                with self.subTest(changes=changes):
                    response = self.client.post("/webhook", json={**SOLANA_PAYLOAD, **changes}, headers=self.headers)
                    self.assertEqual(response.status_code, 422, response.text)
            executor.assert_not_called()

    def test_solana_same_mint_swaps_do_not_dispatch(self):
        wrapped_sol = "So11111111111111111111111111111111111111112"
        with patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock, return_value={"mock": True}) as executor:
            for action in ("buy", "sell"):
                with self.subTest(action=action):
                    response = self.client.post("/webhook", json={
                        **SOLANA_PAYLOAD, "symbol": wrapped_sol, "action": action,
                    }, headers=self.headers)
                    self.assertEqual(response.status_code, 422, response.text)
            executor.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_solana_fractional_json_amounts_cannot_round_to_integers(self):
        cases = (
            "1.0000000000000000001", "0.99999999999999999999",
            "9007199254740991.1", "10000000000000000001e-19",
        )
        with patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock, return_value={"mock": True}) as executor:
            for value in cases:
                with self.subTest(value=value):
                    body = json.dumps({**SOLANA_PAYLOAD, "volume": 1}).replace('"volume": 1', '"volume": ' + value)
                    response = self.client.post(
                        "/webhook", content=body,
                        headers={**self.headers, "Content-Type": "application/json"},
                    )
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(response.json(), {"detail": [{
                        "loc": ["body", "volume"],
                        "msg": "Solana volume must be an integer in raw input units",
                        "type": "solana_raw_amount",
                    }]})
            executor.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_solana_exact_integer_json_amounts_remain_valid(self):
        for value, expected in (("1.0", 1), ("1e3", 1000), ("9007199254740991.0", 2**53 - 1)):
            with self.subTest(value=value):
                body = json.dumps({**SOLANA_PAYLOAD, "volume": 1}).replace('"volume": 1', '"volume": ' + value)
                response = self.client.post(
                    "/webhook", content=body,
                    headers={**self.headers, "Content-Type": "application/json"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "simulated")
                self.assertEqual(response.json()["details"]["amount"], expected)

    def test_solana_raw_slippage_cannot_round_out_of_range(self):
        cases = ("-1e-1000", "100.00000000000000000001")
        with patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock, return_value={"mock": True}) as executor:
            for value in cases:
                with self.subTest(value=value):
                    body = json.dumps(SOLANA_PAYLOAD)[:-1] + ',"slippage":' + value + "}"
                    response = self.client.post(
                        "/webhook", content=body,
                        headers={**self.headers, "Content-Type": "application/json"},
                    )
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(response.json()["detail"][0]["type"], "solana_slippage_range")
            executor.assert_not_awaited()
            self.notification.assert_not_awaited()

    def test_mt5_raw_slippage_cannot_round_out_of_range(self):
        with patch.object(webhook, "execute_mt5_order") as executor:
            for value in ("-1e-1000", "100.00000000000000000001"):
                with self.subTest(value=value):
                    body = json.dumps(MT5_PAYLOAD)[:-1] + ',"slippage":' + value + "}"
                    response = self.client.post(
                        "/webhook", content=body,
                        headers={**self.headers, "Content-Type": "application/json"},
                    )
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(response.json()["detail"][0]["loc"], ["body", "slippage"])
            executor.assert_not_called()
            self.notification.assert_not_awaited()

    def test_mt5_exact_slippage_boundaries_remain_valid(self):
        for value in ("0", "-0.0", "1e-1000", "100.0"):
            with self.subTest(value=value):
                body = json.dumps(MT5_PAYLOAD)[:-1] + ',"slippage":' + value + "}"
                response = self.client.post(
                    "/webhook", content=body,
                    headers={**self.headers, "Content-Type": "application/json"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "simulated")

    def test_solana_raw_slippage_reaches_quote_without_rounding_up(self):
        handler = Mock(side_effect=lambda request: httpx.Response(200, json=quote_for_request(request)))
        cases = (
            ("0.009999999999999999999999999999999999", 0),
            ("0.289999999999999999999999999999999999", 28),
            ("99.99999999999999999999999999999999999", 9999),
            ("2.9e-1", 29), ("1e-1000", 0), ("100", 10000),
        )
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            for value, expected in cases:
                with self.subTest(value=value):
                    body = json.dumps(SOLANA_PAYLOAD)[:-1] + ',"slippage":' + value + "}"
                    result = self.client.post(
                        "/webhook", content=body,
                        headers={**self.headers, "Content-Type": "application/json"},
                    )
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(result.json()["status"], "quote_only")
                    self.assertEqual(int(handler.call_args.args[0].url.params["slippageBps"]), expected)
            self.assertTrue(all(call.args[0].method == "GET" for call in handler.call_args_list))

    def test_solana_mint_with_leading_zero_bytes_is_valid(self):
        response = self.client.post(
            "/webhook", json={**SOLANA_PAYLOAD, "symbol": "1" * 31 + "2"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "simulated")

    def test_mt5_default_does_not_send_orders_even_if_installed(self):
        terminal = Mock()
        with patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
            response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "simulated")
        self.assertNotIn("ticket", response.json()["details"])
        self.assertEqual(self.notification.await_args.args[0], "Trade Simulated")
        self.assertIn("Simulation only; no order sent.", self.notification.await_args.args[1])
        self.assertNotIn("Ticket:", self.notification.await_args.args[1])
        terminal.initialize.assert_not_called()
        terminal.order_send.assert_not_called()

    def test_solana_simulation_uses_no_network(self):
        with patch.object(solana_executor.httpx, "AsyncClient") as network:
            response = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "simulated")
            self.assertNotIn("tx_signature", response.json()["details"])
            self.assertEqual(response.json()["details"]["amount"], 100000000)
            self.assertIn("Input amount (raw units): 100000000\n", self.notification.await_args.args[1])
            self.assertIn("No transaction signed or submitted.", self.notification.await_args.args[1])
            self.assertNotIn("Tx Signature:", self.notification.await_args.args[1])
            network.assert_not_called()

    def test_execution_modes_require_exact_opt_in(self):
        terminal = Mock()
        flags = ("WEDGE_ENABLE_LIVE_MT5", "WEDGE_ENABLE_SOLANA_QUOTES")
        with patch.object(mt5_executor, "MT5_AVAILABLE", True), \
                patch.object(mt5_executor, "mt5", terminal, create=True), \
                patch.object(solana_executor.httpx, "AsyncClient") as network:
            for value in (None, "", "0", "true", "yes", "on", "01", " 1", "1 ", "false"):
                with self.subTest(value=value), patch.dict(os.environ, {
                    "SOLANA_PRIVATE_KEY": "synthetic-legacy-key",
                }):
                    for flag in flags:
                        if value is None:
                            os.environ.pop(flag, None)
                        else:
                            os.environ[flag] = value
                    for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                        response = self.client.post("/webhook", json=payload, headers=self.headers)
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.json()["status"], "simulated")
                        self.assertTrue(response.json()["details"]["mock"])
                        self.assertNotIn("ticket", response.json()["details"])
                        self.assertNotIn("tx_signature", response.json()["details"])
                        self.assertNotIn("synthetic-legacy-key", response.text)
            terminal.assert_not_called()
            terminal.initialize.assert_not_called()
            terminal.order_send.assert_not_called()
            network.assert_not_called()

    def test_quote_only_never_claims_execution(self):
        with patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as executor:
            executor.return_value = {"status": "quote_only", "quote": {}}
            response = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
            self.assertEqual(response.json()["status"], "quote_only")
            self.assertIsInstance(executor.await_args.kwargs["amount"], int)
            self.assertEqual(self.notification.await_args.args[0], "Quote Retrieved (No Trade Executed)")
            self.assertIn("Input amount (raw units): 100000000\n", self.notification.await_args.args[1])
            self.assertIn("No transaction signed or submitted.", self.notification.await_args.args[1])
            self.assertNotIn("Tx Signature:", self.notification.await_args.args[1])

    def test_validated_quote_preserves_all_json_members(self):
        quotes = []

        def handler(request):
            quote = {
                **quote_for_request(request),
                "_sample": "provider metadata",
                "metadata": [{"_safe": True, "other": None}],
            }
            quotes.append(quote)
            return httpx.Response(200, json=quote)

        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            response = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "quote_only")
        self.assertEqual(response.json()["details"]["quote"], quotes[0])
        simulation = self.client.post("/webhook/simulate", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(simulation.status_code, 200)
        report = quote_report_from_bytes(response.content, simulation.content)
        self.assertEqual(report["context_comparison"]["status"], "matched")
        self.assertEqual(report["quoted_out_amount"], "123")
        self.assertNotIn("provider metadata", json.dumps(report))
        acknowledgement = webhook.WebhookAcknowledgement.model_validate(response.json(), strict=True)
        self.assertEqual(acknowledgement.model_dump(), response.json())
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.notification.assert_awaited_once()
        self.assertEqual(self.notification.await_args.args[0], "Quote Retrieved (No Trade Executed)")

    def test_invalid_upstream_quote_is_not_reported_as_success(self):
        handler = Mock(side_effect=lambda request: httpx.Response(200, json={"error": "synthetic-private-diagnostic"}))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500, result.text)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        self.assertEqual(self.notification.await_args.args[0], "Solana Request Failed")
        self.assertNotIn("synthetic-private-diagnostic", str(self.notification.await_args))
        handler.assert_called_once()
        self.assertEqual(handler.call_args.args[0].method, "GET")

    def test_inconsistent_quote_threshold_returns_redacted_failure(self):
        handler = Mock(side_effect=lambda request: httpx.Response(200, json={
            **quote_for_request(request), "otherAmountThreshold": "1",
            "privateDiagnostic": "synthetic-private-diagnostic",
        }))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500, result.text)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        self.assertEqual(self.notification.await_args.args[0], "Solana Request Failed")
        self.assertNotIn("synthetic-private-diagnostic", str(self.notification.await_args))
        handler.assert_called_once()
        self.assertEqual(handler.call_args.args[0].method, "GET")

    def test_upstream_quote_rejects_duplicate_json_members(self):
        handler = Mock()
        quote = {
            "inputMint": "So11111111111111111111111111111111111111112",
            "outputMint": SOLANA_PAYLOAD["symbol"],
            "inAmount": str(SOLANA_PAYLOAD["volume"]),
            "outAmount": "123",
            "otherAmountThreshold": "121",
            "swapMode": "ExactIn",
            "slippageBps": 100,
        }
        body = json.dumps(quote)
        invalid_bodies = (
            '{"outAmount":"999",' + body[1:],
            body[:-1] + ',"outAmount":"123"}',
            body[:-1] + r',"out\u0041mount":"123"}',
            body[:-1] + ',"routePlan":[{"swapInfo":{"label":"a","label":"b"}}]}',
        )
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            for invalid in invalid_bodies:
                with self.subTest(body=invalid):
                    handler.return_value = httpx.Response(200, content=invalid.encode())
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                    self.assertEqual(result.status_code, 500, result.text)
                    self.assertEqual(result.json(), {"detail": "Solana request failed."})
                    self.assertEqual(self.notification.await_args.args[0], "Solana Request Failed")
            handler.return_value = httpx.Response(200, content=body.encode())
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["details"]["quote"], quote)
            self.assertTrue(all(call.args[0].method == "GET" for call in handler.call_args_list))

    def test_upstream_quote_oversized_integer_returns_redacted_failure(self):
        def handler(request):
            body = json.dumps(quote_for_request(request))[:-1] + ',"metadata":' + '9' * 641 + '}'
            return httpx.Response(200, content=body.encode())

        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        self.assertEqual(self.notification.await_args.args[0], "Solana Request Failed")

    def test_quote_requires_utf8_json_on_the_wire(self):
        for encoding in ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be", "utf-8-sig", "latin-1", "utf-8"):
            with self.subTest(encoding=encoding):
                streams = []

                def handler(request):
                    quote = {**quote_for_request(request), "label": "caf\u00e9"}
                    body = json.dumps(quote, ensure_ascii=False).encode(encoding)
                    # A split multibyte character must still decode correctly.
                    split = body.index(b"\xc3\xa9") + 1 if encoding == "utf-8" else 1
                    stream = QuoteBodyStream([body[:split], body[split:]])
                    streams.append(stream)
                    return httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(body))}, stream=stream)

                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertTrue(streams[0].closed)
                if encoding == "utf-8":
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(result.json()["details"]["quote"]["label"], "caf\u00e9")
                else:
                    self.assertEqual(result.status_code, 500, result.text)
                    self.assertEqual(result.json(), {"detail": "Solana request failed."})
                    self.assertEqual(self.notification.await_args.args[0], "Solana Request Failed")

    def test_quote_nesting_is_bounded_before_response_serialization(self):
        for prefix, suffix in (("[", "]"), ('{"child":', "}")):
            for depth in (63, 64, 970):
                with self.subTest(container=prefix, depth=depth):
                    def handler(request):
                        body = json.dumps(quote_for_request(request))[:-1]
                        body += ',"metadata":' + prefix * depth + '"private-value"' + suffix * depth + "}"
                        return httpx.Response(200, content=body.encode())

                    self.notification.reset_mock()
                    with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                        result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                    if depth == 63:  # Root object plus 63 nested containers.
                        self.assertEqual(result.status_code, 200, result.text)
                        self.assertEqual(result.json()["status"], "quote_only")
                        self.assertEqual(self.notification.await_args.args[0], "Quote Retrieved (No Trade Executed)")
                    else:
                        self.assertEqual(result.status_code, 500, result.text)
                        self.assertEqual(result.json(), {"detail": "Solana request failed."})
                        self.assertEqual(self.notification.await_args.args[0], "Solana Request Failed")
                        self.assertNotIn("private-value", str(self.notification.await_args))

    def test_slow_upstream_quote_is_cancelled_and_reported_as_failure(self):
        cancelled = Mock()

        async def slow_get(request):
            try:
                await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                cancelled()
                raise
            return httpx.Response(200, json=quote_for_request(request))

        handler = AsyncMock(side_effect=slow_get)
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler), patch.object(solana_executor, "QUOTE_TIMEOUT_SECONDS", 0.05):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500, result.text)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        self.assertEqual(self.notification.await_args.args[0], "Solana Request Failed")
        cancelled.assert_called_once()
        handler.assert_awaited_once()
        self.assertEqual(handler.call_args.args[0].method, "GET")

    def test_oversized_quote_stream_is_closed_before_remaining_bytes_are_read(self):
        stream = QuoteBodyStream([b" " * (128 * 1024), b" " * (128 * 1024 + 1), b"unread"])
        handler = Mock(return_value=httpx.Response(200, stream=stream))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500, result.text)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        self.assertEqual(stream.read_count, 2)
        self.assertTrue(stream.closed)
        self.assertFalse(self.notification.await_args.kwargs["success"])

    def test_declared_oversized_quote_is_rejected_without_reading_body(self):
        for length in ("262145", "000262145", "9" * 5000):
            with self.subTest(length=length[:16]):
                stream = QuoteBodyStream([b"unread"])
                handler = Mock(return_value=httpx.Response(
                    200, headers={"Content-Length": length}, stream=stream,
                ))
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(stream.read_count, 0)
                self.assertTrue(stream.closed)

    def test_understated_quote_length_cannot_bypass_stream_limit(self):
        stream = QuoteBodyStream([b" " * (256 * 1024 + 1), b"unread"])
        handler = Mock(return_value=httpx.Response(
            200, headers={"Content-Length": "1"}, stream=stream,
        ))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        self.assertEqual(stream.read_count, 1)
        self.assertTrue(stream.closed)

    def test_quote_rejects_understated_length_before_reading_remaining_chunks(self):
        # Stay below the independent byte limit so only the declared length
        # can trigger early rejection, rather than EOF or the overall timeout.
        stream = QuoteBodyStream([b"{}", b" ", b"unread"])
        handler = Mock(return_value=httpx.Response(
            200, headers={"Content-Length": "2"}, stream=stream,
        ))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500, result.text)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        self.assertEqual(stream.read_count, 2)
        self.assertTrue(stream.closed)
        self.assertFalse(self.notification.await_args.kwargs["success"])

    def test_empty_declared_quote_is_rejected_without_reading_body(self):
        for value in ("0", "000"):
            with self.subTest(value=value):
                stream = QuoteBodyStream([b"unexpected", b"unread"])
                handler = Mock(return_value=httpx.Response(
                    200, headers={"Content-Length": value}, stream=stream,
                ))
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(stream.read_count, 0)
                self.assertTrue(stream.closed)

    def test_invalid_quote_length_is_rejected_without_reading_body(self):
        for values in ([""], ["-1"], ["+1"], ["1.0"], ["1, 1"], ["1", "1"]):
            with self.subTest(values=values):
                stream = QuoteBodyStream([b"unread"])
                headers = [("Content-Length", value) for value in values]
                handler = Mock(return_value=httpx.Response(200, headers=headers, stream=stream))
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(stream.read_count, 0)
                self.assertTrue(stream.closed)

    def test_quote_rejects_conflicting_transfer_encoding_and_length(self):
        for encoding in ("chunked", ""):
            with self.subTest(encoding=encoding):
                streams = []

                def handler(request):
                    body = json.dumps(quote_for_request(request)).encode()
                    stream = QuoteBodyStream([body])
                    streams.append(stream)
                    return httpx.Response(200, headers={
                        "Content-Length": str(len(body)), "Transfer-Encoding": encoding,
                    }, stream=stream)

                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(streams[0].read_count, 0)
                self.assertTrue(streams[0].closed)

    def test_unsupported_quote_transfer_encoding_is_rejected_before_body_read(self):
        for values in ([""], ["identity"], ["gzip"], ["gzip, chunked"],
                       ["chunked, chunked"], ["chunked; foo=bar"], ["chunked", "chunked"],
                       [b"chun\xe2\x84\xaaed"]):
            with self.subTest(values=values):
                streams = []

                def handler(request):
                    body = json.dumps(quote_for_request(request)).encode()
                    stream = QuoteBodyStream([body])
                    streams.append(stream)
                    headers = [(b"transfer-encoding", value.encode("ascii") if isinstance(value, str) else value)
                               for value in values]
                    return httpx.Response(200, headers=headers, stream=stream)

                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(streams[0].read_count, 0)
                self.assertTrue(streams[0].closed)

    def test_chunked_quote_without_content_length_remains_compatible(self):
        for encoding in ("chunked", "ChUnKeD", "\tchunked "):
            with self.subTest(encoding=encoding):
                def handler(request):
                    body = json.dumps(quote_for_request(request)).encode()
                    return httpx.Response(200, headers={"Transfer-Encoding": encoding},
                                          stream=QuoteBodyStream([body[:10], body[10:]]))

                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["status"], "quote_only")

    def test_quote_length_must_match_complete_body(self):
        for offset in (-1, 0, 1):
            with self.subTest(offset=offset):
                streams = []

                def handler(request):
                    body = json.dumps(quote_for_request(request)).encode()
                    stream = QuoteBodyStream([body[:10], body[10:]])
                    streams.append(stream)
                    return httpx.Response(200, headers={"Content-Length": str(len(body) + offset)}, stream=stream)

                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                if offset:
                    self.assertEqual(result.status_code, 500, result.text)
                    self.assertEqual(result.json(), {"detail": "Solana request failed."})
                else:
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(result.json()["status"], "quote_only")
                self.assertTrue(streams[0].closed)

    def test_quote_at_response_size_limit_remains_valid(self):
        maximum = solana_executor.MAX_QUOTE_BODY_BYTES
        for headers in ({"Content-Length": str(maximum)}, {"Content-Length": f"000{maximum}"},
                        {}, {"Transfer-Encoding": "chunked"}):
            for extra_byte in (False, True):
                with self.subTest(headers=headers, extra_byte=extra_byte):
                    streams = []

                    def handler(request):
                        body = json.dumps(quote_for_request(request)).encode()
                        chunks = [body, b" " * (maximum - len(body))]
                        if extra_byte:
                            # A complete valid quote plus trailing JSON whitespace still
                            # exceeds the byte limit; later chunks must remain unread.
                            chunks.extend([b" ", b"unread"])
                        stream = QuoteBodyStream(chunks)
                        streams.append(stream)
                        return httpx.Response(200, headers=headers, stream=stream)

                    self.notification.reset_mock()
                    with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                        result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                    self.assertTrue(streams[0].closed)
                    if extra_byte:
                        self.assertEqual(result.status_code, 500, result.text)
                        self.assertEqual(result.json(), {"detail": "Solana request failed."})
                        self.assertEqual(streams[0].read_count, 3)
                        self.assertFalse(self.notification.await_args.kwargs["success"])
                    else:
                        self.assertEqual(result.status_code, 200, result.text)
                        self.assertEqual(result.json()["status"], "quote_only")
                        self.assertEqual(streams[0].read_count, 2)
                        self.assertTrue(self.notification.await_args.kwargs["success"])

    def test_encoded_quote_is_rejected_without_reading_body(self):
        for encodings in (["gzip"], [""], [" \t"], ["identity, identity"], ["identity", "identity"]):
            with self.subTest(encodings=encodings):
                stream = QuoteBodyStream([b"unread"])
                headers = [("Content-Encoding", value) for value in encodings]
                handler = Mock(return_value=httpx.Response(200, headers=headers, stream=stream))
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(stream.read_count, 0)
                self.assertTrue(stream.closed)
                self.assertEqual(handler.call_args.args[0].headers["Accept-Encoding"], "identity")

    def test_identity_quote_encoding_remains_compatible(self):
        for headers in ({}, {"Content-Encoding": "identity"}, {"Content-Encoding": " IDENTITY "}):
            with self.subTest(headers=headers):
                def handler(request):
                    body = json.dumps(quote_for_request(request)).encode()
                    return httpx.Response(200, headers=headers, stream=QuoteBodyStream([body]))

                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["status"], "quote_only")

    def test_invalid_quote_media_type_is_rejected_without_reading_body(self):
        for values in (["text/html"], ["text/json"], [""], [" \t"],
                       ["application/json, application/json"],
                       ["application/json", "application/json"], ["application/+json"],
                       [b"application/\xe2\x84\xaa+json"],
                       ["application/json; charset"],
                       ["application/json; charset="],
                       ['application/json; profile="unterminated'],
                       ["application/json; charset=utf-8; CHARSET=latin-1"],
                       ["application/json; profile=one; profile=one"],
                       [b"application/json; profile=bad\x00value"]):
            with self.subTest(values=values):
                stream = QuoteBodyStream([b"unread"])
                headers = [(b"content-type", value.encode("ascii") if isinstance(value, str) else value)
                           for value in values]
                handler = Mock(return_value=httpx.Response(200, headers=headers, stream=stream))
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(stream.read_count, 0)
                self.assertTrue(stream.closed)
                self.assertFalse(self.notification.await_args.kwargs["success"])

    def test_json_quote_media_type_remains_compatible(self):
        for media_type in (None, "application/json", " Application/JSON; charset=utf-8 ",
                           "application/vnd.jupiter+json",
                           'application/json; profile="a;b"; charset="utf-8"',
                           'application/json; profile="a\\"b"'):
            with self.subTest(media_type=media_type):
                def handler(request):
                    body = json.dumps(quote_for_request(request)).encode()
                    headers = {} if media_type is None else {"Content-Type": media_type}
                    return httpx.Response(200, headers=headers, stream=QuoteBodyStream([body]))

                mock_handler = Mock(side_effect=handler)
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(mock_handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["status"], "quote_only")
                self.assertEqual(mock_handler.call_args.args[0].headers["Accept"], "application/json")

    def test_upstream_http_error_closes_stream_without_reading_body(self):
        stream = QuoteBodyStream([b"private upstream error"])
        handler = Mock(return_value=httpx.Response(503, stream=stream))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        self.assertEqual(stream.read_count, 0)
        self.assertTrue(stream.closed)

    def test_quote_redirect_is_not_followed_even_when_client_allows_redirects(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                stream = QuoteBodyStream([b"unused redirect body"])
                handler = Mock(side_effect=[
                    httpx.Response(status, headers={"Location": "https://redirect.example/quote"}, stream=stream),
                    httpx.Response(200, json={}),
                ])
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), \
                        mock_quote_client(handler, follow_redirects=True):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                handler.assert_called_once()
                self.assertEqual(stream.read_count, 0)
                self.assertTrue(stream.closed)

    def test_non_ok_success_status_is_not_a_complete_quote(self):
        for status in (201, 202, 203, 204, 205, 206, 226):
            with self.subTest(status=status):
                streams = []

                def handler(request):
                    stream = QuoteBodyStream([json.dumps(quote_for_request(request)).encode()])
                    streams.append(stream)
                    return httpx.Response(status, headers={"Content-Type": "application/json"}, stream=stream)

                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(len(streams), 1)
                self.assertEqual(streams[0].read_count, 0)
                self.assertTrue(streams[0].closed)
                self.assertFalse(self.notification.await_args.kwargs["success"])

    def test_range_header_on_ok_quote_is_rejected_without_reading_body(self):
        for ranges in (["bytes 0-127/256"], [""], ["bytes 0-127/256", "bytes 0-127/256"]):
            with self.subTest(ranges=ranges):
                streams = []

                def handler(request):
                    stream = QuoteBodyStream([json.dumps(quote_for_request(request)).encode()])
                    streams.append(stream)
                    headers = [("Content-Type", "application/json")]
                    headers.extend(("Content-Range", value) for value in ranges)
                    return httpx.Response(200, headers=headers, stream=stream)

                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                    result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
                self.assertEqual(result.status_code, 500, result.text)
                self.assertEqual(result.json(), {"detail": "Solana request failed."})
                self.assertEqual(len(streams), 1)
                self.assertEqual(streams[0].read_count, 0)
                self.assertTrue(streams[0].closed)
                self.assertFalse(self.notification.await_args.kwargs["success"])

    def test_stalled_quote_body_is_cancelled_and_closed(self):
        cancelled = Mock()

        class StalledStream(QuoteBodyStream):
            async def __aiter__(self):
                yield b"{"
                try:
                    await asyncio.Future()
                finally:
                    cancelled()

        stream = StalledStream([])
        handler = Mock(return_value=httpx.Response(200, stream=stream))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler), patch.object(solana_executor, "QUOTE_TIMEOUT_SECONDS", 0.1):
            result = self.client.post("/webhook", json=SOLANA_PAYLOAD, headers=self.headers)
        self.assertEqual(result.status_code, 500)
        self.assertEqual(result.json(), {"detail": "Solana request failed."})
        cancelled.assert_called_once()
        self.assertTrue(stream.closed)

    def test_executor_failure_is_redacted(self):
        with patch.object(webhook, "execute_mt5_order", side_effect=RuntimeError("secret diagnostic")):
            response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret diagnostic", response.text)
        self.assertNotIn("secret diagnostic", str(self.notification.await_args))

    def test_notification_exception_preserves_successful_webhook_outcome(self):
        self.notification.side_effect = RuntimeError("notification secret")
        for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
            with self.subTest(engine=payload["engine"]):
                response = self.client.post("/webhook", json=payload, headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "simulated")
        self.assertEqual(self.notification.await_count, 2)

    def test_notification_exception_preserves_executor_error(self):
        self.notification.side_effect = RuntimeError("notification secret")
        with patch.object(webhook, "execute_mt5_order", side_effect=RuntimeError("broker secret")):
            response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "MT5 execution failed."})
        self.notification.assert_awaited_once()

    def test_notification_logging_failure_preserves_successful_webhook_outcome(self):
        self.notification.side_effect = RuntimeError("notification secret")
        with patch.object(webhook.logger, "warning", side_effect=OSError("logging unavailable")) as warning:
            for payload in (MT5_PAYLOAD, SOLANA_PAYLOAD):
                with self.subTest(engine=payload["engine"]):
                    response = self.client.post("/webhook", json=payload, headers=self.headers)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["status"], "simulated")
                    self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertEqual(self.notification.await_count, 2)
        self.assertEqual(warning.call_count, 2)

    def test_executor_logging_failure_preserves_redacted_error(self):
        cases = (
            (MT5_PAYLOAD, "execute_mt5_order", "MT5 execution failed."),
            (SOLANA_PAYLOAD, "execute_solana_swap", "Solana request failed."),
        )
        self.notification.side_effect = RuntimeError("notification secret")
        for payload, executor, detail in cases:
            with self.subTest(engine=payload["engine"]):
                self.notification.reset_mock()
                with patch.object(webhook, executor, side_effect=RuntimeError("adapter secret")) as adapter, \
                        patch.object(webhook.logger, "warning", side_effect=OSError("logging unavailable")) as warning:
                    response = self.client.post("/webhook", json=payload, headers=self.headers)
                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json(), {"detail": detail})
                self.assertEqual(response.headers.get("cache-control"), "no-store")
                adapter.assert_called_once()
                self.notification.assert_awaited_once()
                self.assertEqual(warning.call_count, 2)

    def test_terminal_cleanup_failure_preserves_confirmed_order(self):
        terminal = Mock()
        terminal.initialize.return_value = True
        terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
        terminal.TRADE_RETCODE_DONE = 10009
        terminal.order_send.return_value = SimpleNamespace(
            retcode=10009, order=123, volume=0.1, price=1.1, comment="done"
        )
        terminal.shutdown.side_effect = RuntimeError("private terminal diagnostic")
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
            with self.assertLogs(level="WARNING") as logs:
                response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "success")
        self.assertEqual(response.json()["details"]["ticket"], 123)
        self.assertNotIn("private terminal diagnostic", "\n".join(logs.output))
        terminal.order_send.assert_called_once()
        terminal.shutdown.assert_called_once()
        self.assertEqual(self.notification.await_args.args[0], "Trade Executed Successfully")
        self.assertIn("Ticket: 123", self.notification.await_args.args[1])

    def test_mt5_logging_failure_preserves_submission_acknowledgement(self):
        cases = (
            (SimpleNamespace(retcode=10009, order=123, volume=0.1, price=1.1, comment="done"), "success"),
            (SimpleNamespace(retcode=10010, order=123, volume=0.04, price=1.1, comment="partial"), "partially_executed"),
            (None, "execution_unknown"),
        )
        for result, expected in cases:
            with self.subTest(expected=expected):
                terminal = Mock()
                terminal.initialize.return_value = True
                terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
                terminal.order_send.return_value = result
                terminal.shutdown.side_effect = RuntimeError("private terminal diagnostic")
                self.notification.reset_mock()
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), \
                        patch.object(mt5_executor, "MT5_AVAILABLE", True), \
                        patch.object(mt5_executor, "mt5", terminal, create=True), \
                        patch.object(mt5_executor.logger, "warning", side_effect=OSError("logging unavailable")) as cleanup_log, \
                        patch.object(webhook.logger, "warning", side_effect=OSError("logging unavailable")) as outcome_log:
                    response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], expected)
                self.assertEqual(response.headers.get("cache-control"), "no-store")
                terminal.order_send.assert_called_once()
                terminal.shutdown.assert_called_once()
                cleanup_log.assert_called_once()
                if result is None:
                    outcome_log.assert_called_once()
                    self.assertNotIn("ticket", response.json()["details"])
                else:
                    outcome_log.assert_not_called()
                    self.assertEqual(response.json()["details"]["ticket"], 123)
                self.notification.assert_awaited_once()

    def test_mt5_fill_classification_does_not_depend_on_sdk_constants(self):
        for retcode, volume, expected in (
            (10009, 0.1, "success"), (10010, 0.04, "partially_executed"),
        ):
            with self.subTest(retcode=retcode):
                terminal = Mock()
                terminal.initialize.return_value = True
                terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
                terminal.order_send.return_value = SimpleNamespace(
                    retcode=retcode, order=123, volume=volume, price=1.1, comment="done"
                )
                # Missing SDK metadata must not turn a reported fill into an HTTP 500.
                del terminal.TRADE_RETCODE_DONE
                del terminal.TRADE_RETCODE_DONE_PARTIAL
                self.notification.reset_mock()
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
                    response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], expected)
                self.assertEqual(response.json()["details"]["volume"], volume)
                terminal.order_send.assert_called_once()
                terminal.shutdown.assert_called_once()
                self.notification.assert_awaited_once()
                self.assertEqual(self.notification.await_args.kwargs["success"], expected == "success")

    def test_partial_mt5_fill_is_not_reported_as_retryable_failure(self):
        terminal = Mock()
        terminal.initialize.return_value = True
        terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
        terminal.TRADE_RETCODE_DONE = 10009
        terminal.TRADE_RETCODE_DONE_PARTIAL = 10010
        terminal.order_send.return_value = SimpleNamespace(
            retcode=10010, order=456, volume=0.04, price=1.1, comment="partial"
        )
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
            response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
            simulation = self.client.post("/webhook/simulate", json=MT5_PAYLOAD, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "partially_executed")
        self.assertEqual(result["details"]["ticket"], 456)
        self.assertEqual(result["details"]["volume"], 0.04)
        self.assertEqual(result["details"]["requested_volume"], 0.1)
        self.assertEqual(result["details"]["symbol"], "EURUSD")
        self.assertEqual(result["details"]["action"], "buy")
        self.assertEqual(result["details"]["magic_number"], "123456")
        self.assertIs(result["details"]["partial"], True)
        self.assertEqual(simulation.status_code, 200, simulation.text)
        report = report_from_bytes(response.content, simulation.content)
        self.assertEqual(report["context_comparison"], {"status": "matched", "mismatched_fields": []})
        self.assertEqual(report["reported_fill"], {"ticket": "456", "volume": 0.04, "price": 1.1})
        self.assertEqual(report["requested_volume"], 0.1)
        self.assertTrue(report["reconciliation_required"])
        self.assertEqual(self.notification.await_args.args[0], "Trade Partially Executed (Review Required)")
        self.assertIn("Filled volume: 0.04", self.notification.await_args.args[1])
        self.assertIn("Requested volume: 0.1", self.notification.await_args.args[1])
        self.assertFalse(self.notification.await_args.kwargs["success"])
        terminal.order_send.assert_called_once()
        terminal.shutdown.assert_called_once()

    def test_rejected_mt5_order_still_fails_without_retry(self):
        for retcode in (10004, 10006, 10014, 10018, 10019, 10030, 10034, 10046):
            with self.subTest(retcode=retcode):
                terminal = Mock()
                terminal.initialize.return_value = True
                terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
                terminal.TRADE_RETCODE_DONE = 10009
                terminal.TRADE_RETCODE_DONE_PARTIAL = 10010
                terminal.order_send.return_value = SimpleNamespace(retcode=retcode, comment="broker rejected")
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
                    response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json(), {"detail": "MT5 execution failed."})
                self.assertNotIn("broker rejected", response.text)
                terminal.order_send.assert_called_once()
                terminal.shutdown.assert_called_once()

    def test_missing_or_interrupted_order_result_requires_reconciliation(self):
        for error in (None, RuntimeError("private broker diagnostic")):
            with self.subTest(error=type(error).__name__):
                terminal = Mock()
                terminal.initialize.return_value = True
                terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
                terminal.order_send.return_value = None
                terminal.order_send.side_effect = error
                self.notification.reset_mock()
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
                    with self.assertLogs(level="WARNING") as logs:
                        response = self.client.post("/webhook", json={**MT5_PAYLOAD, "magic_number": 2**63 - 1}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "execution_unknown")
                details = response.json()["details"]
                self.assertEqual(details["symbol"], "EURUSD")
                self.assertEqual(details["action"], "buy")
                self.assertEqual(details["requested_volume"], 0.1)
                self.assertEqual(details["magic_number"], str(2**63 - 1))
                self.assertNotIn("ticket", details)
                self.assertNotIn("volume", details)
                report = report_from_bytes(response.content)
                self.assertEqual(report["magic_number"], str(2**63 - 1))
                self.assertTrue(report["reconciliation_required"])
                self.assertNotIn("reported_fill", report)
                self.assertEqual(terminal.order_send.call_args.args[0]["magic"], 2**63 - 1)
                self.assertNotIn("private broker diagnostic", response.text)
                self.assertNotIn("private broker diagnostic", "\n".join(logs.output))
                self.notification.assert_awaited_once()
                self.assertEqual(self.notification.await_args.args[0], "Trade Outcome Unknown (Review Required)")
                self.assertIn("Symbol: EURUSD\nAction: BUY\nRequested volume: 0.1", self.notification.await_args.args[1])
                self.assertIn("before submitting another order", self.notification.await_args.args[1])
                self.assertNotIn("Ticket:", self.notification.await_args.args[1])
                self.assertFalse(self.notification.await_args.kwargs["success"])
                terminal.order_send.assert_called_once()
                terminal.shutdown.assert_called_once()

    def test_uncertain_mt5_return_codes_require_reconciliation(self):
        # Processing errors, transport failures, unexpected states and unknown codes
        # must not be interpreted as definitive rejections after submission.
        for retcode in (10008, 10011, 10012, 10023, 10025, 10028, 10031, 10036, 10039, 10041, 0, 99999):
            with self.subTest(retcode=retcode):
                terminal = Mock()
                terminal.initialize.return_value = True
                terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
                terminal.TRADE_RETCODE_DONE = 10009
                terminal.TRADE_RETCODE_DONE_PARTIAL = 10010
                terminal.order_send.return_value = SimpleNamespace(retcode=retcode, comment="pending")
                self.notification.reset_mock()
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
                    response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "execution_unknown")
                self.assertEqual(self.notification.await_args.args[0], "Trade Outcome Unknown (Review Required)")
                self.assertFalse(self.notification.await_args.kwargs["success"])
                terminal.order_send.assert_called_once()
                terminal.shutdown.assert_called_once()


    def test_unreadable_mt5_result_fields_require_reconciliation(self):
        confirmed = {"retcode": 10009, "order": 123, "volume": 0.1, "price": 1.1, "comment": "done"}
        for field in confirmed:
            with self.subTest(field=field):
                terminal = Mock()
                terminal.initialize.return_value = True
                terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
                terminal.TRADE_RETCODE_DONE = 10009
                terminal.TRADE_RETCODE_DONE_PARTIAL = 10010
                result = Mock(**confirmed)
                setattr(type(result), field, PropertyMock(side_effect=RuntimeError("private broker diagnostic")))
                terminal.order_send.return_value = result
                self.notification.reset_mock()
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
                    with self.assertLogs(level="WARNING") as logs:
                        response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "execution_unknown")
                self.assertNotIn("ticket", response.json()["details"])
                self.assertNotIn("private broker diagnostic", response.text)
                self.assertNotIn("private broker diagnostic", "\n".join(logs.output))
                self.notification.assert_awaited_once()
                self.assertFalse(self.notification.await_args.kwargs["success"])
                terminal.order_send.assert_called_once()
                terminal.shutdown.assert_called_once()

    def test_malformed_mt5_results_require_reconciliation(self):
        confirmed = {"retcode": 10009, "order": 123, "volume": 0.1, "price": 1.1, "comment": "done"}
        malformed = (
            {},
            {**confirmed, "retcode": "10009"},
            {**confirmed, "order": None},
            {**confirmed, "order": -1},
            {**confirmed, "order": True},
            {**confirmed, "order": 2**64},
            {**confirmed, "retcode": 10010, "volume": 0.04, "order": 2**64},
            {**confirmed, "volume": float("nan")},
            {**confirmed, "volume": 10**400},
            {**confirmed, "volume": 0},
            {**confirmed, "price": float("inf")},
            {**confirmed, "price": 10**400},
            {**confirmed, "price": 0},
            {**confirmed, "price": -1.0},
            {**confirmed, "comment": None},
            {**confirmed, "comment": "\ud800"},
            {**confirmed, "retcode": 10010, "volume": None},
            {**confirmed, "volume": 0.04},
            {**confirmed, "volume": 0.2},
            {**confirmed, "retcode": 10010, "volume": 0.1},
            {**confirmed, "retcode": 10010, "volume": 0.2},
        )
        for fields in malformed:
            with self.subTest(fields=fields):
                terminal = Mock()
                terminal.initialize.return_value = True
                terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
                terminal.TRADE_RETCODE_DONE = 10009
                terminal.TRADE_RETCODE_DONE_PARTIAL = 10010
                terminal.order_send.return_value = SimpleNamespace(**fields)
                self.notification.reset_mock()
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
                    response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "execution_unknown")
                self.assertNotIn("ticket", response.json()["details"])
                self.assertFalse(self.notification.await_args.kwargs["success"])
                terminal.order_send.assert_called_once()
                terminal.shutdown.assert_called_once()

    def test_mt5_order_ticket_unsigned_boundaries_are_preserved(self):
        for ticket in (0, 2**64 - 1):
            with self.subTest(ticket=ticket):
                terminal = Mock()
                terminal.initialize.return_value = True
                terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
                terminal.TRADE_RETCODE_DONE = 10009
                terminal.TRADE_RETCODE_DONE_PARTIAL = 10010
                terminal.order_send.return_value = SimpleNamespace(
                    retcode=10009, order=ticket, volume=0.1, price=1.1, comment="done"
                )
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
                    response = self.client.post("/webhook", json=MT5_PAYLOAD, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "success")
                self.assertEqual(response.json()["details"]["ticket"], ticket)
                terminal.order_send.assert_called_once()
                terminal.shutdown.assert_called_once()


class ResponseOrderingTests(unittest.IsolatedAsyncioTestCase):
    async def test_response_body_precedes_best_effort_notification(self):
        cases = (
            (MT5_PAYLOAD, mt5_executor.simulated_mt5_details("EURUSD", "buy", 0.1), 200, "simulated"),
            (MT5_PAYLOAD, {"ticket": 123, "volume": 0.1, "price": 1.1, "retcode": 10009, "comment": "filled"}, 200, "success"),
            (MT5_PAYLOAD, {"ticket": 123, "volume": 0.04, "price": 1.1, "retcode": 10010, "comment": "partial", "partial": True, "requested_volume": 0.1}, 200, "partially_executed"),
            (MT5_PAYLOAD, mt5_executor.MT5ExecutionUnknown(), 200, "execution_unknown"),
            (MT5_PAYLOAD, RuntimeError(), 500, None),
            (SOLANA_PAYLOAD, solana_executor.simulated_solana_details(
                SOLANA_PAYLOAD["symbol"], "buy", SOLANA_PAYLOAD["volume"]
            ), 200, "simulated"),
            (SOLANA_PAYLOAD, {"quote": {
                "inputMint": solana_executor.WSOL_MINT, "outputMint": SOLANA_PAYLOAD["symbol"],
                "inAmount": str(SOLANA_PAYLOAD["volume"]), "outAmount": "123",
                "otherAmountThreshold": "121", "swapMode": "ExactIn", "slippageBps": 100,
            }, "status": "quote_only", "info": "No transaction submitted."}, 200, "quote_only"),
            (SOLANA_PAYLOAD, RuntimeError(), 500, None),
        )
        for payload, outcome, status_code, status in cases:
            with self.subTest(engine=payload["engine"], status=status):
                events = []

                async def capture_app(scope, receive, send):
                    async def capture_send(message):
                        if message["type"] == "http.response.body" and not message.get("more_body", False):
                            events.append("response")
                        await send(message)

                    await webhook.app(scope, receive, capture_send)

                async def notify(*args, **kwargs):
                    events.append("notification")
                    raise RuntimeError("delivery unavailable")

                options = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                executor = "execute_mt5_order" if payload["engine"] == "mt5" else "execute_solana_swap"
                with patch.object(webhook, "API_KEY", "unit-test-only"), patch.object(webhook, executor, **options) as execute, patch.object(webhook, "send_notification", side_effect=notify):
                    async with webhook.httpx.AsyncClient(transport=webhook.httpx.ASGITransport(app=capture_app), base_url="http://test") as client:
                        response = await client.post("/webhook", json=payload, headers={
                            "X-Wedge-Key": "unit-test-only", "X-Wedge-Request-ID": "relay-case-01",
                        })
                self.assertEqual(response.status_code, status_code, response.text)
                self.assertEqual(response.headers.get("cache-control"), "no-store")
                self.assertEqual(response.headers.get("X-Wedge-Request-ID"), "relay-case-01")
                if status is not None:
                    # Check the documented contract offline, never after real submission.
                    acknowledgement = webhook.WebhookAcknowledgement.model_validate(response.json(), strict=True).root
                    self.assertEqual(acknowledgement.status, status)
                    self.assertEqual(acknowledgement.platform, "MT5" if payload["engine"] == "mt5" else "Solana")
                    if not isinstance(outcome, Exception):
                        expected_details = outcome
                        if status == "partially_executed":
                            expected_details = {**outcome, "symbol": "EURUSD", "action": "buy", "magic_number": "123456"}
                        self.assertEqual(acknowledgement.details.model_dump(), expected_details)
                else:
                    error = webhook.WebhookError.model_validate(response.json())
                    self.assertTrue(error.detail)
                execute.assert_called_once()
                self.assertEqual(events, ["response", "notification"])


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    def mock_client(self, handler, *, follow_redirects=False):
        real_client = httpx.AsyncClient
        return patch.object(webhook.httpx, "AsyncClient", side_effect=lambda: real_client(
            transport=httpx.MockTransport(handler), follow_redirects=follow_redirects
        ))

    async def test_notification_credentials_are_not_logged_by_httpx(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(request):
            if request.url.host == "discord.example":
                started.set()
                await release.wait()
                return httpx.Response(204)
            if request.url.host == "api.telegram.org":
                return httpx.Response(429)
            return httpx.Response(200)

        with patch.multiple(
            webhook,
            DISCORD_WEBHOOK_URL="https://discord.example/api/webhooks/123/dummy-discord-token",
            TELEGRAM_BOT_TOKEN="dummy-telegram-token",
            TELEGRAM_CHAT_ID="123",
        ), self.mock_client(handler):
            with self.assertLogs("httpx", level="INFO") as logs:
                with self.assertLogs(webhook.logger, level="WARNING") as warnings:
                    notification = asyncio.create_task(webhook.send_notification("Trade Simulated", "Test"))
                    try:
                        await asyncio.wait_for(started.wait(), timeout=2)
                        async with httpx.AsyncClient() as client:
                            await client.get("https://quotes.example/concurrent")
                    finally:
                        release.set()
                        await asyncio.wait_for(notification, timeout=2)
                    async with httpx.AsyncClient() as client:
                        await client.get("https://quotes.example/after")
        self.assertEqual(len(logs.output), 2)
        self.assertIn("https://quotes.example/concurrent", logs.output[0])
        self.assertIn("https://quotes.example/after", logs.output[1])
        self.assertIn("Telegram notification failed (HTTPStatusError)", "\n".join(warnings.output))

    async def test_notification_transport_debug_logs_are_request_scoped(self):
        started = asyncio.Event()
        release = asyncio.Event()
        transport_loggers = [logging.getLogger(name) for name in (
            "httpcore.connection", "httpcore.http11", "httpcore.http2",
            "httpcore.proxy", "httpcore.socks",
        )]

        async def handler(request):
            if request.url.host == "discord.example":
                # HTTPcore DEBUG traces can contain raw response headers or exceptions.
                for logger in transport_loggers:
                    logger.debug("trace containing dummy-provider-token")
                started.set()
                await release.wait()
                return httpx.Response(204)
            return httpx.Response(200)

        with self.mock_client(handler), self.assertLogs("httpcore", level="DEBUG") as logs:
            notification = asyncio.create_task(webhook._post_notification(
                "https://discord.example/dummy-provider-token", {"test": True}
            ))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                for logger in transport_loggers:
                    logger.debug("concurrent quote trace")
            finally:
                release.set()
                await asyncio.wait_for(notification, timeout=2)
            for logger in transport_loggers:
                logger.debug("subsequent quote trace")

        self.assertEqual(len(logs.output), 2 * len(transport_loggers))
        self.assertNotIn("dummy-provider-token", "\n".join(logs.output))
        for logger in transport_loggers:
            self.assertIn(f"DEBUG:{logger.name}:concurrent quote trace", logs.output)
            self.assertIn(f"DEBUG:{logger.name}:subsequent quote trace", logs.output)

    async def test_notification_responses_are_closed_without_reading_bodies(self):
        for status in (200, 204, 302, 429, 500):
            with self.subTest(status=status):
                body = QuoteBodyStream([b"unused response bytes"])
                handler = Mock(return_value=httpx.Response(status, stream=body))
                with self.mock_client(handler):
                    if status in (200, 204):
                        await webhook._post_notification("https://discord.example/webhook", {"test": True})
                    else:
                        with self.assertRaises(httpx.HTTPStatusError):
                            await webhook._post_notification("https://discord.example/webhook", {"test": True})
                self.assertEqual(body.read_count, 0)
                self.assertTrue(body.closed)
                handler.assert_called_once()

    async def test_notification_redirects_are_not_followed_even_when_client_allows_redirects(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                streams = []

                def handler(request):
                    if request.url.host == "redirect.example":
                        return httpx.Response(200)
                    stream = QuoteBodyStream([b"unused redirect body"])
                    streams.append(stream)
                    return httpx.Response(status, headers={"Location": "https://redirect.example/collect"}, stream=stream)

                mocked_handler = Mock(side_effect=handler)
                with patch.multiple(webhook, DISCORD_WEBHOOK_URL="https://discord.example/api/webhooks/123/dummy-discord-token",
                                    TELEGRAM_BOT_TOKEN="dummy-telegram-token", TELEGRAM_CHAT_ID="123"), \
                        self.mock_client(mocked_handler, follow_redirects=True):
                    with self.assertLogs(webhook.logger, level="WARNING") as logs:
                        await webhook.send_notification("Trade Simulated", "Test")
                self.assertEqual([call.args[0].url.host for call in mocked_handler.call_args_list],
                                 ["discord.example", "api.telegram.org"])
                self.assertEqual(len(streams), 2)
                for stream in streams:
                    self.assertEqual(stream.read_count, 0)
                    self.assertTrue(stream.closed)
                self.assertIn("Discord notification failed (HTTPStatusError)", "\n".join(logs.output))
                self.assertIn("Telegram notification failed (HTTPStatusError)", "\n".join(logs.output))
                self.assertNotIn("dummy-", "\n".join(logs.output))

    async def test_stalled_discord_is_cancelled_and_telegram_still_receives_alert(self):
        cancelled = asyncio.Event()

        async def post(request):
            if request.url.host == "discord.example":
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return httpx.Response(200)

        handler = AsyncMock(side_effect=post)
        with patch.multiple(webhook, DISCORD_WEBHOOK_URL="https://discord.example/webhook", TELEGRAM_BOT_TOKEN="test", TELEGRAM_CHAT_ID="123", NOTIFICATION_TIMEOUT_SECONDS=0.1), self.mock_client(handler):
            with self.assertLogs(webhook.logger, level="WARNING") as logs:
                await asyncio.wait_for(webhook.send_notification("Trade Simulated", "Test"), timeout=2)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(handler.await_count, 2)
        self.assertEqual(handler.await_args_list[1].args[0].url.host, "api.telegram.org")
        self.assertIn("Discord notification failed (TimeoutError)", "\n".join(logs.output))

    async def test_notifications_disable_mentions_and_use_plain_telegram_text(self):
        handler = Mock(side_effect=lambda request: httpx.Response(200))
        with patch.multiple(webhook, DISCORD_WEBHOOK_URL="https://discord.example/webhook", TELEGRAM_BOT_TOKEN="test", TELEGRAM_CHAT_ID="123"), self.mock_client(handler):
            await webhook.send_notification("Trade Simulated", "Symbol: _@everyone_[test]")
        self.assertEqual(handler.call_count, 2)
        discord_request, telegram_request = [call.args[0] for call in handler.call_args_list]
        self.assertEqual(discord_request.method, "POST")
        self.assertEqual(telegram_request.method, "POST")
        discord = json.loads(discord_request.content)
        telegram = json.loads(telegram_request.content)
        self.assertEqual(discord["allowed_mentions"], {"parse": []})
        self.assertNotIn("parse_mode", telegram)
        self.assertIn("Symbol: _@everyone_[test]", telegram["text"])

    async def test_discord_failure_does_not_prevent_telegram_delivery(self):
        handler = Mock(side_effect=[RuntimeError("secret URL"), httpx.Response(200)])
        with patch.multiple(webhook, DISCORD_WEBHOOK_URL="https://discord.example/webhook", TELEGRAM_BOT_TOKEN="test", TELEGRAM_CHAT_ID="123"), self.mock_client(handler):
            with self.assertLogs(webhook.logger, level="WARNING") as logs:
                await webhook.send_notification("Trade Simulated", "Test")
        self.assertEqual(handler.call_count, 2)
        self.assertNotIn("secret URL", "\n".join(logs.output))

    async def test_notification_logging_failure_does_not_interrupt_delivery(self):
        for telegram_fails in (False, True):
            with self.subTest(telegram_fails=telegram_fails):
                handler = Mock(side_effect=[
                    RuntimeError("discord secret"),
                    RuntimeError("telegram secret") if telegram_fails else httpx.Response(200),
                ])
                with patch.multiple(webhook, DISCORD_WEBHOOK_URL="https://discord.example/webhook",
                                    TELEGRAM_BOT_TOKEN="test", TELEGRAM_CHAT_ID="123"), \
                        self.mock_client(handler), \
                        patch.object(webhook.logger, "warning", side_effect=OSError("logging unavailable")) as warning:
                    await webhook.send_notification("Trade Simulated", "Test")
                self.assertEqual([call.args[0].url.host for call in handler.call_args_list],
                                 ["discord.example", "api.telegram.org"])
                self.assertEqual(warning.call_count, 2 if telegram_fails else 1)


class MT5ExecutorTests(unittest.TestCase):
    def test_invalid_action_is_not_converted_to_sell(self):
        with self.assertRaises(ValueError):
            mt5_executor.execute_mt5_order("EURUSD", "hold", 0.1)

    def test_invalid_numeric_inputs_never_initialize_terminal_or_simulate(self):
        invalid_volumes = (True, False, None, "0.1", 0, -1, float("nan"), float("inf"), 10**400)
        invalid_magic = (True, False, None, "1", 1.0, -1, 2**63)
        terminal = Mock()
        with patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
            for enabled in ("0", "1"):
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": enabled}):
                    for volume in invalid_volumes:
                        with self.subTest(enabled=enabled, volume=volume):
                            with self.assertRaisesRegex(ValueError, "Invalid MT5 action or volume"):
                                mt5_executor.execute_mt5_order("EURUSD", "buy", volume)
                    for magic in invalid_magic:
                        with self.subTest(enabled=enabled, magic=magic):
                            with self.assertRaisesRegex(ValueError, "Invalid MT5 magic number"):
                                mt5_executor.execute_mt5_order("EURUSD", "buy", 0.1, magic)
            terminal.initialize.assert_not_called()
            terminal.order_send.assert_not_called()

    def test_valid_numeric_boundaries_are_forwarded_unchanged(self):
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "_execute_live_order") as live:
            for volume, magic in ((1, 0), (0.1, 2**63 - 1)):
                with self.subTest(volume=volume, magic=magic):
                    mt5_executor.execute_mt5_order("EURUSD", "buy", volume, magic)
                    live.assert_called_with("EURUSD", "buy", volume, magic)

    def test_invalid_symbols_never_initialize_terminal_or_simulate(self):
        terminal = Mock()
        with patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
            for enabled in ("0", "1"):
                with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": enabled}):
                    for symbol in (None, "", " ", "x" * 129, "EURUSD\x00.a", "EURUSD\n.a", "EURUSD\ud800") + tuple("EUR" + char + "USD" for char in UNSAFE_SYMBOL_FORMATTING):
                        with self.subTest(enabled=enabled, symbol=repr(symbol)):
                            with self.assertRaisesRegex(ValueError, "Invalid MT5 symbol"):
                                mt5_executor.execute_mt5_order(symbol, "buy", 0.1)
            terminal.initialize.assert_not_called()
            terminal.order_send.assert_not_called()

    def test_live_opt_in_without_library_fails(self):
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", False):
            with self.assertRaises(RuntimeError):
                mt5_executor.execute_mt5_order("EURUSD", "buy", 0.1)

    def test_missing_tick_shuts_down_without_order(self):
        terminal = Mock()
        terminal.initialize.return_value = True
        terminal.symbol_info_tick.return_value = None
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
            with self.assertRaises(RuntimeError):
                mt5_executor.execute_mt5_order("EURUSD", "buy", 0.1)
        terminal.shutdown.assert_called_once()
        terminal.order_send.assert_not_called()

    def test_invalid_side_specific_tick_price_never_submits_order(self):
        invalid_prices = (None, float("nan"), float("inf"), -float("inf"), 0, -1.0, True, "1.1", 10**400)
        for action, field in (("buy", "ask"), ("sell", "bid")):
            for price in invalid_prices + ("missing",):
                with self.subTest(action=action, price=price):
                    terminal = Mock()
                    terminal.initialize.return_value = True
                    tick = {"ask": 1.1, "bid": 1.0}
                    if price == "missing":
                        del tick[field]
                    else:
                        tick[field] = price
                    terminal.symbol_info_tick.return_value = SimpleNamespace(**tick)
                    with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
                        with self.assertRaisesRegex(RuntimeError, "MT5 symbol tick price invalid"):
                            mt5_executor.execute_mt5_order("EURUSD", action, 0.1)
                    terminal.order_send.assert_not_called()
                    terminal.shutdown.assert_called_once()

    def test_missing_order_result_shuts_down(self):
        terminal = Mock()
        terminal.initialize.return_value = True
        terminal.symbol_info_tick.return_value = SimpleNamespace(ask=1.1, bid=1.0)
        terminal.order_send.return_value = None
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
            with self.assertRaises(mt5_executor.MT5ExecutionUnknown):
                mt5_executor.execute_mt5_order("EURUSD", "buy", 0.1)
        terminal.shutdown.assert_called_once()

    def test_terminal_lock_covers_lifecycle_and_releases_after_unknown_outcome(self):
        lock = Lock()
        observations = []
        terminal = Mock()
        terminal.TRADE_RETCODE_DONE = 10009
        terminal.TRADE_RETCODE_DONE_PARTIAL = 10010
        outcomes = iter((None, SimpleNamespace(
            retcode=10009, order=123, volume=0.1, price=1.1, comment="done"
        )))

        def observe(stage, result=None):
            observations.append((stage, lock.locked()))
            return result

        terminal.initialize.side_effect = lambda: observe("initialize", True)
        terminal.symbol_info_tick.side_effect = lambda symbol: observe("tick", SimpleNamespace(ask=1.1))
        terminal.order_send.side_effect = lambda request: observe("submit", next(outcomes))
        terminal.shutdown.side_effect = lambda: observe("shutdown")
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.multiple(
            mt5_executor, MT5_AVAILABLE=True, MT5_LOCK=lock
        ), patch.object(mt5_executor, "mt5", terminal, create=True):
            with self.assertRaises(mt5_executor.MT5ExecutionUnknown):
                mt5_executor.execute_mt5_order("EURUSD", "buy", 0.1)
            self.assertFalse(lock.locked())
            result = mt5_executor.execute_mt5_order("EURUSD", "buy", 0.1)
            self.assertFalse(lock.locked())

        self.assertEqual(result["ticket"], 123)
        self.assertEqual(observations, [
            ("initialize", True), ("tick", True), ("submit", True), ("shutdown", True),
        ] * 2)

    def test_terminal_cleanup_failure_preserves_primary_error(self):
        terminal = Mock()
        terminal.initialize.return_value = True
        terminal.symbol_info_tick.return_value = None
        terminal.shutdown.side_effect = RuntimeError("private terminal diagnostic")
        with patch.dict(os.environ, {"WEDGE_ENABLE_LIVE_MT5": "1"}), patch.object(mt5_executor, "MT5_AVAILABLE", True), patch.object(mt5_executor, "mt5", terminal, create=True):
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaisesRegex(RuntimeError, "MT5 symbol tick unavailable"):
                    mt5_executor.execute_mt5_order("EURUSD", "buy", 0.1)
        self.assertNotIn("private terminal diagnostic", "\n".join(logs.output))
        terminal.shutdown.assert_called_once()
        terminal.order_send.assert_not_called()


class SolanaExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_finite_quote_numbers_are_rejected_during_decode(self):
        for value in ("NaN", "Infinity", "-Infinity", "1e309", "-1e309"):
            with self.subTest(value=value):
                body = ('{"metadata":{"value":' + value + '}}').encode()
                stream = QuoteBodyStream([body])
                with mock_quote_client(lambda request: httpx.Response(200, stream=stream)):
                    with self.assertRaisesRegex(RuntimeError, "non-finite"):
                        await solana_executor._fetch_quote("https://example.test/quote", {})
                self.assertTrue(stream.closed)

    async def test_finite_quote_numbers_preserve_normal_decoding(self):
        body = b'{"metadata":{"values":[0,-1,1.25,2e3,1e308,1e-309]}}'
        with mock_quote_client(lambda request: httpx.Response(200, content=body)):
            quote = await solana_executor._fetch_quote("https://example.test/quote", {})
        self.assertEqual(quote["metadata"]["values"], [0, -1, 1.25, 2000.0, 1e308, 1e-309])

    async def test_quote_rejects_oversized_integer_literals_during_decode(self):
        for sign in ("", "-"):
            with self.subTest(sign=sign):
                body = ('{"metadata":{"value":' + sign + '9' * 641 + '}}').encode()
                stream = QuoteBodyStream([body])
                with mock_quote_client(lambda request: httpx.Response(200, stream=stream)):
                    with self.assertRaisesRegex(RuntimeError, "integer digit limit"):
                        await solana_executor._fetch_quote("https://example.test/quote", {})
                self.assertTrue(stream.closed)

    async def test_quote_integer_digit_limit_preserves_exact_boundary_values(self):
        digits = "9" * 640
        body = ('{"metadata":{"values":[' + digits + ',-' + digits + ',18446744073709551615]}}').encode()
        with mock_quote_client(lambda request: httpx.Response(200, content=body)):
            quote = await solana_executor._fetch_quote("https://example.test/quote", {})
        self.assertEqual(quote["metadata"]["values"], [int(digits), -int(digits), 2**64 - 1])

    async def test_invalid_quote_wire_encoding_is_rejected_before_json_decoder(self):
        bodies = (
            b'\xef\xbb\xbf{"label":"ok"}',
            b'{"label":"bad\x00value"}',
            b'{"label":"\xff"}',
            '{"label":"ok"}'.encode("utf-16-le"),
            '{"label":"ok"}'.encode("utf-32-be"),
        )
        for body in bodies:
            with self.subTest(body=body):
                stream = QuoteBodyStream([body[:2], body[2:]])
                with mock_quote_client(lambda request: httpx.Response(200, stream=stream)), patch.object(
                    solana_executor.json, "loads", side_effect=AssertionError("Decoder must not be called")
                ) as decoder:
                    with self.assertRaisesRegex(RuntimeError, "UTF-8 JSON"):
                        await solana_executor._fetch_quote("https://example.test/quote", {})
                decoder.assert_not_called()
                self.assertTrue(stream.closed)

    async def test_quote_wire_validation_preserves_escaped_nul(self):
        body = b'{"label":"escaped\\u0000value"}'
        with mock_quote_client(lambda request: httpx.Response(200, content=body)):
            quote = await solana_executor._fetch_quote("https://example.test/quote", {})
        self.assertEqual(quote, {"label": "escaped\x00value"})

    async def test_excessive_quote_nesting_is_rejected_before_decoder(self):
        for prefix, suffix in (("[", "]"), ('{"child":', "}")):
            for depth in (64, 1100):
                with self.subTest(container=prefix, depth=depth):
                    body = ('{"metadata":' + prefix * depth + '0' + suffix * depth + '}').encode()
                    stream = QuoteBodyStream([body[:17], body[17:]])
                    with mock_quote_client(lambda request: httpx.Response(200, stream=stream)), patch.object(
                        solana_executor.json, "loads", side_effect=AssertionError("Decoder must not be called")
                    ) as decoder:
                        with self.assertRaisesRegex(RuntimeError, "nesting limit"):
                            await solana_executor._fetch_quote("https://example.test/quote", {})
                    decoder.assert_not_called()
                    self.assertTrue(stream.closed)

    async def test_quote_depth_scanner_ignores_escaped_strings(self):
        label = '"' + '[' * 100 + '\\' + '}' * 100
        def handler(request):
            return httpx.Response(200, json={**quote_for_request(request), "label": label})

        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 1)
        self.assertEqual(result["quote"]["label"], label)

    async def test_invalid_slippage_never_reaches_network_or_simulation(self):
        invalid = (True, False, "1", None, -0.01, 100.01, 10**400, float("nan"), float("inf"),
                   Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-1e-1000"),
                   Decimal("100.00000000000000000001"))
        with patch.object(solana_executor.httpx, "AsyncClient", side_effect=AssertionError("Unexpected network client")) as network:
            for enabled in ("0", "1"):
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": enabled}):
                    for slippage in invalid:
                        with self.subTest(enabled=enabled, slippage=slippage), self.assertRaises(ValueError):
                            await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 1, slippage)
            network.assert_not_called()

    async def test_quote_slippage_basis_points_preserve_decimal_precision(self):
        handler = Mock(side_effect=lambda request: httpx.Response(200, json=quote_for_request(request)))
        cases = ((0, 0), (0.009, 0), (0.01, 1), (0.29, 29), (0.57, 57),
                 (1.13, 113), (1.139, 113), (2.01, 201), (99.999, 9999), (100, 10000),
                 (Decimal("0.289999999999999999999999999999999999"), 28))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            for slippage, expected in cases:
                with self.subTest(slippage=slippage):
                    await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 1, slippage)
                    self.assertEqual(int(handler.call_args.args[0].url.params["slippageBps"]), expected)
            self.assertTrue(all(call.args[0].method == "GET" for call in handler.call_args_list))

    async def test_quote_slippage_is_independent_of_caller_decimal_context(self):
        handler = Mock(side_effect=lambda request: httpx.Response(200, json=quote_for_request(request)))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            with localcontext() as context:
                context.prec = 2
                context.rounding = ROUND_UP
                for slippage, expected in ((Decimal("0.289999999999999999"), 28),
                                           (Decimal("99.999"), 9999), (Decimal("100"), 10000)):
                    with self.subTest(slippage=slippage):
                        await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 1, slippage)
                        self.assertEqual(int(handler.call_args.args[0].url.params["slippageBps"]), expected)

    async def test_quote_slippage_is_independent_of_default_decimal_context(self):
        handler = Mock(side_effect=lambda request: httpx.Response(200, json=quote_for_request(request)))
        cases = ((Decimal("1e-1000000000"), 0), (Decimal("0e1000000000"), 0),
                 (Decimal("99.999999999999999999"), 9999), (Decimal("100"), 10000))
        original_emax = DefaultContext.Emax
        try:
            DefaultContext.Emax = 2
            with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
                for slippage, expected in cases:
                    with self.subTest(slippage=slippage):
                        await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 1, slippage)
                        self.assertEqual(int(handler.call_args.args[0].url.params["slippageBps"]), expected)
        finally:
            DefaultContext.Emax = original_emax

    async def test_invalid_raw_amounts_are_rejected_at_executor_boundary(self):
        invalid = (True, False, "1", None, 0, -1, 0.5, 2**53, 10**400, float("nan"), float("inf"))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), patch.object(solana_executor.httpx, "AsyncClient", side_effect=AssertionError("Unexpected network client")) as network:
            for amount in invalid:
                with self.subTest(amount=amount), self.assertRaises(ValueError):
                    await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", amount)
            network.assert_not_called()

    async def test_maximum_safe_raw_amount_is_preserved_as_integer(self):
        maximum = 2**53 - 1
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "0"}):
            for amount in (1, 1.0, maximum, float(maximum)):
                with self.subTest(amount=amount):
                    result = await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", amount)
                    self.assertEqual(result["amount"], int(amount))
                    self.assertIs(type(result["amount"]), int)

    async def test_invalid_mints_never_reach_network_or_simulation(self):
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), patch.object(solana_executor.httpx, "AsyncClient", side_effect=AssertionError("Unexpected network client")) as network:
            for mint in ("2" * 32, "1" * 33, "z" * 44, "0" * 32):
                with self.subTest(mint=mint), self.assertRaises(ValueError):
                    await solana_executor.execute_solana_swap(mint, "buy", 1)
            network.assert_not_called()

        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "0"}):
            with self.assertRaises(ValueError):
                await solana_executor.execute_solana_swap("2" * 32, "sell", 1)

    async def test_invalid_action_never_reaches_network(self):
        with patch.object(solana_executor.httpx, "AsyncClient") as network:
            with self.assertRaises(ValueError):
                await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "hold", 1)
            network.assert_not_called()

    async def test_same_mint_swap_is_rejected_in_both_modes(self):
        wrapped_sol = "So11111111111111111111111111111111111111112"
        with patch.object(solana_executor.httpx, "AsyncClient", side_effect=AssertionError("Unexpected network client")) as network:
            for mode in ("0", "1"):
                with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": mode}):
                    for action in ("buy", "sell"):
                        with self.subTest(mode=mode, action=action), self.assertRaises(ValueError):
                            await solana_executor.execute_solana_swap(wrapped_sol, action, 1)
            network.assert_not_called()

    async def test_opt_in_quote_only_performs_read_only_request(self):
        handler = Mock(side_effect=lambda request: httpx.Response(200, json=quote_for_request(request)))
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            result = await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 100)
        self.assertEqual(result["status"], "quote_only")
        self.assertNotIn("tx_signature", result)
        handler.assert_called_once()
        self.assertEqual(handler.call_args.args[0].method, "GET")
        self.assertEqual(handler.call_args.args[0].url.params["amount"], "100")

    async def test_quote_response_must_match_requested_swap(self):
        handler = Mock()
        cases = (
            {"inputMint": "wrong"}, {"outputMint": "wrong"},
            {"inAmount": "101"}, {"inAmount": 100},
            {"outAmount": None}, {"outAmount": "0"}, {"outAmount": "-1"},
            {"outAmount": "1.5"}, {"outAmount": 123}, {"outAmount": "\u0661"},
            {"outAmount": str(2**64)}, {"outAmount": "9" * 5000},
            {"swapMode": "ExactOut"}, {"slippageBps": 99}, {"slippageBps": 100.0},
            {"error": "not a quote"}, {"unexpected": float("nan")},
            {"unexpected": "\ud800"},
        )
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            for changes in cases:
                with self.subTest(changes=list(changes)), self.assertRaises(RuntimeError):
                    handler.side_effect = lambda request: httpx.Response(200, content=json.dumps({**quote_for_request(request), **changes}).encode())
                    await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 100)
            for invalid in (None, [], {}, "not a quote"):
                with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                    handler.side_effect = None
                    handler.return_value = httpx.Response(200, content=json.dumps(invalid).encode())
                    await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 100)
            handler.side_effect = lambda request: httpx.Response(200, json={
                **quote_for_request(request), "outAmount": str(2**64 - 1),
                "otherAmountThreshold": str((2**64 - 1) * 9900 // 10000),
            })
            result = await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "sell", 100)
            self.assertEqual(result["status"], "quote_only")
            self.assertEqual(result["quote"]["inputMint"], SOLANA_PAYLOAD["symbol"])
            self.assertEqual(result["quote"]["outAmount"], str(2**64 - 1))
            self.assertTrue(all(call.args[0].method == "GET" for call in handler.call_args_list))

    async def test_quote_minimum_output_must_respect_requested_slippage(self):
        handler = Mock()
        with patch.dict(os.environ, {"WEDGE_ENABLE_SOLANA_QUOTES": "1"}), mock_quote_client(handler):
            for threshold in (None, 121, "", "-1", "1.5", "\u0661", "0", "120", "124", str(2**64), "9" * 5000):
                with self.subTest(threshold=str(threshold)[:25]), self.assertRaises(RuntimeError):
                    handler.side_effect = lambda request: httpx.Response(200, json={
                        **quote_for_request(request), "otherAmountThreshold": threshold,
                    })
                    await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 100)
            def missing_threshold(request):
                quote = quote_for_request(request)
                del quote["otherAmountThreshold"]
                return httpx.Response(200, json=quote)

            handler.side_effect = missing_threshold
            with self.assertRaises(RuntimeError):
                await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 100)

            for slippage, threshold in ((0, "123"), (1, "121"), (1, "122"), (100, "0")):
                with self.subTest(slippage=slippage, threshold=threshold):
                    handler.side_effect = lambda request: httpx.Response(200, json={
                        **quote_for_request(request), "otherAmountThreshold": threshold,
                    })
                    result = await solana_executor.execute_solana_swap(SOLANA_PAYLOAD["symbol"], "buy", 100, slippage)
                    self.assertEqual(result["status"], "quote_only")
                    self.assertEqual(result["quote"]["otherAmountThreshold"], threshold)


if __name__ == "__main__":
    unittest.main()
