"""Exercise the local relay contract without dispatching a webhook."""

import argparse
import json
import math
import os
import sys
from pathlib import Path
from uuid import uuid4

import httpx

from json_limits import decode_json_wire_text


class RehearsalError(RuntimeError):
    """A redacted, actionable failure in the relay rehearsal."""


_TOKEN = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
_CASES = (
    (
        {"engine": "mt5", "symbol": " EURUSD ", "action": "buy", "volume": 0.1,
         "magic_number": 2**63 - 1},
        "MT5",
        {"mock": True, "symbol": "EURUSD", "action": "buy", "volume": 0.1,
         "magic_number": str(2**63 - 1)},
    ),
    (
        {"engine": "solana", "symbol": _TOKEN, "action": "buy", "volume": 100000000,
         "slippage": 1.139},
        "Solana",
        {"mock": True, "input_mint": "So11111111111111111111111111111111111111112",
         "output_mint": _TOKEN, "amount": 100000000, "slippage_bps": 113},
    ),
)
_MAX_FIXTURE_BYTES = 16 * 1024


def _read_fixture(path, label):
    try:
        with Path(path).open("rb") as file:
            data = file.read(_MAX_FIXTURE_BYTES + 1)
    except (OSError, ValueError):
        raise RehearsalError(f"Cannot read {label} file.") from None
    if not data or len(data) > _MAX_FIXTURE_BYTES:
        raise RehearsalError(f"{label} file must contain 1 to {_MAX_FIXTURE_BYTES} bytes.")
    return data


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return result


def load_custom_case(alert_file, expect_file):
    """Keep the original alert bytes and validate the user's expected intent."""
    payload = _read_fixture(alert_file, "Alert")
    try:
        expected = json.loads(decode_json_wire_text(_read_fixture(expect_file, "Expectation")),
                              object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise RehearsalError("Expectation file must contain unambiguous UTF-8 JSON.") from None
    if not isinstance(expected, dict) or set(expected) != {"platform", "details"}:
        raise RehearsalError("Expectation must contain platform and details.")
    platform, details = expected["platform"], expected["details"]
    template = next((fields for _, name, fields in _CASES if name == platform), None)
    if template is None or not isinstance(details, dict) or set(details) != set(template):
        raise RehearsalError("Expectation must list every normalized intent field for MT5 or Solana.")
    # JSON numbers have no distinct integer/float type in most relay clients.
    if platform == "MT5" and type(details["volume"]) is int:
        try:
            details["volume"] = float(details["volume"])
        except OverflowError:
            raise RehearsalError("Expectation volume must be a finite number.") from None
    for field, sample in template.items():
        value = details[field]
        if (type(value) is not type(sample) or (type(value) is float and not math.isfinite(value))
                or (field == "mock" and value is not True)):
            raise RehearsalError(f"Expectation has an invalid {field} field.")
    return payload, platform, details


def _post(client, path, payload, headers, engine):
    stage = f"{engine} {path}"
    try:
        response = client.post(path, content=payload, headers=headers, follow_redirects=False)
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise RehearsalError(f"{stage}: request failed; check the local server and key.") from None
    if response.status_code != 200:
        raise RehearsalError(f"{stage}: unexpected HTTP {response.status_code}.")
    if response.headers.get_list("X-Wedge-Request-ID") != [headers["X-Wedge-Request-ID"]]:
        raise RehearsalError(f"{stage}: missing or mismatched correlation ID.")
    try:
        body = response.json()
    except ValueError:
        raise RehearsalError(f"{stage}: invalid JSON acknowledgement.") from None
    if not isinstance(body, dict):
        raise RehearsalError(f"{stage}: expected a JSON object.")
    return body


def rehearse(client, key, cases=_CASES):
    """Validate and simulate alerts; return only verified expected intent."""
    if not key:
        raise RehearsalError("Set WEDGE_API_KEY to the local server's configured key.")
    results = []
    for payload, platform, expected in cases:
        engine = platform.lower()
        if isinstance(payload, dict):
            payload = json.dumps(payload, allow_nan=False).encode("utf-8")
        request_id = f"rehearsal-{uuid4().hex}"
        headers = {"X-Wedge-Key": key, "X-Wedge-Request-ID": request_id,
                   "Content-Type": "application/json"}
        validation = _post(client, "/webhook/validate", payload, headers, engine)
        if validation != {"status": "valid", "engine": engine}:
            raise RehearsalError(f"{platform}: unexpected validation acknowledgement.")
        ack = _post(client, "/webhook/simulate", payload, headers, engine)
        details = ack.get("details")
        if (ack.get("status") != "simulated" or ack.get("platform") != platform
                or not isinstance(details, dict)):
            raise RehearsalError(f"{platform}: unexpected simulation acknowledgement.")
        mismatched = [field for field, value in expected.items()
                      if type(details.get(field)) is not type(value) or details[field] != value]
        if mismatched:
            raise RehearsalError(f"{platform}: simulated intent mismatch: {', '.join(mismatched)}.")
        results.append({"request_id": request_id, "status": "simulated", "platform": platform,
                        "details": dict(expected)})
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000, help="Local server port (default: 8000).")
    parser.add_argument("--alert-file", help="Raw JSON alert to validate and simulate.")
    parser.add_argument("--expect-file", help="JSON platform and expected normalized intent fields.")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if bool(args.alert_file) != bool(args.expect_file):
        parser.error("--alert-file and --expect-file must be supplied together")
    try:
        cases = (load_custom_case(args.alert_file, args.expect_file),) if args.alert_file else _CASES
        with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=5.0,
                          follow_redirects=False, trust_env=False) as client:
            results = rehearse(client, os.getenv("WEDGE_API_KEY", ""), cases)
    except RehearsalError as exc:
        print(f"Rehearsal failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "passed", "alerts": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
