"""Compare saved Solana quote-only and simulated acknowledgements without network access."""

import argparse
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from json_limits import decode_json_wire_text, exceeds_json_depth, exceeds_json_integer_digits
from solana_executor import MAX_SAFE_RAW_AMOUNT, WSOL_MINT, is_valid_mint_address, validate_quote


# The upstream limit is on provider bytes, not on the re-serialized acknowledgement.
MAX_QUOTE_ACK_BYTES = 2 * 1024 * 1024
MAX_SIMULATION_ACK_BYTES = 64 * 1024
_FIELDS = ("input_mint", "output_mint", "amount", "slippage_bps")


class QuoteReportError(ValueError):
    """Invalid or unsupported saved Solana acknowledgement."""


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return result


def _finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _read_ack(raw, maximum, status, depth):
    if not 0 < len(raw) <= maximum:
        raise QuoteReportError("Acknowledgement is empty or exceeds its size limit.")
    try:
        text = decode_json_wire_text(raw)
        if exceeds_json_depth(text, depth) or exceeds_json_integer_digits(text, 640):
            raise ValueError("JSON limit exceeded")
        body = json.loads(text, object_pairs_hook=_unique_object,
                          parse_float=_finite_number, parse_constant=_finite_number)
        # Reject escaped lone surrogates as well as invalid wire UTF-8.
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError, OverflowError):
        raise QuoteReportError("Acknowledgement must contain unambiguous UTF-8 JSON.") from None
    if (not isinstance(body, dict) or set(body) != {"status", "platform", "details"}
            or body["status"] != status or body["platform"] != "Solana"
            or not isinstance(body["details"], dict)):
        raise QuoteReportError(f"Expected a Solana {status} acknowledgement.")
    return body["details"]


def _context(input_mint, output_mint, amount, slippage_bps):
    if (not is_valid_mint_address(input_mint) or not is_valid_mint_address(output_mint)
            or (input_mint == WSOL_MINT) == (output_mint == WSOL_MINT)
            or type(amount) is not int or not 0 < amount <= MAX_SAFE_RAW_AMOUNT
            or type(slippage_bps) is not int or not 0 <= slippage_bps <= 10000):
        raise QuoteReportError("Invalid reported Solana swap intent.")
    return dict(zip(_FIELDS, (input_mint, output_mint, amount, slippage_bps)))


def _quote_context(raw):
    details = _read_ack(raw, MAX_QUOTE_ACK_BYTES, "quote_only", 66)
    if (set(details) != {"status", "quote", "info"} or details["status"] != "quote_only"
            or not isinstance(details["info"], str) or not isinstance(details["quote"], dict)):
        raise QuoteReportError("Invalid quote-only acknowledgement details.")
    quote = details["quote"]
    amount = quote.get("inAmount")
    if not isinstance(amount, str) or re.fullmatch(r"[1-9][0-9]{0,15}", amount) is None:
        raise QuoteReportError("Invalid quoted raw input amount.")
    context = _context(quote.get("inputMint"), quote.get("outputMint"), int(amount),
                       quote.get("slippageBps"))
    # Validate the quote's internal consistency before comparing independent intent.
    # This is the same pure validator used by the quote adapter.
    try:
        validate_quote(quote, context["input_mint"], context["output_mint"],
                       context["amount"], context["slippage_bps"])
    except RuntimeError:
        raise QuoteReportError("Invalid reported quote or minimum output threshold.") from None
    return quote, context


def _simulation_context(raw):
    details = _read_ack(raw, MAX_SIMULATION_ACK_BYTES, "simulated", 64)
    if (set(details) != set(_FIELDS) | {"mock", "comment"} or details["mock"] is not True
            or not isinstance(details["comment"], str)):
        raise QuoteReportError("Invalid simulated acknowledgement details.")
    return _context(*(details[field] for field in _FIELDS))


def inspect_quote_from_bytes(quote_raw):
    """Validate a saved quote without claiming independent intent comparison."""
    quote, context = _quote_context(quote_raw)
    return {
        "source": "saved_acknowledgement_unverified",
        "status": "quote_only",
        "platform": "Solana",
        "quote_intent": context,
        "quoted_out_amount": quote["outAmount"],
        "minimum_out_amount": quote["otherAmountThreshold"],
        "context_comparison": {
            "status": "not_compared",
            "mismatched_fields": None,
        },
        "note": "Inspects saved quote consistency only; independent intent was not compared. "
                "Does not establish quote authenticity, price accuracy, liquidity, execution, "
                "or permission to submit a transaction.",
    }


def report_from_bytes(quote_raw, simulation_raw):
    """Validate both saved shapes, then compare their reported intent only."""
    return _compare_simulation(inspect_quote_from_bytes(quote_raw), simulation_raw)


def _compare_simulation(report, simulation_raw):
    simulation = _simulation_context(simulation_raw)
    mismatches = [field for field in _FIELDS if report["quote_intent"][field] != simulation[field]]
    report["context_comparison"] = {
        "status": "mismatched" if mismatches else "matched",
        "mismatched_fields": mismatches,
    }
    report["note"] = ("Compares saved fields only; does not establish quote authenticity, price accuracy, "
                      "liquidity, execution, or permission to submit a transaction.")
    return report


def _read_file(path, maximum):
    with Path(path).open("rb") as file:
        return file.read(maximum + 1)


def report_from_manifest(manifest_file):
    """Review saved quotes in order, preserving missing and invalid evidence."""
    from relay_rehearsal import RehearsalError, _MAX_SUITE_CASES, _read_fixture, _suite_fixture

    try:
        path = Path(manifest_file).resolve(strict=True)
        text = decode_json_wire_text(_read_fixture(path, "Manifest"))
        if exceeds_json_depth(text, 64) or exceeds_json_integer_digits(text, 640):
            raise ValueError("JSON limit exceeded")
        entries = json.loads(text, object_pairs_hook=_unique_object,
                             parse_float=_finite_number, parse_constant=_finite_number)
    except (OSError, ValueError, RuntimeError):
        raise QuoteReportError("Manifest must be readable, unambiguous UTF-8 JSON (up to 16 KiB).") from None
    if not isinstance(entries, list) or not 1 <= len(entries) <= _MAX_SUITE_CASES:
        raise QuoteReportError(f"Manifest must contain 1 to {_MAX_SUITE_CASES} cases.")
    if any(not isinstance(entry, dict) or set(entry) != {"quote", "simulation"} for entry in entries):
        raise QuoteReportError("Each manifest case requires quote and simulation (null when missing).")

    counts = dict.fromkeys(("matched", "mismatched", "not_compared", "invalid"), 0)
    cases = []
    for index, entry in enumerate(entries, 1):
        side = "quote"
        case = {"index": index, "mismatched_fields": None}
        try:
            quote_path = _suite_fixture(path.parent, entry["quote"])
            report = inspect_quote_from_bytes(_read_file(quote_path, MAX_QUOTE_ACK_BYTES))
            if entry["simulation"] is not None:
                side = "simulation"
                simulation_path = _suite_fixture(path.parent, entry["simulation"])
                report = _compare_simulation(report, _read_file(simulation_path, MAX_SIMULATION_ACK_BYTES))
            case.update(report["context_comparison"])
        except (OSError, ValueError, RehearsalError):
            case.update(status="invalid", invalid_side=side)
        counts[case["status"]] += 1
        cases.append(case)

    status = next((name for name in ("invalid", "mismatched", "not_compared") if counts[name]), "matched")
    return {
        "source": "saved_acknowledgements_unverified",
        "status": status,
        "counts": counts,
        "cases": cases,
        "note": "Redacted offline review of saved evidence only. Does not establish quote authenticity, "
                "price accuracy, liquidity, execution, or permission to submit a transaction.",
    }


def _review_junit(report=None):
    """Export only numbered review outcomes and known diagnostic fields."""
    name = "quote-review"
    if report is None:
        root = ET.Element("testsuite", name=name, tests="1", failures="0", errors="1")
        case = ET.SubElement(root, "testcase", classname=name, name="quote-setup")
        ET.SubElement(case, "error", type="invalid_manifest", message="Quote manifest could not run.")
    else:
        counts = report["counts"]
        root = ET.Element("testsuite", name=name, tests=str(len(report["cases"])),
                          failures=str(counts["mismatched"] + counts["not_compared"]),
                          errors=str(counts["invalid"]))
        for item in report["cases"]:
            case = ET.SubElement(root, "testcase", classname=name, name=f"case-{item['index']:02d}")
            status = item["status"]
            if status == "mismatched":
                fields = ",".join(field for field in _FIELDS if field in item["mismatched_fields"])
                ET.SubElement(case, "failure", type="intent_mismatch", message=f"fields={fields}")
            elif status == "not_compared":
                ET.SubElement(case, "failure", type="missing_simulation", message="Independent simulation not recorded.")
            elif status == "invalid":
                side = item["invalid_side"]
                ET.SubElement(case, "error", type="invalid_evidence", message=f"side={side}")
    return ET.tostring(root, encoding="unicode")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quote_file", nargs="?", help="Saved Solana quote-only acknowledgement JSON body.")
    parser.add_argument("simulation_file", nargs="?", help="Saved Solana simulated acknowledgement JSON body.")
    parser.add_argument("--inspect-only", action="store_true",
                        help="Inspect a saved quote without comparing simulated intent.")
    parser.add_argument("--manifest", help="Review saved quote and optional simulation pairs as redacted JSON.")
    parser.add_argument("--review-junit", action="store_true",
                        help="Export manifest review outcomes as redacted JUnit XML.")
    args = parser.parse_args(argv)
    if args.review_junit and args.manifest is None:
        parser.error("--review-junit requires --manifest.")
    if args.manifest is not None:
        if args.quote_file is not None or args.simulation_file is not None or args.inspect_only:
            parser.error("--manifest cannot be combined with acknowledgement files or --inspect-only.")
    elif args.quote_file is None or args.inspect_only == (args.simulation_file is not None):
        parser.error("Provide a quote file and either a simulation file or --inspect-only, not both.")
    try:
        if args.manifest is not None:
            report = report_from_manifest(args.manifest)
            print(_review_junit(report) if args.review_junit else json.dumps(report, indent=2, allow_nan=False))
            return {"matched": 0, "invalid": 1, "mismatched": 2, "not_compared": 3}[report["status"]]
        quote_raw = _read_file(args.quote_file, MAX_QUOTE_ACK_BYTES)
        if args.inspect_only:
            report = inspect_quote_from_bytes(quote_raw)
        else:
            report = report_from_bytes(quote_raw, _read_file(args.simulation_file, MAX_SIMULATION_ACK_BYTES))
    except (OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, QuoteReportError) else "Cannot read acknowledgement file."
        print(f"Quote report failed: {message}", file=sys.stderr)
        if args.review_junit:
            print(_review_junit())
        return 1
    print(json.dumps(report, indent=2, allow_nan=False))
    return 2 if report["context_comparison"]["status"] == "mismatched" else 0


if __name__ == "__main__":
    raise SystemExit(main())
