"""Exercise the local relay contract without dispatching a webhook."""

import argparse
import json
import math
import os
import sys
from collections import Counter
from dataclasses import dataclass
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


@dataclass(frozen=True)
class RejectedAlert:
    payload: bytes
    issues: Counter


def _issue_keys(issues, *, response=False):
    """Compare stable validation locations and codes, not message wording."""
    fields = {"loc", "type", "msg"} if response else {"loc", "type"}
    if not isinstance(issues, list) or not issues:
        raise RehearsalError("Expected a nonempty validation issue list.")
    keys = []
    for issue in issues:
        if (not isinstance(issue, dict) or set(issue) != fields
                or not isinstance(issue["loc"], list) or not issue["loc"]
                or any(type(part) not in (str, int) for part in issue["loc"])
                or not isinstance(issue["type"], str) or not issue["type"]
                or (response and not isinstance(issue["msg"], str))):
            raise RehearsalError("Invalid validation issue shape.")
        keys.append((tuple(issue["loc"]), issue["type"]))
    return Counter(keys)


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
    """Keep original alert bytes and validate expected intent or rejection."""
    payload = _read_fixture(alert_file, "Alert")
    try:
        expected = json.loads(decode_json_wire_text(_read_fixture(expect_file, "Expectation")),
                              object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise RehearsalError("Expectation file must contain unambiguous UTF-8 JSON.") from None
    if isinstance(expected, dict) and set(expected) == {"issues"}:
        return RejectedAlert(payload, _issue_keys(expected["issues"]))
    if not isinstance(expected, dict) or set(expected) != {"platform", "details"}:
        raise RehearsalError("Expectation must contain platform and details, or issues for HTTP 422.")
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


def _post(client, path, payload, headers, engine, expected_status=200):
    stage = f"{engine} {path}"
    try:
        response = client.post(path, content=payload, headers=headers, follow_redirects=False)
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise RehearsalError(f"{stage}: request failed; check the local server and key.") from None
    if response.status_code != expected_status:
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
    """Validate and simulate alerts; return verified intent or rejection."""
    if not key:
        raise RehearsalError("Set WEDGE_API_KEY to the local server's configured key.")
    results = []
    for case in cases:
        request_id = f"rehearsal-{uuid4().hex}"
        headers = {"X-Wedge-Key": key, "X-Wedge-Request-ID": request_id,
                   "Content-Type": "application/json"}
        if isinstance(case, RejectedAlert):
            for path in ("/webhook/validate", "/webhook/simulate"):
                body = _post(client, path, case.payload, headers, "rejection", expected_status=422)
                if set(body) != {"detail"} or _issue_keys(body["detail"], response=True) != case.issues:
                    raise RehearsalError(f"{path}: validation issue mismatch.")
            results.append({"request_id": request_id, "status": "rejected", "http_status": 422,
                            "issue_count": sum(case.issues.values())})
            continue
        payload, platform, expected = case
        engine = platform.lower()
        if isinstance(payload, dict):
            payload = json.dumps(payload, allow_nan=False).encode("utf-8")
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
    parser.add_argument("--expect-file", help="JSON expected normalized intent or HTTP 422 issues.")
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
