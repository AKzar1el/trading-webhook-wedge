"""Run the documented relay workflow against a disposable loopback HTTP server."""

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from secrets import token_urlsafe
from unittest.mock import patch

import httpx
import uvicorn

from relay_rehearsal import (_MAX_SUITE_CASES, comparison_junit_report, junit_report,
                             redacted_failure_diagnostic, write_comparison_csv,
                             write_inspection_csv)


ROOT = Path(__file__).resolve().parent


def run_rehearsal(port, *args, allow_suite_failure=False, comparison=False, inspection=False):
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / "relay_rehearsal.py"),
         "--port", str(port), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
    )
    if inspection:
        if result.returncode not in (0, 1) or not result.stdout.strip():
            raise RuntimeError("Local alert inspection could not run.")
        report = json.loads(result.stdout)
        expected = "needs_review" if result.returncode else "passed"
        if (not isinstance(report, dict) or report.get("status") != expected
                or report.get("transport") != "local_http"
                or report.get("report_format") != "redacted_inspection_summary"):
            raise RuntimeError("Unexpected local alert inspection result.")
        return report
    if comparison:
        if result.returncode not in (0, 1, 2) or not result.stdout.strip():
            raise RuntimeError("Local migration comparison could not run; check the manifest and fixtures.")
        report = json.loads(result.stdout)
        expected = {0: "matched", 1: "needs_review", 2: "mismatched"}[result.returncode]
        if (not isinstance(report, dict) or report.get("status") != expected
                or report.get("transport") != "local_http"):
            raise RuntimeError("Unexpected local migration comparison result.")
        return report
    if allow_suite_failure:
        if result.returncode not in (0, 1) or not result.stdout.strip():
            raise RuntimeError("Local relay suite could not run; check the manifest and fixtures.")
        report = json.loads(result.stdout)
        if (not isinstance(report, dict) or
                report.get("status") != ("failed" if result.returncode else "passed")):
            raise RuntimeError("Unexpected local relay suite result.")
        return report
    if result.returncode:
        raise RuntimeError("Local relay CLI failed.")
    return json.loads(result.stdout)


def summarize_suite(suite, *, diagnostics=False):
    """Keep case positions, not operator-supplied names, intent or diagnostics."""
    alerts = suite.get("alerts")
    if not isinstance(alerts, list) or not alerts:
        raise RuntimeError("Unexpected local relay suite result.")
    if any(not isinstance(case, dict) or case.get("status") not in
           ("simulated", "rejected", "failed") for case in alerts):
        raise RuntimeError("Unexpected local relay suite outcomes.")
    failed = [index for index, case in enumerate(alerts, 1) if case["status"] == "failed"]
    passed = len(alerts) - len(failed)
    status = "failed" if failed else "passed"
    if (suite.get("status"), suite.get("passed"), suite.get("failed")) != (status, passed, len(failed)):
        raise RuntimeError("Inconsistent local relay suite counts.")
    summary = {"status": status, "transport": "local_http", "preflight": "passed",
               "suite_passed": passed, "suite_failed": len(failed), "failed_cases": failed}
    if diagnostics:
        summary["failure_details"] = [
            {"index": index, **redacted_failure_diagnostic(alerts[index - 1].get("failure_detail"))}
            for index in failed
        ]
    return summary


def smoke_junit(summary, *, diagnostics=False):
    """Use the shared redacted JUnit format for verified loopback cases."""
    failed = set(summary.get("failed_cases", ()))
    total = summary["suite_passed"] + summary["suite_failed"]
    details = {detail["index"]: detail for detail in summary.get("failure_details", ())}
    return junit_report({
        "failed": summary["suite_failed"],
        "alerts": [{"status": "failed" if index in failed else "passed",
                    "failure_detail": details.get(index)}
                   for index in range(1, total + 1)],
    }, diagnostics=diagnostics)


def smoke(suite_file=None, *, comparison_file=None, comparison_paths=None, inspection_files=None,
          case_files=None, archive_manifest=None, archive_files=None, diagnostics=False, preflight_only=False):
    # A standalone process: never inherit the operator's key or execution settings.
    with patch.dict(os.environ, {
        "WEDGE_API_KEY": token_urlsafe(32),
        "WEDGE_ENABLE_LIVE_MT5": "0",
        "WEDGE_ENABLE_SOLANA_QUOTES": "0",
        "DISCORD_WEBHOOK_URL": "",
        "TELEGRAM_BOT_TOKEN": "",
        "TELEGRAM_CHAT_ID": "",
    }):
        import app as webhook

        with (
            patch.object(webhook, "execute_mt5_order",
                         side_effect=AssertionError("Adapter dispatch forbidden")) as mt5,
            patch.object(webhook, "execute_solana_swap",
                         side_effect=AssertionError("Adapter dispatch forbidden")) as solana,
            patch.object(webhook, "notify_safely",
                         side_effect=AssertionError("Notification forbidden")) as notify,
            patch.object(httpx.HTTPTransport, "handle_request",
                         side_effect=AssertionError("Outbound HTTP forbidden")) as sync_http,
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                         side_effect=AssertionError("Outbound HTTP forbidden")) as async_http,
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        ):
            # Keep the OS-assigned port bound throughout startup; no port-selection race.
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(
                webhook.app, host="127.0.0.1", port=port,
                log_level="warning", access_log=False,
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]},
                                      daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() >= deadline:
                        raise RuntimeError("Disposable local server did not start.")
                    time.sleep(0.02)

                preflight = run_rehearsal(port, "--preflight", "--check-auth", "--check-framing")
                if preflight != {
                    "status": "passed", "health": "online", "readiness": "ready",
                    "capabilities": {"mt5": "simulated", "solana": "simulated"},
                    "auth_contract": {"status": "passed", "checks": 12},
                    "framing_contract": {"status": "passed", "checks": 14},
                    "transport": "local_http",
                }:
                    raise RuntimeError("Local simulation preflight did not pass.")

                if preflight_only:
                    summary = preflight
                elif inspection_files is not None:
                    args = ["--inspect-summary"]
                    for path in inspection_files:
                        args.extend(("--inspect-alert-file", str(Path(path).absolute())))
                    summary = run_rehearsal(port, *args, inspection=True)
                    summary["preflight"] = "passed"
                elif comparison_file is not None:
                    summary = run_rehearsal(
                        port, "--compare-manifest", str(Path(comparison_file).absolute()),
                        comparison=True,
                    )
                    summary["preflight"] = "passed"
                elif comparison_paths is not None:
                    summary = run_rehearsal(
                        port, "--compare-alert-files",
                        *(str(Path(path).absolute()) for path in comparison_paths),
                        comparison=True,
                    )
                    summary["preflight"] = "passed"
                else:
                    suite_args = (["--archive-manifest", str(Path(archive_manifest).absolute())]
                                  if archive_manifest is not None else
                                  ["--archive-files", *(str(Path(path).absolute()) for path in archive_files)]
                                  if archive_files is not None else
                                  ["--case-files", *(str(Path(path).absolute()) for path in case_files)]
                                  if case_files is not None else
                                  ["--suite-file", str(Path(suite_file).absolute() if suite_file is not None
                                                       else ROOT / "examples/relay/suite.json")])
                    if diagnostics:
                        suite_args.append("--diagnostics")
                    suite = run_rehearsal(
                        port, *suite_args, allow_suite_failure=any(value is not None for value in
                            (suite_file, case_files, archive_manifest, archive_files)),
                    )
                    summary = summarize_suite(suite, diagnostics=diagnostics)
                    if case_files is not None or archive_files is not None:
                        if (suite.get("transport") != "local_http" or
                                summary["suite_passed"] + summary["suite_failed"] != 1):
                            raise RuntimeError("Unexpected single-case relay result.")
                    elif archive_manifest is not None:
                        if suite.get("transport") != "local_http":
                            raise RuntimeError("Unexpected archive rehearsal transport.")
                    elif suite_file is None:
                        if (summary["suite_passed"], summary["suite_failed"]) != (6, 0):
                            raise RuntimeError("Local example suite did not pass all six cases.")
                        if sorted(case["status"] for case in suite["alerts"]) != (
                            ["rejected"] * 3 + ["simulated"] * 3
                        ):
                            raise RuntimeError("Unexpected local example suite outcomes.")
                        # Preserve the built-in CI smoke report contract.
                        del summary["failed_cases"]
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                if thread.is_alive():
                    raise RuntimeError("Disposable local server did not stop.")

            for guard in (mt5, solana, notify, sync_http, async_http):
                guard.assert_not_called()

    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight-only", action="store_true",
                      help="Check disposable HTTP readiness, authentication and framing without alert fixtures.")
    mode.add_argument("--suite-file", help="Custom relay suite manifest (default: built-in examples).")
    mode.add_argument("--archive-manifest", help="Rehearse saved alert/acknowledgement pairs without creating draft files.")
    mode.add_argument("--archive-files", nargs=2, metavar=("ALERT", "ACK"),
                      help="Rehearse one saved alert/acknowledgement pair without creating draft files.")
    mode.add_argument("--case-files", nargs=2, metavar=("ALERT", "EXPECT"),
                      help="Rehearse one alert/expectation pair over disposable HTTP without a manifest.")
    mode.add_argument("--compare-manifest", help="Compare before/after alerts over disposable HTTP.")
    mode.add_argument("--compare-alert-files", nargs=2, metavar=("BEFORE", "AFTER"),
                      help="Compare two alerts over disposable HTTP without a manifest.")
    mode.add_argument("--inspect-alert-file", action="append",
                      help="Inspect raw alerts over disposable HTTP (redacted JSON; repeat for a batch).")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--junit", action="store_true",
                        help="Emit a redacted JUnit XML report instead of JSON.")
    output.add_argument("--comparison-csv", action="store_true",
                        help="Emit redacted migration comparison rows as CSV.")
    output.add_argument("--inspect-csv", action="store_true",
                        help="Emit redacted raw-alert inspection rows as CSV.")
    parser.add_argument("--diagnostics", action="store_true",
                        help="Include redacted failure details in regression suite JSON or JUnit.")
    args = parser.parse_args(argv)
    if args.comparison_csv and not (args.compare_manifest or args.compare_alert_files):
        parser.error("--comparison-csv requires --compare-manifest or --compare-alert-files")
    if args.inspect_csv and args.inspect_alert_file is None:
        parser.error("--inspect-csv requires --inspect-alert-file")
    if args.preflight_only and (args.junit or args.diagnostics):
        parser.error("--preflight-only emits preflight JSON; it does not support --junit or --diagnostics")
    if args.diagnostics and (args.compare_manifest is not None or
                             args.compare_alert_files is not None or args.inspect_alert_file is not None):
        parser.error("--diagnostics is for regression suites only")
    if args.inspect_alert_file is not None:
        if len(args.inspect_alert_file) > _MAX_SUITE_CASES:
            parser.error(f"--inspect-alert-file accepts at most {_MAX_SUITE_CASES} files")
        if args.junit:
            parser.error("--inspect-alert-file does not support --junit; inspection has no independent expectations")
    try:
        report = smoke(args.suite_file, comparison_file=args.compare_manifest,
                       comparison_paths=args.compare_alert_files,
                       inspection_files=args.inspect_alert_file, case_files=args.case_files,
                       archive_manifest=args.archive_manifest, archive_files=args.archive_files,
                       diagnostics=args.diagnostics, preflight_only=args.preflight_only)
        if args.inspect_alert_file is not None:
            if args.inspect_csv:
                write_inspection_csv(report, sys.stdout)
            else:
                print(json.dumps(report, indent=2))
            return 0 if report["status"] == "passed" else 1
        if args.compare_manifest is not None or args.compare_alert_files is not None:
            if args.comparison_csv:
                write_comparison_csv(report, sys.stdout)
            else:
                print(comparison_junit_report(report) if args.junit else json.dumps(report, indent=2))
            return {"matched": 0, "mismatched": 2, "needs_review": 1}[report["status"]]
        print(smoke_junit(report, diagnostics=args.diagnostics) if args.junit else json.dumps(report, indent=2))
        return 0 if report["status"] == "passed" else 1
    except (RuntimeError, AssertionError, OSError, ValueError, subprocess.SubprocessError) as exc:
        # Diagnostics contain no alert contents or configured credentials.
        diagnostic = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        print(f"Local relay smoke failed: {diagnostic}", file=sys.stderr)
        if args.junit:
            print(comparison_junit_report() if (args.compare_manifest is not None or
                                               args.compare_alert_files is not None) else junit_report())
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
