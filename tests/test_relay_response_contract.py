"""Prevent false-green relay checks on ambiguous HTTP acknowledgements."""

import json
import unittest

import httpx

from relay_rehearsal import RehearsalError, _CASES, capture_simulation, inspect_alert, preflight, rehearse


VALIDATION = b'{"status":"valid","engine":"mt5"}'
SIMULATION = (b'{"status":"simulated","platform":"MT5","details":{"mock":true,'
              b'"symbol":"EURUSD","action":"buy","volume":0.1,'
              b'"magic_number":"9223372036854775807","comment":"Simulation only."}}')


class RelayResponseContractTests(unittest.TestCase):
    def test_expectation_free_workflows_reject_invalid_simulated_intent(self):
        for payload, platform, intent in _CASES:
            valid = {**intent, "comment": "Simulation only."}
            invalid = [
                {**valid, "comment": ["private-value"]},
                {**valid, "private-extra": "private-value"},
                {field: value for field, value in valid.items() if field != "comment"},
            ]
            if platform == "MT5":
                invalid.extend({**valid, **change} for change in (
                    {"volume": -0.1}, {"action": "private-value"},
                    {"magic_number": str(2**63)}, {"symbol": " "},
                ))
            else:
                invalid.extend({**valid, **change} for change in (
                    {"amount": 0}, {"amount": 2**53}, {"slippage_bps": 10001},
                    {"input_mint": "private-value"}, {"output_mint": valid["input_mint"]},
                ))
            for details in [valid, *invalid]:
                with self.subTest(platform=platform, valid=details is valid, fields=list(details)):
                    def handler(request):
                        body = ({"status": "valid", "engine": platform.lower()}
                                if request.url.path.endswith("/validate") else
                                {"status": "simulated", "platform": platform, "details": details})
                        return httpx.Response(200, json=body, headers={
                            "X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]})

                    with httpx.Client(base_url="http://127.0.0.1:8000",
                                      transport=httpx.MockTransport(handler)) as client:
                        for workflow in (inspect_alert, capture_simulation):
                            if details is valid:
                                result = workflow(client, "test-key", json.dumps(payload).encode())
                                self.assertEqual(result["status"], "simulated")
                            else:
                                with self.assertRaisesRegex(RehearsalError, "unexpected simulation acknowledgement") as error:
                                    workflow(client, "test-key", json.dumps(payload).encode())
                                self.assertNotIn("private-value", str(error.exception))

    def test_expected_intent_does_not_mask_malformed_acknowledgement(self):
        for payload, platform, intent in _CASES:
            valid = {"status": "simulated", "platform": platform,
                     "details": {**intent, "comment": "Simulation only."}}
            malformed = [
                {**valid, "private-extra": "private-value"},
                {**valid, "details": dict(intent)},
                {**valid, "details": {**intent, "comment": ["private-value"]}},
                {**valid, "details": {**valid["details"], "private-extra": "private-value"}},
            ]
            for ack in [valid, *malformed]:
                with self.subTest(platform=platform, valid=ack is valid):
                    def handler(request):
                        body = ({"status": "valid", "engine": platform.lower()}
                                if request.url.path.endswith("/validate") else ack)
                        return httpx.Response(200, json=body, headers={
                            "X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]})

                    with httpx.Client(base_url="http://127.0.0.1:8000",
                                      transport=httpx.MockTransport(handler)) as client:
                        if ack is valid:
                            result, = rehearse(client, "test-key", [(payload, platform, intent)])
                            self.assertEqual(result["details"], intent)
                        else:
                            with self.assertRaisesRegex(RehearsalError, "unexpected simulation acknowledgement") as error:
                                rehearse(client, "test-key", [(payload, platform, intent)])
                            self.assertNotIn("private-value", str(error.exception))

    def test_capture_rejects_non_string_validation_engine(self):
        def handler(request):
            self.assertEqual(request.url.path, "/webhook/validate")
            return httpx.Response(200, json={"status": "valid", "engine": ["private-value"]},
                                  headers={"X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]})

        with httpx.Client(base_url="http://127.0.0.1:8000",
                          transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(RehearsalError, "unexpected validation acknowledgement") as error:
                capture_simulation(client, "test-key", b"{}")
        self.assertNotIn("private-value", str(error.exception))

    def test_invalid_validation_wire_response_stops_rehearsal(self):
        bodies = (
            b'{"status":"private-value","status":"valid","engine":"mt5"}',
            b'{"status":"valid","status":"valid","engine":"mt5"}',
            VALIDATION.decode().encode("utf-16"),
            bytes.fromhex("efbbbf") + VALIDATION,
            VALIDATION.replace(b'mt5', bytes.fromhex("ff")),
            VALIDATION + bytes([0]),
            b'{"status":"valid","engine":"mt5","extra":' + b'[' * 64 + b'0' + b']' * 64 + b'}',
            b'{"status":"valid","engine":"mt5","extra":' + b'9' * 641 + b'}',
        )
        for body in bodies:
            with self.subTest(body=body[:40]):
                paths = []

                def handler(request):
                    paths.append(request.url.path)
                    return httpx.Response(200, content=body, headers={
                        "X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]})

                with httpx.Client(base_url="http://127.0.0.1:8000",
                                  transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaisesRegex(RehearsalError, "invalid JSON acknowledgement") as error:
                        rehearse(client, "test-key", _CASES[:1])
                self.assertEqual(paths, ["/webhook/validate"])
                self.assertNotIn("private-value", str(error.exception))

    def test_nested_ambiguity_and_nonfinite_values_cannot_pass_simulation(self):
        malformed = (
            SIMULATION.replace(b'"symbol":"EURUSD"', b'"symbol":"private-value","symbol":"EURUSD"'),
            SIMULATION.replace(b'"comment":"Simulation only."', b'"comment":NaN'),
            SIMULATION.replace(b'"comment":"Simulation only."', b'"comment":Infinity'),
            SIMULATION.replace(b'"comment":"Simulation only."', b'"comment":1e9999'),
        )
        for body in malformed:
            with self.subTest(body=body):
                paths = []

                def handler(request):
                    paths.append(request.url.path)
                    return httpx.Response(200, content=VALIDATION if len(paths) == 1 else body,
                                          headers={"X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]})

                with httpx.Client(base_url="http://127.0.0.1:8000",
                                  transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaisesRegex(RehearsalError, "invalid JSON acknowledgement") as error:
                        rehearse(client, "test-key", _CASES[:1])
                self.assertEqual(paths, ["/webhook/validate", "/webhook/simulate"])
                self.assertNotIn("private-value", str(error.exception))

    def test_inspection_rejects_ambiguous_validation_issue(self):
        def handler(request):
            return httpx.Response(422, content=b'{"detail":[{"loc":["body"],"type":"private-value",'
                                  b'"type":"json_invalid","msg":"invalid"}]}', headers={
                                      "X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]})
        with httpx.Client(base_url="http://127.0.0.1:8000",
                          transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(RehearsalError, "invalid JSON acknowledgement"):
                inspect_alert(client, "test-key", b'{')

    def test_valid_acknowledgements_still_pass(self):
        def handler(request):
            return httpx.Response(200, content=VALIDATION if request.url.path.endswith("/validate")
                                  else SIMULATION, headers={
                                      "X-Wedge-Request-ID": request.headers["X-Wedge-Request-ID"]})
        with httpx.Client(base_url="http://127.0.0.1:8000",
                          transport=httpx.MockTransport(handler)) as client:
            result, = rehearse(client, "test-key", _CASES[:1])
        self.assertEqual(result["status"], "simulated")

    def test_preflight_invalid_wire_remains_redacted(self):
        def handler(request):
            return httpx.Response(200, content=b'{"status":"private-value","status":"online"}',
                                  headers={"Cache-Control": "no-store"})
        with httpx.Client(base_url="http://127.0.0.1:8000",
                          transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(RehearsalError, "invalid JSON probe response") as error:
                preflight(client, "test-key")
        self.assertNotIn("private-value", str(error.exception))
