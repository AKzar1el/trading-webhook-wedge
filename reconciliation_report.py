"""Summarize a saved MT5 reconciliation acknowledgement without contacting a broker."""

import argparse
import json
import re
import sys
from pathlib import Path

from json_limits import decode_json_wire_text, exceeds_json_depth, exceeds_json_integer_digits
from mt5_symbol import is_valid_mt5_symbol


MAX_BYTES = 64 * 1024
_CONTEXT_FIELDS = ("symbol", "action", "requested_volume", "magic_number")
_CONTEXT = set(_CONTEXT_FIELDS)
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


def _read_acknowledgement(raw):
    if not 0 < len(raw) <= MAX_BYTES:
        raise ReportError("Acknowledgement must contain 1 to 65536 bytes.")
    try:
        text = decode_json_wire_text(raw)
        if exceeds_json_depth(text, 64) or exceeds_json_integer_digits(text, 640):
            raise ValueError("JSON limit exceeded")
        body = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        # A saved acknowledgement must be renderable even in omitted metadata.
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise ReportError("Acknowledgement must contain unambiguous UTF-8 JSON.") from None
    return body


def _validate_context(details):
    symbol = details["symbol"]
    if (not is_valid_mt5_symbol(symbol) or symbol != symbol.strip()
            or details["action"] not in ("buy", "sell")
            or not _positive_number(details["requested_volume"])
            or not _valid_magic(details["magic_number"])):
        raise ReportError("Invalid reconciliation context.")


def _simulation_context(raw):
    body = _read_acknowledgement(raw)
    if (not isinstance(body, dict) or set(body) != {"status", "platform", "details"}
            or body["platform"] != "MT5" or body["status"] != "simulated"
            or not isinstance(body["details"], dict)):
        raise ReportError("Expected an MT5 simulated acknowledgement for comparison.")
    details = body["details"]
    if (set(details) != {"mock", "symbol", "action", "volume", "magic_number", "comment"}
            or details["mock"] is not True or not isinstance(details["comment"], str)):
        raise ReportError("Invalid simulated acknowledgement details.")
    context = {"symbol": details["symbol"], "action": details["action"],
               "requested_volume": details["volume"], "magic_number": details["magic_number"]}
    _validate_context(context)
    return context


def report_from_bytes(raw, simulation_raw=None):
    """Extract and optionally compare reported intent, never verify execution."""
    body = _read_acknowledgement(raw)

    if (not isinstance(body, dict) or set(body) != {"status", "platform", "details"}
            or body["platform"] != "MT5" or body["status"] not in
            ("partially_executed", "execution_unknown") or not isinstance(body["details"], dict)):
        raise ReportError("Expected an MT5 partial or unknown acknowledgement.")
    status, details = body["status"], body["details"]
    partial = status == "partially_executed"
    if set(details) != _CONTEXT | (_PARTIAL if partial else {"message"}):
        raise ReportError("Unexpected reconciliation detail fields.")
    _validate_context(details)

    result = {"source": "saved_acknowledgement_unverified", "status": status,
              "platform": "MT5", "reconciliation_required": True,
              "symbol": details["symbol"], "action": details["action"],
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
    if simulation_raw is not None:
        simulation = _simulation_context(simulation_raw)
        mismatches = [field for field in _CONTEXT_FIELDS if result[field] != simulation[field]]
        result["context_comparison"] = {
            "status": "mismatched" if mismatches else "matched",
            "mismatched_fields": mismatches,
        }
    result["next_step"] = ("Compare the original alert time and recorded context with terminal or broker "
                           "records. This report does not verify execution or authorize retry.")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ack_file", help="Saved HTTP 200 acknowledgement JSON body.")
    parser.add_argument("--simulation-file", help="Saved MT5 simulated acknowledgement JSON body.")
    args = parser.parse_args(argv)
    try:
        with Path(args.ack_file).open("rb") as file:
            raw = file.read(MAX_BYTES + 1)
        simulation_raw = None
        if args.simulation_file is not None:
            with Path(args.simulation_file).open("rb") as file:
                simulation_raw = file.read(MAX_BYTES + 1)
        report = report_from_bytes(raw, simulation_raw)
    except (OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ReportError) else "Cannot read acknowledgement file."
        print(f"Reconciliation report failed: {message}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, allow_nan=False))
    return 2 if report.get("context_comparison", {}).get("status") == "mismatched" else 0


if __name__ == "__main__":
    raise SystemExit(main())
