"""Compare a saved acknowledgement directly with an archived raw alert, offline."""

import argparse
import json
import sys
from pathlib import Path

import quote_report
import reconciliation_report
from relay_rehearsal import RehearsalError, _in_process_client, _read_fixture, capture_simulation


def report_from_alert(ack_file, alert_file):
    """Use current ingress semantics, not an alleged historical simulation."""
    alert = _read_fixture(alert_file, "Alert")
    with _in_process_client() as (client, key):
        simulation = capture_simulation(client, key, alert)
    simulation_raw = json.dumps(simulation, allow_nan=False).encode("utf-8")
    if simulation["platform"] == "MT5":
        reporter = reconciliation_report.report_from_bytes
        maximum = reconciliation_report.MAX_BYTES
    else:
        reporter = quote_report.report_from_bytes
        maximum = quote_report.MAX_QUOTE_ACK_BYTES
    with Path(ack_file).open("rb") as file:
        ack = file.read(maximum + 1)
    report = reporter(ack, simulation_raw)
    report["comparison_source"] = "archived_alert_current_simulation"
    report["comparison_note"] = (
        "The original alert was simulated using the current code, not a historical response. "
        "A match does not establish execution, authenticity, or permission to retry."
    )
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ack_file", help="Saved MT5 partial/unknown or Solana quote-only acknowledgement.")
    parser.add_argument("alert_file", help="Original raw webhook alert (up to 16 KiB).")
    args = parser.parse_args(argv)
    try:
        report = report_from_alert(args.ack_file, args.alert_file)
    except (OSError, ValueError, RehearsalError) as exc:
        message = (str(exc) if isinstance(exc, (RehearsalError, reconciliation_report.ReportError,
                                               quote_report.QuoteReportError))
                   else "Cannot read or interpret acknowledgement file.")
        print(f"Archive report failed: {message}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, allow_nan=False))
    return 2 if report["context_comparison"]["status"] == "mismatched" else 0


if __name__ == "__main__":
    raise SystemExit(main())
