"""Summarize a saved MT5 reconciliation acknowledgement without contacting a broker."""

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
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


def _read_file(path):
    with Path(path).open("rb") as file:
        return file.read(MAX_BYTES + 1)


def report_from_manifest(manifest_file):
    """Review saved MT5 evidence in order without revealing intent values."""
    from relay_rehearsal import RehearsalError, _MAX_SUITE_CASES, _read_fixture, _suite_fixture

    try:
        path = Path(manifest_file).resolve(strict=True)
        entries = _read_acknowledgement(_read_fixture(path, "Manifest"))
    except (OSError, ValueError, RuntimeError):
        raise ReportError("Manifest must be readable, unambiguous UTF-8 JSON (up to 16 KiB).") from None
    if not isinstance(entries, list) or not 1 <= len(entries) <= _MAX_SUITE_CASES:
        raise ReportError(f"Manifest must contain 1 to {_MAX_SUITE_CASES} cases.")
    if any(not isinstance(entry, dict) or set(entry) != {"ack", "simulation"} for entry in entries):
        raise ReportError("Each manifest case requires ack and simulation (null when missing).")

    counts = dict.fromkeys(("matched", "mismatched", "not_compared", "invalid"), 0)
    cases = []
    for index, entry in enumerate(entries, 1):
        case = {"index": index, "acknowledgement_status": None,
                "mismatched_fields": None, "reconciliation_required": True}
        side = "ack"
        try:
            raw = _read_file(_suite_fixture(path.parent, entry["ack"]))
            report = report_from_bytes(raw)
            case["acknowledgement_status"] = report["status"]
            if entry["simulation"] is None:
                case["status"] = "not_compared"
            else:
                side = "simulation"
                simulation = _simulation_context(_read_file(_suite_fixture(path.parent, entry["simulation"])))
                mismatches = [field for field in _CONTEXT_FIELDS if report[field] != simulation[field]]
                case.update(status="mismatched" if mismatches else "matched", mismatched_fields=mismatches)
        except (OSError, ValueError, RehearsalError):
            case.update(status="invalid", invalid_side=side)
        counts[case["status"]] += 1
        cases.append(case)
    status = "invalid" if counts["invalid"] else "mismatched" if counts["mismatched"] else "needs_review"
    return {
        "source": "saved_acknowledgements_unverified",
        "status": status,
        "counts": counts,
        "cases": cases,
        "note": "All cases require review, even matching intent. Compare original alert and terminal or broker "
                "records; saved evidence does not establish execution or authorize retry.",
    }


def _review_junit(report=None):
    """Export redacted review requirements, never marking a case reconciled."""
    name = "mt5-reconciliation-review"
    if report is None:
        root = ET.Element("testsuite", name=name, tests="1", failures="0", errors="1")
        case = ET.SubElement(root, "testcase", classname=name, name="manifest-setup")
        ET.SubElement(case, "error", type="invalid_manifest", message="Reconciliation manifest could not run.")
    else:
        counts = report["counts"]
        root = ET.Element("testsuite", name=name, tests=str(len(report["cases"])),
                          failures=str(len(report["cases"]) - counts["invalid"]),
                          errors=str(counts["invalid"]))
        for item in report["cases"]:
            case = ET.SubElement(root, "testcase", classname=name, name=f"case-{item['index']:02d}")
            status = item["status"]
            if status == "invalid":
                ET.SubElement(case, "error", type="invalid_evidence", message=f"side={item['invalid_side']}")
                continue
            acknowledgement = item["acknowledgement_status"]
            if status == "mismatched":
                fields = ",".join(field for field in _CONTEXT_FIELDS if field in item["mismatched_fields"])
                reason, message = "intent_mismatch", f"acknowledgement={acknowledgement}; fields={fields}"
            elif status == "not_compared":
                reason, message = "missing_simulation", f"acknowledgement={acknowledgement}; independent simulation not recorded"
            else:
                reason, message = "reconciliation_required", f"acknowledgement={acknowledgement}; matching intent is not execution evidence"
            ET.SubElement(case, "failure", type=reason, message=message)
    return ET.tostring(root, encoding="unicode")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ack_file", nargs="?", help="Saved HTTP 200 acknowledgement JSON body.")
    parser.add_argument("--simulation-file", help="Saved MT5 simulated acknowledgement JSON body.")
    parser.add_argument("--manifest", help="Review saved MT5 reconciliation and optional simulation pairs as redacted JSON.")
    parser.add_argument("--review-junit", action="store_true", help="Export manifest review outcomes as redacted JUnit XML.")
    args = parser.parse_args(argv)
    if args.review_junit and args.manifest is None:
        parser.error("--review-junit requires --manifest.")
    if args.manifest is not None:
        if args.ack_file is not None or args.simulation_file is not None:
            parser.error("--manifest cannot be combined with acknowledgement files.")
    elif args.ack_file is None:
        parser.error("Provide an acknowledgement file or --manifest.")
    try:
        if args.manifest is not None:
            report = report_from_manifest(args.manifest)
            print(_review_junit(report) if args.review_junit else json.dumps(report, indent=2, allow_nan=False))
            return {"invalid": 1, "mismatched": 2, "needs_review": 3}[report["status"]]
        raw = _read_file(args.ack_file)
        simulation_raw = _read_file(args.simulation_file) if args.simulation_file is not None else None
        report = report_from_bytes(raw, simulation_raw)
    except (OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ReportError) else "Cannot read acknowledgement file."
        print(f"Reconciliation report failed: {message}", file=sys.stderr)
        if args.review_junit:
            print(_review_junit())
        return 1
    print(json.dumps(report, indent=2, allow_nan=False))
    return 2 if report.get("context_comparison", {}).get("status") == "mismatched" else 0


if __name__ == "__main__":
    raise SystemExit(main())
