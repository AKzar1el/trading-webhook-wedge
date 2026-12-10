"""Exercise the local relay contract without dispatching a webhook."""

import argparse
import json
import os
import sys
from uuid import uuid4

import httpx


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


def _post(client, path, payload, headers):
    stage = f"{payload['engine']} {path}"
    try:
        response = client.post(path, json=payload, headers=headers, follow_redirects=False)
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


def rehearse(client, key):
    """Validate and simulate two known alerts; return only verified intent."""
    if not key:
        raise RehearsalError("Set WEDGE_API_KEY to the local server's configured key.")
    results = []
    for payload, platform, expected in _CASES:
        request_id = f"rehearsal-{uuid4().hex}"
        headers = {"X-Wedge-Key": key, "X-Wedge-Request-ID": request_id}
        validation = _post(client, "/webhook/validate", payload, headers)
        if validation != {"status": "valid", "engine": payload["engine"]}:
            raise RehearsalError(f"{platform}: unexpected validation acknowledgement.")
        ack = _post(client, "/webhook/simulate", payload, headers)
        details = ack.get("details")
        if (ack.get("status") != "simulated" or ack.get("platform") != platform
                or not isinstance(details, dict)
                or any(type(details.get(field)) is not type(value) or details[field] != value
                       for field, value in expected.items())):
            raise RehearsalError(f"{platform}: simulated acknowledgement does not match the sample intent.")
        results.append({"request_id": request_id, "status": "simulated", "platform": platform,
                        "details": dict(expected)})
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000, help="Local server port (default: 8000).")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=5.0,
                          follow_redirects=False, trust_env=False) as client:
            results = rehearse(client, os.getenv("WEDGE_API_KEY", ""))
    except RehearsalError as exc:
        print(f"Rehearsal failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "passed", "alerts": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
