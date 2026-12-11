"""Summarize a saved MT5 reconciliation acknowledgement without contacting a broker."""

import argparse
import json
import re
import sys
from pathlib import Path

from json_limits import decode_json_wire_text, exceeds_json_depth, exceeds_json_integer_digits


MAX_BYTES = 64 * 1024
_CONTEXT = {"symbol", "action", "requested_volume", "magic_number"}
_PARTIAL = {"ticket", "volume", "price", "comment", "retcode", "partial"}


class ReportError(ValueError):
    """Invalid or unsupported saved acknowledgement."""


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return result


def _reject_constant(_value):
    raise ValueError("Invalid JSON constant")


def _positive_number(value):
    return type(value) in (int, float) and 0 < value <= sys.float_info.max


def _valid_magic(value):
    return (isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,18}", value)
            is not None and int(value) <= 2**63 - 1)


def report_from_bytes(raw):
    """Extract reported evidence, never determine whether an order actually executed."""
    if not 0 < len(raw) <= MAX_BYTES:
        raise ReportError("Acknowledgement must contain 1 to 65536 bytes.")
    try:
        text = decode_json_wire_text(raw)
        if exceeds_json_depth(text, 64) or exceeds_json_integer_digits(text, 640):
            raise ValueError("JSON limit exceeded")
        body = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise ReportError("Acknowledgement must contain unambiguous UTF-8 JSON.") from None

    if (not isinstance(body, dict) or set(body) != {"status", "platform", "details"}
            or body["platform"] != "MT5" or body["status"] not in
            ("partially_executed", "execution_unknown") or not isinstance(body["details"], dict)):
        raise ReportError("Expected an MT5 partial or unknown acknowledgement.")
    status, details = body["status"], body["details"]
    partial = status == "partially_executed"
    if set(details) != _CONTEXT | (_PARTIAL if partial else {"message"}):
        raise ReportError("Unexpected reconciliation detail fields.")
    symbol = details["symbol"]
    if (not isinstance(symbol, str) or not symbol.strip() or symbol != symbol.strip()
            or details["action"] not in ("buy", "sell")
            or not _positive_number(details["requested_volume"])
            or not _valid_magic(details["magic_number"])):
        raise ReportError("Invalid reconciliation context.")
    try:
        symbol.encode("utf-8")
    except UnicodeError:
        raise ReportError("Invalid reconciliation context.") from None

    result = {"source": "saved_acknowledgement_unverified", "status": status,
              "platform": "MT5", "reconciliation_required": True,
              "symbol": symbol, "action": details["action"],
              "requested_volume": details["requested_volume"],
              "magic_number": details["magic_number"]}
    if partial:
        ticket = details["ticket"]
        if (type(ticket) is not int or not 0 <= ticket <= 2**64 - 1
                or not _positive_number(details["volume"])
                or not details["volume"] < details["requested_volume"]
                or not _positive_number(details["price"])
                or type(details["retcode"]) is not int or details["retcode"] != 10010
                or details["partial"] is not True or not isinstance(details["comment"], str)):
            raise ReportError("Invalid reported partial fill.")
        result["reported_fill"] = {"ticket": str(ticket), "volume": details["volume"],
                                   "price": details["price"]}
    elif not isinstance(details["message"], str):
        raise ReportError("Invalid unknown acknowledgement message.")
    result["next_step"] = ("Compare the original alert time and recorded context with terminal or broker "
                           "records. This report does not verify execution or authorize retry.")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ack_file", help="Saved HTTP 200 acknowledgement JSON body.")
    args = parser.parse_args(argv)
    try:
        with Path(args.ack_file).open("rb") as file:
            raw = file.read(MAX_BYTES + 1)
        report = report_from_bytes(raw)
    except (OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ReportError) else "Cannot read acknowledgement file."
        print(f"Reconciliation report failed: {message}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
