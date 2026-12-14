"""Review archived raw alerts and saved or missing acknowledgements, offline."""

import argparse
import csv
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import quote_report
import reconciliation_report
from http_framing import REQUEST_ID_PATTERN
from json_limits import decode_json_wire_text
from relay_rehearsal import (
    RehearsalError, _BODY_ERRORS, _CASE_NAME, _MAX_FIXTURE_BYTES, _MAX_SUITE_CASES, _in_process_client,
    _decode_response, _issue_keys, _read_fixture, _suite_fixture, _unique_object,
    capture_simulation, inspect_alert,
)


def _saved_rejection(raw):
    """Recognize bounded, unambiguous validation and known body-guard errors."""
    if len(raw) > reconciliation_report.MAX_BYTES:
        return None
    try:
        body = _decode_response(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict) or set(body) != {"detail"}:
        return None
    if isinstance(body["detail"], list):
        return 422, _issue_keys(body["detail"], response=True)
    reason = _body_error_reason(body["detail"])
    return (400, reason) if reason is not None else None


def _body_error_reason(detail):
    return next((reason for reason, message in _BODY_ERRORS.items()
                 if detail == message), None)


def _draft_expectation_bytes(ack_file):
    """Project saved simulation or rejection evidence without replay."""
    try:
        with Path(ack_file).open("rb") as file:
            raw = file.read(reconciliation_report.MAX_BYTES + 1)
    except (OSError, ValueError):
        raise RehearsalError("Cannot read saved acknowledgement file.") from None
    if not 0 < len(raw) <= reconciliation_report.MAX_BYTES:
        raise RehearsalError("Saved acknowledgement must contain 1 to 65536 bytes.")
    try:
        body = _decode_response(raw)
        # Reject malformed Unicode even in fields omitted from the draft.
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        rejection = _saved_rejection(raw)
        if rejection is not None:
            status, value = rejection
            if status == 400:
                draft = {"body_error": value}
            else:
                draft = {"issues": [{"loc": issue["loc"], "type": issue["type"]}
                                    for issue in body["detail"]]}
        elif isinstance(body, dict) and body.get("platform") == "MT5":
            context = reconciliation_report._simulation_context(raw)
            details = {"mock": True, "symbol": context["symbol"], "action": context["action"],
                       "volume": context["requested_volume"], "magic_number": context["magic_number"]}
            draft = {"platform": "MT5", "details": details}
        elif isinstance(body, dict) and body.get("platform") == "Solana":
            context = quote_report._simulation_context(raw)
            draft = {"platform": "Solana", "details": {"mock": True, **context}}
        else:
            raise ValueError
        encoded = (json.dumps(draft, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    except (ValueError, RecursionError, OverflowError, RehearsalError):
        raise RehearsalError("Expected a valid saved simulation or recognized validation rejection.") from None
    if len(encoded) > _MAX_FIXTURE_BYTES:
        raise RehearsalError("Draft exceeds the expectation fixture size limit.")
    return encoded


def draft_expectation_from_ack(ack_file, output_file):
    """Create a private expectation fixture without replacing existing files."""
    encoded = _draft_expectation_bytes(ack_file)
    try:
        with Path(output_file).open("xb") as file:
            file.write(encoded)
    except (OSError, ValueError):
        raise RehearsalError("Cannot create new expectation draft file.") from None


def _compare_body_rejection(alert, saved_reason):
    with _in_process_client() as (client, key):
        current = inspect_alert(client, key, alert)
    status = current["http_status"]
    reason = _body_error_reason(current["error"]) if status == 400 else None
    if status == 400 and reason is None:
        raise RehearsalError("Archive: unexpected current body-guard response.")
    mismatches = (["validation_outcome"] if status != 400 else
                  ["body_error"] if reason != saved_reason else [])
    return {
        "source": "saved_acknowledgement_unverified",
        "status": "rejected",
        "platform": None,
        "saved_body_error": saved_reason,
        "current_http_status": status,
        "current_body_error": reason,
        "context_comparison": {"status": "mismatched" if mismatches else "matched",
                               "mismatched_fields": mismatches},
        "comparison_source": "archived_alert_current_simulation",
        "comparison_note": ("Only recognized body-guard reasons are compared. "
                            "The saved body does not establish historical HTTP status, "
                            "authenticity, execution, or permission to retry."),
    }


def _compare_rejection(alert, saved_issues):
    with _in_process_client() as (client, key):
        current = inspect_alert(client, key, alert)
    status = current["http_status"]
    current_issues = _issue_keys(current["issues"]) if status == 422 else None
    mismatches = (["validation_outcome"] if status != 422 else
                  ["validation_issues"] if current_issues != saved_issues else [])
    return {
        "source": "saved_acknowledgement_unverified",
        "status": "rejected",
        "platform": None,
        "saved_issue_count": sum(saved_issues.values()),
        "current_http_status": status,
        "current_issue_count": sum(current_issues.values()) if current_issues is not None else None,
        "context_comparison": {"status": "mismatched" if mismatches else "matched",
                               "mismatched_fields": mismatches},
        "comparison_source": "archived_alert_current_simulation",
        "comparison_note": ("Only validation issue locations and codes are compared. "
                            "The saved body does not establish historical HTTP status, "
                            "authenticity, execution, or permission to retry."),
    }


def _saved_acceptance_metadata(raw):
    """Validate the entire saved body before exposing only its outcome metadata."""
    for platform, validator, error in (
        ("MT5", reconciliation_report._simulation_context, reconciliation_report.ReportError),
        ("Solana", quote_report._simulation_context, quote_report.QuoteReportError),
    ):
        try:
            validator(raw)
        except error:
            continue
        return {"platform": platform, "status": "simulated"}
    try:
        report = reconciliation_report.report_from_bytes(raw)
    except reconciliation_report.ReportError:
        # The remaining supported shape is an independently validated saved quote.
        quote_report._quote_context(raw)
        return {"platform": "Solana", "status": "quote_only"}
    return {"platform": "MT5", "status": report["status"],
            "reconciliation_required": True}


def _compare_accepted_to_rejected(raw, current):
    status = current["http_status"]
    reason = _body_error_reason(current["error"]) if status == 400 else None
    if status == 400 and reason is None:
        raise RehearsalError("Archive: unexpected current body-guard response.")
    report = {
        "source": "saved_acknowledgement_unverified",
        **_saved_acceptance_metadata(raw),
        "current_http_status": status,
        "context_comparison": {"status": "mismatched",
                               "mismatched_fields": ["validation_outcome"]},
        "comparison_source": "archived_alert_current_simulation",
        "comparison_note": ("A supported saved acknowledgement differs from current "
                            "offline ingress. This does not establish historical HTTP "
                            "status, authenticity, execution, or permission to retry."),
    }
    if status == 400:
        report["current_body_error"] = reason
    return report


def report_from_alert(ack_file, alert_file, *, detect_validation_drift=False):
    """Use current ingress semantics, not an alleged historical simulation."""
    alert = _read_fixture(alert_file, "Alert")
    with Path(ack_file).open("rb") as file:
        ack = file.read(reconciliation_report.MAX_BYTES + 1)
        rejection = _saved_rejection(ack)
        if rejection is not None:
            saved_status, saved_value = rejection
            if saved_status == 400:
                return _compare_body_rejection(alert, saved_value)
            return _compare_rejection(alert, saved_value)
        with _in_process_client() as (client, key):
            try:
                simulation = capture_simulation(client, key, alert)
            except RehearsalError:
                if not detect_validation_drift:
                    raise
                current = inspect_alert(client, key, alert)
                if current["status"] != "rejected":
                    raise
                if len(ack) > reconciliation_report.MAX_BYTES:
                    ack += file.read(quote_report.MAX_QUOTE_ACK_BYTES + 1 - len(ack))
                return _compare_accepted_to_rejected(ack, current)
        platform = simulation["platform"]
        if platform == "Solana" and len(ack) > reconciliation_report.MAX_BYTES:
            ack += file.read(quote_report.MAX_QUOTE_ACK_BYTES + 1 - len(ack))
    simulation_raw = json.dumps(simulation, allow_nan=False).encode("utf-8")
    if platform == "MT5":
        reporter = reconciliation_report.report_from_bytes
        read_simulated_context = reconciliation_report._simulation_context
        report_error = reconciliation_report.ReportError
    else:
        reporter = quote_report.report_from_bytes
        read_simulated_context = quote_report._simulation_context
        report_error = quote_report.QuoteReportError
    try:
        saved_context = read_simulated_context(ack)
    except report_error:
        # Preserve the existing partial/unknown and quote-only validation paths.
        report = reporter(ack, simulation_raw)
    else:
        current_context = read_simulated_context(simulation_raw)
        mismatches = [field for field in current_context
                      if saved_context[field] != current_context[field]]
        report = {
            "source": "saved_acknowledgement_unverified",
            "status": "simulated",
            "platform": platform,
            "simulated_intent": saved_context,
            "context_comparison": {
                "status": "mismatched" if mismatches else "matched",
                "mismatched_fields": mismatches,
            },
        }
    report["comparison_source"] = "archived_alert_current_simulation"
    report["comparison_note"] = (
        "The original alert was simulated using the current code, not a historical response. "
        "A match does not establish execution, authenticity, or permission to retry."
    )
    return report


def report_missing_acknowledgement(alert_file, *, redacted=False):
    """Inspect current ingress without inferring an absent historical result."""
    alert = _read_fixture(alert_file, "Alert")
    with _in_process_client() as (client, key):
        current = inspect_alert(client, key, alert)
    if redacted:
        current = {field: current.get(field) for field in ("status", "http_status", "platform")}
    report = {
        "source": "archived_alert_only",
        "status": "missing_acknowledgement",
        "historical_outcome": "unknown",
        "reconciliation_required": True,
        "review_reasons": ["missing_acknowledgement"],
        "current_inspection": current,
        "note": ("Current offline inspection cannot establish historical delivery, "
                 "rejection, execution or permission to retry. Check the original "
                 "relay records and, for MT5, terminal or broker records."),
    }
    if redacted:
        report["report_format"] = "redacted_review_summary"
    return report


def _error_message(exc):
    if isinstance(exc, (RehearsalError, reconciliation_report.ReportError,
                        quote_report.QuoteReportError)):
        return str(exc)
    return "Cannot read or interpret acknowledgement file."


def _review_reasons(report, status):
    if status == "invalid":
        return ["invalid_pair"]
    if status == "missing_acknowledgement":
        return ["missing_acknowledgement"]
    reasons = []
    if report.get("reconciliation_required") is True:
        reasons.append("mt5_reconciliation_required")
    if report["context_comparison"]["status"] == "mismatched":
        validation_mismatch = (report.get("status") == "rejected" or
                               "validation_outcome" in report["context_comparison"]["mismatched_fields"])
        reasons.append("validation_mismatch" if validation_mismatch else "intent_mismatch")
    if report.get("correlation_comparison", {}).get("status") == "mismatched":
        reasons.append("correlation_mismatch")
    return reasons


def _correlation_peers(entries):
    """Find cross-case ID reuse without exposing IDs or inferring duplicate delivery."""
    groups = {}
    for index, entry in enumerate(entries, 1):
        for identifier in set(entry.get("correlation", {}).values()):
            groups.setdefault(identifier, set()).add(index)
    peers = {}
    for group in groups.values():
        if len(group) > 1:
            for index in group:
                peers.setdefault(index, set()).update(group - {index})
    return {index: sorted(others) for index, others in peers.items()}


def _case_review_reasons(case):
    reasons = _review_reasons(case.get("report", {}), case["status"])
    if "correlation_reused_with" in case:
        reasons.append("correlation_reuse")
    if case.get("correlation_status") == "not_recorded":
        reasons.append("correlation_missing")
    return reasons


def _review_summary(report, manifest):
    """Project only validated outcome metadata; never copy input labels or values."""
    if manifest:
        status = report["status"]
        counts = report["counts"]
        cases = report["cases"]
    else:
        status = report["context_comparison"]["status"]
        counts = {key: int(status == key) for key in ("matched", "mismatched", "invalid")}
        cases = [{"status": status, "report": report}]
    summaries, queue = [], []
    for index, case in enumerate(cases, 1):
        case_status = case["status"]
        detail = case.get("report", {})
        summary = {"index": index, "status": case_status}
        if case_status == "missing_acknowledgement":
            current = detail["current_inspection"]
            summary.update(platform=current.get("platform"),
                           acknowledgement_status=detail["status"],
                           historical_outcome=detail["historical_outcome"],
                           current_status=current["status"],
                           current_http_status=current["http_status"],
                           mismatched_fields=None)
        elif case_status != "invalid":
            summary.update(platform=detail["platform"],
                           acknowledgement_status=detail["status"],
                           mismatched_fields=detail["context_comparison"]["mismatched_fields"])
            if "current_http_status" in detail:
                summary["current_http_status"] = detail["current_http_status"]
            for field in ("saved_body_error", "current_body_error"):
                if field in detail:
                    summary[field] = detail[field]
        if "correlation_comparison" in detail:
            summary["correlation_status"] = detail["correlation_comparison"]["status"]
        elif case.get("correlation_status") == "not_recorded":
            summary["correlation_status"] = "not_recorded"
        if "correlation_reused_with" in case:
            summary["correlation_reused_with"] = case["correlation_reused_with"]
        summaries.append(summary)
        reasons = _case_review_reasons(case)
        if reasons:
            queue.append({"index": index, "reasons": reasons})
    return {"report_format": "redacted_review_summary", "status": status,
            "counts": counts, "review_queue": queue, "cases": summaries,
            "note": "Case indices refer to input order. Saved evidence is unverified; "
                    "a match does not establish execution or authorize retry."}


def _write_review_csv(report, stream):
    """Export only the same allowlisted outcome metadata as the redacted summary."""
    summary = _review_summary(report, manifest=True)
    reasons = {item["index"]: item["reasons"] for item in summary["review_queue"]}
    columns = ("index", "status", "platform", "acknowledgement_status",
               "historical_outcome", "current_status", "current_http_status",
               "saved_body_error", "current_body_error", "correlation_status",
               "correlation_reused_with", "mismatched_fields", "review_reasons")
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for case in summary["cases"]:
        row = dict(case, review_reasons=reasons.get(case["index"], []))
        for field in ("correlation_reused_with", "mismatched_fields", "review_reasons"):
            row[field] = ";".join(str(value) for value in (row.get(field) or []))
        writer.writerow(row)


def _review_junit(report=None, *, manifest=True):
    """Publish strict review outcomes using only redacted positions and reason codes."""
    name = "archive-review"
    if report is None:
        root = ET.Element("testsuite", name=name, tests="1", failures="0", errors="1")
        case = ET.SubElement(root, "testcase", classname=name, name="archive-setup")
        ET.SubElement(case, "error", message=("Archive manifest could not run." if manifest else
                                               "Archive review could not run."))
    else:
        if manifest:
            cases = report["cases"]
        else:
            status = ("missing_acknowledgement" if report["status"] == "missing_acknowledgement"
                      else report["context_comparison"]["status"])
            cases = [{"status": status, "report": report}]
        root = ET.Element("testsuite", name=name, tests=str(len(cases)))
        failures = errors = 0
        for index, item in enumerate(cases, 1):
            case = ET.SubElement(root, "testcase", classname=name, name=f"case-{index:02d}")
            review_reasons = _case_review_reasons(item)
            if item["status"] == "invalid":
                errors += 1
                ET.SubElement(case, "error", message="; ".join(review_reasons))
            elif review_reasons:
                failures += 1
                ET.SubElement(case, "failure", message="; ".join(review_reasons))
        root.set("failures", str(failures))
        root.set("errors", str(errors))
    return ET.tostring(root, encoding="unicode")


def _load_archive_manifest(manifest_file):
    try:
        path = Path(manifest_file).resolve(strict=True)
        if not path.is_file():
            raise ValueError
        entries = json.loads(decode_json_wire_text(_read_fixture(path, "Manifest")),
                             object_pairs_hook=_unique_object)
    except (OSError, ValueError, RuntimeError):
        raise RehearsalError("Manifest must be a readable, unambiguous UTF-8 JSON file (up to 16 KiB).") from None
    if not isinstance(entries, list) or not 1 <= len(entries) <= _MAX_SUITE_CASES:
        raise RehearsalError(f"Manifest must contain 1 to {_MAX_SUITE_CASES} cases.")
    names = set()
    for index, entry in enumerate(entries, 1):
        if (not isinstance(entry, dict)
                or set(entry) not in ({"name", "alert", "ack"},
                                      {"name", "alert", "ack", "correlation"})
                or not isinstance(entry["name"], str)
                or not _CASE_NAME.fullmatch(entry["name"])):
            raise RehearsalError(f"Manifest case {index}: expected name, alert and ack.")
        if entry["name"] in names:
            raise RehearsalError(f"Manifest case {index}: duplicate case name.")
        names.add(entry["name"])
        if "correlation" in entry:
            correlation = entry["correlation"]
            required_ids = ({"request_id"} if entry["ack"] is None else
                            {"request_id", "acknowledgement_id"})
            if (not isinstance(correlation, dict)
                    or set(correlation) != required_ids
                    or not all(isinstance(value, str) and re.fullmatch(REQUEST_ID_PATTERN, value)
                               for value in correlation.values())):
                raise RehearsalError(f"Manifest case {index}: invalid correlation metadata.")
    return path, entries


def archive_regression_inputs(manifest_file):
    """Load every original alert and saved expectation before any rehearsal or output."""
    path, entries = _load_archive_manifest(manifest_file)
    peers = _correlation_peers(entries)
    cases = []
    for index, entry in enumerate(entries, 1):
        correlation = entry.get("correlation")
        if entry["ack"] is None:
            raise RehearsalError(f"Manifest case {index}: missing saved acknowledgement.")
        if index in peers or (correlation and correlation["request_id"] != correlation["acknowledgement_id"]):
            raise RehearsalError(f"Manifest case {index}: ambiguous correlation metadata.")
        try:
            alert = _read_fixture(_suite_fixture(path.parent, entry["alert"]), "Alert")
            expected = _draft_expectation_bytes(_suite_fixture(path.parent, entry["ack"]))
        except RehearsalError as exc:
            raise RehearsalError(f"Manifest case {index}: {exc}") from None
        name = f"case-{index:02d}"
        cases.append((name, alert, expected))
    return cases


def draft_suite_from_archive(manifest_file, output_dir):
    """Build a private, independently reviewable suite from saved evidence only."""
    fixtures, suite = [], []
    for name, alert, expected in archive_regression_inputs(manifest_file):
        alert_name, expect_name = f"{name}.alert.json", f"{name}.expected.json"
        fixtures.extend(((alert_name, alert), (expect_name, expected)))
        suite.append({"name": name, "alert": alert_name, "expect": expect_name})
    encoded = (json.dumps(suite, indent=2) + "\n").encode("utf-8")
    if len(encoded) > _MAX_FIXTURE_BYTES:
        raise RehearsalError("Draft suite exceeds the manifest size limit.")
    try:
        target = Path(output_dir)
        target.mkdir(mode=0o700)
    except (OSError, ValueError):
        raise RehearsalError("Cannot create new draft suite directory.") from None
    try:
        for name, content in fixtures:
            with (target / name).open("xb") as file:
                file.write(content)
        # Publish the manifest last; an interrupted draft is not a usable suite.
        with (target / "suite.json").open("xb") as file:
            file.write(encoded)
    except (OSError, ValueError):
        raise RehearsalError("Cannot write draft suite; inspect the new directory for partial output.") from None


def report_from_manifest(manifest_file, *, require_correlation=False, detect_validation_drift=False):
    """Reconcile a bounded set of archived records without losing later outcomes."""
    path, entries = _load_archive_manifest(manifest_file)

    counts = {"matched": 0, "mismatched": 0, "invalid": 0}
    # Keep the existing report shape for manifests containing only saved pairs.
    if any(entry["ack"] is None for entry in entries):
        counts["missing_acknowledgement"] = 0
    cases = []
    review_queue = []
    peers = _correlation_peers(entries)
    for index, entry in enumerate(entries, 1):
        case = {"name": entry["name"]}
        if require_correlation and "correlation" not in entry:
            case["correlation_status"] = "not_recorded"
        if index in peers:
            case["correlation_reused_with"] = peers[index]
        try:
            alert = _suite_fixture(path.parent, entry["alert"])
            if entry["ack"] is None:
                report = report_missing_acknowledgement(alert)
                status = "missing_acknowledgement"
            else:
                ack = _suite_fixture(path.parent, entry["ack"])
                report = report_from_alert(ack, alert, detect_validation_drift=detect_validation_drift)
                status = report["context_comparison"]["status"]
            if "correlation" in entry:
                correlation = entry["correlation"]
                correlation_status = (
                    "acknowledgement_missing" if entry["ack"] is None else
                    "matched" if correlation["request_id"] == correlation["acknowledgement_id"]
                    else "mismatched")
                report["correlation_comparison"] = {"status": correlation_status}
                if correlation_status == "mismatched":
                    status = "mismatched"
            case["report"] = report
        except (OSError, ValueError, RehearsalError) as exc:
            status = "invalid"
            case["error"] = _error_message(exc)
        case["status"] = status
        reasons = _case_review_reasons(case)
        counts[status] += 1
        cases.append(case)
        if reasons:
            review_queue.append({"name": entry["name"], "reasons": reasons})
    status = ("invalid" if counts["invalid"] else
              "mismatched" if counts["mismatched"] else
              "needs_review" if counts.get("missing_acknowledgement") else "matched")
    return {"status": status, "counts": counts, "review_queue": review_queue,
            "cases": cases}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ack_file", nargs="?", help="Saved simulated, MT5 partial/unknown, Solana quote-only or recognized 400/422 validation body.")
    parser.add_argument("alert_file", nargs="?", help="Original raw webhook alert (up to 16 KiB).")
    parser.add_argument("--manifest", help="JSON manifest of archived alerts with saved or explicitly missing acknowledgements.")
    parser.add_argument("--missing-ack-alert",
                        help="Review an original alert with no saved acknowledgement (always requires review).")
    parser.add_argument("--draft-expectation-from-ack", metavar="ACK",
                        help="Draft a private regression expectation from saved simulation or rejection evidence.")
    parser.add_argument("--draft-suite-from-archive", metavar="MANIFEST",
                        help="Draft a private regression suite from saved archive evidence.")
    parser.add_argument("--output-file", help="New UTF-8 expectation file (draft mode only).")
    parser.add_argument("--output-dir", help="New directory for an archive suite draft.")
    parser.add_argument("--require-clear-review", action="store_true",
                        help="Exit 3 for matched intent with outstanding review; preserve exits 1 and 2.")
    parser.add_argument("--require-correlation", action="store_true",
                        help="Require recorded manifest correlation metadata and a clear review queue.")
    parser.add_argument("--detect-validation-drift", action="store_true",
                        help="Compare valid saved acknowledgements with currently rejected alerts.")
    formats = parser.add_mutually_exclusive_group()
    formats.add_argument("--review-summary", action="store_true",
                         help="Emit outcome metadata without case names or sensitive intent values.")
    formats.add_argument("--review-csv", action="store_true",
                         help="Export redacted manifest cases as spreadsheet-ready CSV.")
    formats.add_argument("--review-junit", action="store_true",
                         help="Export strict, redacted archive review as JUnit XML.")
    args = parser.parse_args(argv)
    if args.draft_suite_from_archive is not None:
        if not args.output_dir:
            parser.error("--draft-suite-from-archive requires --output-dir")
        if (any(value is not None for value in (args.manifest, args.missing_ack_alert,
                                                args.ack_file, args.alert_file,
                                                args.draft_expectation_from_ack, args.output_file)) or
                any((args.require_clear_review, args.require_correlation, args.detect_validation_drift,
                     args.review_summary, args.review_csv, args.review_junit))):
            parser.error("--draft-suite-from-archive cannot be combined with archive review or single draft options")
        try:
            draft_suite_from_archive(args.draft_suite_from_archive, args.output_dir)
        except RehearsalError as exc:
            print(f"Archive suite draft failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.output_dir is not None:
        parser.error("--output-dir requires --draft-suite-from-archive")
    if args.draft_expectation_from_ack is not None:
        if not args.output_file:
            parser.error("--draft-expectation-from-ack requires --output-file")
        if (any(value is not None for value in (args.manifest, args.missing_ack_alert,
                                                args.ack_file, args.alert_file)) or
                any((args.require_clear_review, args.require_correlation, args.detect_validation_drift,
                     args.review_summary, args.review_csv, args.review_junit))):
            parser.error("--draft-expectation-from-ack cannot be combined with archive review options")
        try:
            draft_expectation_from_ack(args.draft_expectation_from_ack, args.output_file)
        except RehearsalError as exc:
            print(f"Archive draft failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.output_file is not None:
        parser.error("--output-file requires --draft-expectation-from-ack")
    if args.require_correlation and args.manifest is None:
        parser.error("--require-correlation requires --manifest")
    if args.review_csv and args.manifest is None:
        parser.error("--review-csv requires --manifest")
    if args.missing_ack_alert is not None:
        if args.detect_validation_drift:
            parser.error("--detect-validation-drift requires saved acknowledgement evidence")
        if args.manifest is not None or args.ack_file is not None or args.alert_file is not None:
            parser.error("--missing-ack-alert cannot be combined with a manifest or individual pair")
        try:
            report = report_missing_acknowledgement(args.missing_ack_alert, redacted=args.review_summary)
        except (OSError, ValueError, RehearsalError) as exc:
            print(f"Archive report failed: {_error_message(exc)}", file=sys.stderr)
            if args.review_junit:
                print(_review_junit(manifest=False))
            return 1
        if args.review_junit:
            print(_review_junit(report, manifest=False))
        else:
            print(json.dumps(report, indent=2, allow_nan=False))
        return 3
    if args.manifest is not None:
        if args.ack_file is not None or args.alert_file is not None:
            parser.error("--manifest cannot be combined with individual files")
    elif args.ack_file is None or args.alert_file is None:
        parser.error("provide both ack_file and alert_file, --manifest, or --missing-ack-alert")
    try:
        if args.manifest is not None:
            report = report_from_manifest(args.manifest, require_correlation=args.require_correlation,
                                          detect_validation_drift=args.detect_validation_drift)
            status = report["status"]
            needs_review = bool(report["review_queue"])
        else:
            report = report_from_alert(args.ack_file, args.alert_file,
                                       detect_validation_drift=args.detect_validation_drift)
            status = report["context_comparison"]["status"]
            needs_review = report.get("reconciliation_required") is True
    except (OSError, ValueError, RehearsalError) as exc:
        print(f"Archive report failed: {_error_message(exc)}", file=sys.stderr)
        if args.review_junit:
            print(_review_junit(manifest=args.manifest is not None))
        return 1
    if args.review_csv:
        _write_review_csv(report, sys.stdout)
    elif args.review_junit:
        print(_review_junit(report, manifest=args.manifest is not None))
    else:
        if args.review_summary:
            report = _review_summary(report, args.manifest is not None)
        print(json.dumps(report, indent=2, allow_nan=False))
    if (args.require_clear_review or args.require_correlation or args.review_junit) and status == "matched" and needs_review:
        return 3
    return {"matched": 0, "mismatched": 2, "invalid": 1, "needs_review": 3}[status]


if __name__ == "__main__":
    raise SystemExit(main())
