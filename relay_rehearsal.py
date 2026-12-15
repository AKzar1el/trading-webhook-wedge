"""Exercise the local relay contract without dispatching a webhook."""

import argparse
import csv
import json
import math
import os
import re
import sys
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

import httpx

from json_limits import (decode_json_wire_text, exceeds_json_depth,
                         exceeds_json_integer_digits)


class RehearsalError(RuntimeError):
    """A redacted, actionable failure in the relay rehearsal."""

    def __init__(self, message, *, reason="rehearsal_failed", stage=None, http_status=None, fields=()):
        super().__init__(message)
        self.diagnostic = {"reason": reason, "stage": stage, "http_status": http_status,
                           "fields": list(fields)}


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
_MAX_SUITE_CASES = 32
_CASE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_BODY_ERRORS = {
    "invalid_utf8": "Webhook body must be UTF-8 JSON without a BOM.",
    "json_depth": "Webhook JSON exceeds 64 nesting levels.",
    "integer_digits": "Webhook JSON exceeds the integer digit limit.",
}

_FAILURE_REASONS = (
    "rehearsal_failed", "request_failed", "unexpected_http_status", "correlation_mismatch",
    "invalid_acknowledgement", "body_rejection_mismatch", "validation_issue_mismatch",
    "validation_acknowledgement_mismatch", "simulation_acknowledgement_mismatch", "intent_mismatch",
)
_INTENT_FIELDS = frozenset(field for _, _, details in _CASES for field in details)


def redacted_failure_diagnostic(detail):
    """Allow only fixed categories, stages, HTTP status and known schema field names."""
    if not isinstance(detail, dict):
        detail = {}
    reason = detail.get("reason")
    if reason not in _FAILURE_REASONS:
        return {"reason": "rehearsal_failed", "stage": None}
    stage = detail.get("stage")
    result = {"reason": reason, "stage": stage if stage in ("validate", "simulate") else None}
    status = detail.get("http_status")
    if reason == "unexpected_http_status" and type(status) is int and 100 <= status <= 599:
        result["http_status"] = status
    fields = detail.get("fields")
    if reason == "intent_mismatch" and isinstance(fields, list):
        result["fields"] = sorted({field for field in fields
                                   if type(field) is str and field in _INTENT_FIELDS})
    return result


@dataclass(frozen=True)
class RejectedAlert:
    payload: bytes
    issues: Counter


@dataclass(frozen=True)
class RejectedBody:
    payload: bytes
    reason: str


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
    return _case_from_bytes(payload, _read_fixture(expect_file, "Expectation"))


def _case_from_bytes(payload, expected_raw):
    try:
        expected = json.loads(decode_json_wire_text(expected_raw),
                              object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise RehearsalError("Expectation file must contain unambiguous UTF-8 JSON.") from None
    if isinstance(expected, dict) and set(expected) == {"issues"}:
        return RejectedAlert(payload, _issue_keys(expected["issues"]))
    if isinstance(expected, dict) and set(expected) == {"body_error"}:
        reason = expected["body_error"]
        if not isinstance(reason, str) or reason not in _BODY_ERRORS:
            raise RehearsalError("Unknown HTTP 400 body error expectation.")
        return RejectedBody(payload, reason)
    if not isinstance(expected, dict) or set(expected) != {"platform", "details"}:
        raise RehearsalError("Expectation must contain platform and details, issues for HTTP 422, or body_error for HTTP 400.")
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


def load_archive_suite(manifest_file):
    """Derive cases from saved evidence in memory, not from current responses."""
    # Import lazily because the archive reader uses the rehearsal validators.
    import archive_report

    try:
        inputs = archive_report.archive_regression_inputs(manifest_file)
    except archive_report.RehearsalError as exc:
        raise RehearsalError(str(exc)) from None
    cases = []
    for name, payload, expected in inputs:
        try:
            cases.append((name, _case_from_bytes(payload, expected)))
        except RehearsalError as exc:
            raise RehearsalError(f"Manifest {name}: {exc}") from None
    return cases


def load_archive_case(alert_file, ack_file):
    """Use a saved acknowledgement as the independent expectation for one alert."""
    import archive_report

    payload = _read_fixture(alert_file, "Alert")
    try:
        expected = archive_report._draft_expectation_bytes(ack_file)
    except archive_report.RehearsalError as exc:
        raise RehearsalError(str(exc)) from None
    return [("case-01", _case_from_bytes(payload, expected))]


def _suite_fixture(root, value):
    if not isinstance(value, str) or not value:
        raise RehearsalError("Suite fixture paths must be relative to the suite directory.")
    try:
        path = Path(value)
        if path.anchor or ".." in path.parts:
            raise ValueError
        resolved = (root / path).resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise RehearsalError("Suite fixture must be a readable file within the suite directory.") from None
    return resolved


def load_suite(suite_file):
    """Preload all cases before allowing any local HTTP requests."""
    try:
        path = Path(suite_file).resolve(strict=True)
        if not path.is_file():
            raise ValueError
        manifest = json.loads(decode_json_wire_text(_read_fixture(path, "Suite")),
                              object_pairs_hook=_unique_object)
    except (OSError, ValueError, RuntimeError):
        raise RehearsalError("Suite must be a readable, unambiguous UTF-8 JSON file (up to 16 KiB).") from None
    if not isinstance(manifest, list) or not 1 <= len(manifest) <= _MAX_SUITE_CASES:
        raise RehearsalError(f"Suite must contain 1 to {_MAX_SUITE_CASES} cases.")
    cases, names = [], set()
    for index, entry in enumerate(manifest, 1):
        if (not isinstance(entry, dict) or set(entry) != {"name", "alert", "expect"}
                or not isinstance(entry["name"], str)
                or not _CASE_NAME.fullmatch(entry["name"])):
            raise RehearsalError(f"Suite case {index}: expected name, alert and expect.")
        name = entry["name"]
        if name in names:
            raise RehearsalError(f"Suite case {index}: duplicate case name.")
        names.add(name)
        try:
            case = load_custom_case(_suite_fixture(path.parent, entry["alert"]),
                                    _suite_fixture(path.parent, entry["expect"]))
        except RehearsalError as exc:
            raise RehearsalError(f"Suite case {name}: {exc}") from None
        cases.append((name, case))
    return cases


def _finite_response_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number.")
    return number


def _decode_response(content):
    # Match the ingress JSON rules instead of silently accepting the last
    # duplicate member or a non-UTF-8/non-finite acknowledgement.
    text = decode_json_wire_text(content)
    if exceeds_json_depth(text, 64) or exceeds_json_integer_digits(text, 640):
        raise ValueError("JSON response exceeds structural limits.")
    return json.loads(text, object_pairs_hook=_unique_object,
                      parse_float=_finite_response_float, parse_constant=_finite_response_float)


def _post_result(client, path, payload, headers, engine, expected_statuses):
    stage = f"{engine} {path}"
    endpoint = path.rsplit("/", 1)[-1]
    try:
        response = client.post(path, content=payload, headers=headers, follow_redirects=False)
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise RehearsalError(f"{stage}: request failed; check the local server and key.",
                             reason="request_failed", stage=endpoint) from None
    if response.status_code not in expected_statuses:
        raise RehearsalError(f"{stage}: unexpected HTTP {response.status_code}.",
                             reason="unexpected_http_status", stage=endpoint, http_status=response.status_code)
    if response.headers.get_list("X-Wedge-Request-ID") != [headers["X-Wedge-Request-ID"]]:
        raise RehearsalError(f"{stage}: missing or mismatched correlation ID.",
                             reason="correlation_mismatch", stage=endpoint)
    try:
        body = _decode_response(response.content)
    except (ValueError, RecursionError):
        raise RehearsalError(f"{stage}: invalid JSON acknowledgement.",
                             reason="invalid_acknowledgement", stage=endpoint) from None
    if not isinstance(body, dict):
        raise RehearsalError(f"{stage}: expected a JSON object.",
                             reason="invalid_acknowledgement", stage=endpoint)
    return response.status_code, body


def _post(client, path, payload, headers, engine, expected_status=200):
    _, body = _post_result(client, path, payload, headers, engine, (expected_status,))
    return body


def _get_probe(client, path, headers=None):
    try:
        response = client.get(path, headers=headers, follow_redirects=False)
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise RehearsalError(f"{path}: request failed; check the local server and key.") from None
    if response.status_code != 200:
        raise RehearsalError(f"{path}: unexpected HTTP {response.status_code}.")
    if "no-store" not in {part.strip().lower() for part in
                          response.headers.get("Cache-Control", "").split(",")}:
        raise RehearsalError(f"{path}: missing no-store cache policy.")
    try:
        body = _decode_response(response.content)
    except (ValueError, RecursionError):
        raise RehearsalError(f"{path}: invalid JSON probe response.") from None
    if not isinstance(body, dict):
        raise RehearsalError(f"{path}: expected a JSON object.")
    return body


def check_auth_contract(client, key):
    """Check rejected credentials on safe endpoints with no valid alert payload."""
    variants = (
        ("missing key", []),
        ("wrong key", [("X-Wedge-Key", key + "-invalid")]),
        ("duplicate key", [("X-Wedge-Key", key), ("X-Wedge-Key", key)]),
        ("combined key", [("X-Wedge-Key", key + "," + key)]),
    )
    checks = 0
    for method, path in (("GET", "/capabilities"), ("POST", "/webhook/validate"),
                         ("POST", "/webhook/simulate")):
        for label, credentials in variants:
            headers = list(credentials)
            content = b""
            if method == "POST":
                # Invalid UTF-8 cannot become a valid alert even if auth regresses.
                content = b"\xff"
                headers.extend((("Content-Type", "application/json"),
                                ("X-Wedge-Request-ID", uuid4().hex)))
            stage = f"{method} {path}, {label}"
            try:
                response = client.request(method, path, headers=headers, content=content,
                                          follow_redirects=False)
                if (response.status_code != 403
                        or "no-store" not in {part.strip().lower() for part in
                                              response.headers.get("Cache-Control", "").split(",")}
                        or response.headers.get_list("X-Wedge-Request-ID")
                        or _decode_response(response.content) != {"detail": "Invalid X-Wedge-Key."}):
                    raise RehearsalError(f"{stage}: authentication contract failed.")
            except (httpx.HTTPError, ValueError, RecursionError):
                raise RehearsalError(f"{stage}: invalid authentication response.") from None
            checks += 1
    return {"status": "passed", "checks": checks}


def check_framing_contract(client, key):
    """Verify bounded HTTP rejections without sending a valid alert."""
    json_type = [("Content-Type", "application/json")]
    media_error = "Unsupported webhook media type."
    encoding_error = "Unsupported webhook content encoding."
    size_error = "Webhook body exceeds 16384 bytes."
    variants = (
        ("non-JSON media", [("Content-Type", "text/plain")], "small", 415, media_error, []),
        ("duplicate media", json_type * 2, "small", 415, media_error, []),
        ("compressed encoding", json_type + [("Content-Encoding", "gzip")],
         "small", 415, encoding_error, ["identity"]),
        ("duplicate encoding", json_type + [("Content-Encoding", "identity")] * 2,
         "small", 415, encoding_error, ["identity"]),
        ("partial representation", json_type + [("Content-Range", "bytes 0-0/2")],
         "small", 400, "Invalid webhook body framing.", []),
        ("declared oversized body", json_type, "large", 413, size_error, []),
        ("chunked oversized body", json_type, "chunked", 413, size_error, []),
    )
    checks = 0
    for path in ("/webhook/validate", "/webhook/simulate"):
        for label, extra_headers, size, status, detail, hint in variants:
            request_id = uuid4().hex
            headers = [("X-Wedge-Key", key), ("X-Wedge-Request-ID", request_id)] + extra_headers
            # Every body is invalid UTF-8, even if a framing guard regresses.
            if size == "chunked":
                content = iter((b"\xff" * 8192, b"\xff" * 8192, b"\xff"))
            else:
                content = b"\xff" * (16385 if size == "large" else 1)
            stage = f"POST {path}, {label}"
            try:
                response = client.post(path, headers=headers, content=content, follow_redirects=False)
                if (response.status_code != status
                        or "no-store" not in {part.strip().lower() for part in
                                              response.headers.get("Cache-Control", "").split(",")}
                        or response.headers.get_list("X-Wedge-Request-ID") != [request_id]
                        or response.headers.get_list("Accept-Encoding") != hint
                        or _decode_response(response.content) != {"detail": detail}):
                    raise RehearsalError(f"{stage}: framing contract failed.")
            except (httpx.HTTPError, ValueError, RecursionError):
                raise RehearsalError(f"{stage}: invalid framing response.") from None
            checks += 1
    return {"status": "passed", "checks": checks}


def preflight(client, key, *, check_auth=False, check_framing=False):
    """Check local ingress and simulation modes, with optional rejection probes."""
    if not key:
        raise RehearsalError("Set WEDGE_API_KEY to the local server's configured key.")
    if _get_probe(client, "/health") != {"status": "online"}:
        raise RehearsalError("/health: unexpected liveness response.")
    if _get_probe(client, "/ready") != {"status": "ready"}:
        raise RehearsalError("/ready: unexpected readiness response.")
    modes = _get_probe(client, "/capabilities", {"X-Wedge-Key": key})
    if (set(modes) != {"mt5", "solana"}
            or modes["mt5"] not in ("simulated", "live_enabled", "live_unavailable")
            or modes["solana"] not in ("simulated", "quote_only")):
        raise RehearsalError("/capabilities: unexpected adapter modes.")
    report = {"status": "passed" if modes == {"mt5": "simulated", "solana": "simulated"} else "failed",
              "health": "online", "readiness": "ready", "capabilities": modes}
    if check_auth and report["status"] == "passed":
        report["auth_contract"] = check_auth_contract(client, key)
    if check_framing and report["status"] == "passed":
        report["framing_contract"] = check_framing_contract(client, key)
    return report


def rehearse(client, key, cases=_CASES):
    """Validate and simulate alerts; return verified intent or rejection."""
    if not key:
        raise RehearsalError("Set WEDGE_API_KEY to the local server's configured key.")
    results = []
    for case in cases:
        request_id = f"rehearsal-{uuid4().hex}"
        headers = {"X-Wedge-Key": key, "X-Wedge-Request-ID": request_id,
                   "Content-Type": "application/json"}
        if isinstance(case, RejectedBody):
            for path in ("/webhook/validate", "/webhook/simulate"):
                body = _post(client, path, case.payload, headers, "body rejection", expected_status=400)
                if body != {"detail": _BODY_ERRORS[case.reason]}:
                    raise RehearsalError(f"{path}: body rejection reason mismatch.",
                                         reason="body_rejection_mismatch", stage=path.rsplit("/", 1)[-1])
            results.append({"request_id": request_id, "status": "rejected", "http_status": 400,
                            "body_error": case.reason})
            continue
        if isinstance(case, RejectedAlert):
            for path in ("/webhook/validate", "/webhook/simulate"):
                body = _post(client, path, case.payload, headers, "rejection", expected_status=422)
                try:
                    matched = set(body) == {"detail"} and _issue_keys(body["detail"], response=True) == case.issues
                except RehearsalError:
                    matched = False
                if not matched:
                    raise RehearsalError(f"{path}: validation issue mismatch.",
                                         reason="validation_issue_mismatch", stage=path.rsplit("/", 1)[-1])
            results.append({"request_id": request_id, "status": "rejected", "http_status": 422,
                            "issue_count": sum(case.issues.values())})
            continue
        payload, platform, expected = case
        engine = platform.lower()
        if isinstance(payload, dict):
            payload = json.dumps(payload, allow_nan=False).encode("utf-8")
        validation = _post(client, "/webhook/validate", payload, headers, engine)
        if validation != {"status": "valid", "engine": engine}:
            raise RehearsalError(f"{platform}: unexpected validation acknowledgement.",
                                 reason="validation_acknowledgement_mismatch", stage="validate")
        ack = _post(client, "/webhook/simulate", payload, headers, engine)
        _validate_simulation_acknowledgement(ack, platform, platform)
        details = ack.get("details")
        mismatched = [field for field, value in expected.items()
                      if type(details.get(field)) is not type(value) or details[field] != value]
        if mismatched:
            raise RehearsalError(f"{platform}: simulated intent mismatch: {', '.join(mismatched)}.",
                                 reason="intent_mismatch", stage="simulate", fields=mismatched)
        results.append({"request_id": request_id, "status": "simulated", "platform": platform,
                        "details": dict(expected)})
    return results


def _validate_simulation_acknowledgement(body, label, expected_platform=None):
    """Use the archive readers' strict intent contract for all relay workflows."""
    import quote_report
    import reconciliation_report

    platform = body.get("platform")
    if (platform not in ("MT5", "Solana") or
            (expected_platform is not None and platform != expected_platform)):
        raise RehearsalError(f"{label}: unexpected simulation acknowledgement.",
                             reason="simulation_acknowledgement_mismatch", stage="simulate")
    try:
        raw = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if platform == "MT5":
            reconciliation_report._simulation_context(raw)
        else:
            quote_report._simulation_context(raw)
    except (ValueError, RecursionError, OverflowError):
        raise RehearsalError(f"{label}: unexpected simulation acknowledgement.",
                             reason="simulation_acknowledgement_mismatch", stage="simulate") from None


def capture_simulation(client, key, payload):
    """Capture the actual simulated acknowledgement for an archived alert."""
    headers = {"X-Wedge-Key": key, "X-Wedge-Request-ID": f"capture-{uuid4().hex}",
               "Content-Type": "application/json"}
    validation = _post(client, "/webhook/validate", payload, headers, "capture")
    platform = next((name for _, name, _ in _CASES
                     if validation == {"status": "valid", "engine": name.lower()}), None)
    if platform is None:
        raise RehearsalError("Capture: unexpected validation acknowledgement.")
    ack = _post(client, "/webhook/simulate", payload, headers, "capture")
    _validate_simulation_acknowledgement(ack, "Capture", platform)
    return ack


def inspect_alert(client, key, payload):
    """Preview one raw alert using the local simulation route, without expectations."""
    headers = {"X-Wedge-Key": key, "X-Wedge-Request-ID": f"inspect-{uuid4().hex}",
               "Content-Type": "application/json"}
    status, body = _post_result(client, "/webhook/simulate", payload, headers,
                                "inspect", (200, 400, 422))
    if status == 422:
        if set(body) != {"detail"}:
            raise RehearsalError("Inspect: unexpected validation response.")
        _issue_keys(body["detail"], response=True)
        return {"status": "rejected", "http_status": status,
                "issues": [{"loc": issue["loc"], "type": issue["type"]}
                           for issue in body["detail"]]}
    if status == 400:
        if set(body) != {"detail"} or not isinstance(body["detail"], str):
            raise RehearsalError("Inspect: unexpected invalid-body response.")
        return {"status": "rejected", "http_status": status,
                "error": body["detail"]}
    _validate_simulation_acknowledgement(body, "Inspect")
    platform = body["platform"]
    template = next((fields for _, name, fields in _CASES if name == platform), None)
    details = body["details"]
    if any(type(details.get(field)) is not type(sample) for field, sample in template.items()):
        raise RehearsalError("Inspect: unexpected simulation acknowledgement.")
    return {"status": "simulated", "http_status": status, "platform": platform,
            "details": {field: details[field] for field in template}}


def draft_expectation(client, key, payload):
    """Project current offline behavior into a private, reviewable fixture."""
    report = inspect_alert(client, key, payload)
    if report["status"] == "simulated":
        return {"platform": report["platform"], "details": report["details"]}
    if report["http_status"] == 422:
        return {"issues": report["issues"]}
    for reason, message in _BODY_ERRORS.items():
        if report["error"] == message:
            return {"body_error": reason}
    raise RehearsalError("Cannot draft an expectation for an unknown body rejection.")


def inspect_batch(client, key, alert_files):
    """Inspect each original file in argument order, retaining every outcome."""
    results = []
    counts = Counter()
    for index, alert_file in enumerate(alert_files, 1):
        try:
            result = inspect_alert(client, key, _read_fixture(alert_file, "Alert"))
        except RehearsalError as exc:
            result = {"status": "failed", "error": str(exc)}
        counts[result["status"]] += 1
        results.append({"index": index, **result})
    return {"status": "needs_review" if counts["rejected"] or counts["failed"] else "passed",
            "simulated": counts["simulated"], "rejected": counts["rejected"],
            "failed": counts["failed"], "alerts": results}


def inspection_summary(report):
    """Project a batch into shareable triage metadata, never raw intent or diagnostics."""
    fields = {"engine", "symbol", "action", "volume", "slippage", "magic_number"}
    alerts = []
    for result in report["alerts"]:
        status = result["status"]
        row = {"index": result["index"], "status": status}
        if status == "simulated":
            row.update(http_status=200, platform=result["platform"])
        elif status == "rejected":
            row["http_status"] = result["http_status"]
            if result["http_status"] == 422:
                # Only known schema field names are safe to publish; never copy locations or messages.
                issues = result["issues"]
                row["reason"] = "validation_rejected"
                row["issue_count"] = len(issues)
                row["fields"] = sorted({loc[1] for issue in issues if
                                        len(loc := issue["loc"]) == 2 and loc[0] == "body"
                                        and loc[1] in fields})
            else:
                row["reason"] = next((name for name, message in _BODY_ERRORS.items()
                                      if result["error"] == message), "body_rejected")
        else:
            row["reason"] = "inspection_failed"
        alerts.append(row)
    return {"report_format": "redacted_inspection_summary",
            **{name: report[name] for name in ("status", "simulated", "rejected", "failed")},
            "alerts": alerts}


def write_inspection_csv(report, stream):
    """Export the redacted inspection projection, not private fixture results."""
    columns = ("index", "status", "http_status", "platform", "reason", "issue_count", "fields")
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for alert in report["alerts"]:
        row = {field: alert.get(field) for field in columns}
        row["fields"] = ";".join(alert.get("fields", []))
        writer.writerow(row)


def compare_alerts(client, key, alert_files):
    """Compare two valid alerts using the current normalized simulation intent."""
    report = inspect_batch(client, key, alert_files)
    report["mismatched_fields"] = None
    if report["status"] != "passed":
        return report
    before, after = report["alerts"]
    if before["platform"] != after["platform"]:
        mismatches = ["platform"]
    else:
        mismatches = sorted(field for field, value in before["details"].items()
                            if value != after["details"][field])
    report["status"] = "mismatched" if mismatches else "matched"
    report["mismatched_fields"] = mismatches
    return report


def _comparison_case(client, key, paths, index):
    report = compare_alerts(client, key, paths)
    case = {"index": index, "status": report["status"],
            "mismatched_fields": report["mismatched_fields"],
            "before_status": report["alerts"][0]["status"],
            "after_status": report["alerts"][1]["status"]}
    if report["status"] == "needs_review":
        # Reuse the inspector's allowlisted projection, not private response details.
        case["review_sides"] = {
            side: {key: value for key, value in row.items() if key != "index"}
            for side, row in zip(("before", "after"), inspection_summary(report)["alerts"])
            if row["status"] != "simulated"
        }
    return case


def compare_pair_summary(client, key, paths):
    """Use the redacted manifest report contract for one explicit pair."""
    case = _comparison_case(client, key, paths, 1)
    counts = dict.fromkeys(("matched", "mismatched", "needs_review"), 0)
    counts[case["status"]] = 1
    return {"status": case["status"], "counts": counts, "pairs": [case],
            "transport": "in_process"}


def load_comparison_manifest(manifest_file):
    """Validate the bounded manifest before opening the offline client."""
    try:
        path = Path(manifest_file).resolve(strict=True)
        text = decode_json_wire_text(_read_fixture(path, "Comparison manifest"))
        if exceeds_json_depth(text, 64) or exceeds_json_integer_digits(text, 640):
            raise ValueError
        entries = json.loads(text, object_pairs_hook=_unique_object)
    except (OSError, ValueError, RuntimeError):
        raise RehearsalError("Comparison manifest must be unambiguous UTF-8 JSON (up to 16 KiB).") from None
    if not isinstance(entries, list) or not 1 <= len(entries) <= _MAX_SUITE_CASES:
        raise RehearsalError(f"Comparison manifest must contain 1 to {_MAX_SUITE_CASES} pairs.")
    for index, entry in enumerate(entries, 1):
        if (not isinstance(entry, dict) or set(entry) != {"before", "after"}
                or any(not isinstance(value, str) or not value for value in entry.values())):
            raise RehearsalError(f"Comparison pair {index}: expected before and after file paths.")
    return path.parent, entries


def compare_manifest(client, key, root, entries):
    """Compare every pair; keep only outcome metadata in the aggregate report."""
    counts = dict.fromkeys(("matched", "mismatched", "needs_review"), 0)
    pairs = []
    for index, entry in enumerate(entries, 1):
        case = {"index": index, "status": "needs_review", "mismatched_fields": None}
        paths = []
        invalid_sides = []
        for side in ("before", "after"):
            try:
                paths.append(_suite_fixture(root, entry[side]))
            except RehearsalError:
                invalid_sides.append(side)
        if invalid_sides:
            case["invalid_fixture_sides"] = invalid_sides
            case["review_sides"] = {
                side: {"status": "failed", "reason": "invalid_fixture"} for side in invalid_sides
            }
        else:
            case = _comparison_case(client, key, paths, index)
        counts[case["status"]] += 1
        pairs.append(case)
    status = ("needs_review" if counts["needs_review"] else
              "mismatched" if counts["mismatched"] else "matched")
    return {"status": status, "counts": counts, "pairs": pairs, "transport": "in_process"}


def write_comparison_csv(report, stream):
    """Export only the redacted comparison projection, in input order."""
    columns = ("index", "status", "mismatched_fields", "before_status", "after_status",
               "before_reason", "after_reason", "before_http_status", "after_http_status",
               "before_issue_count", "after_issue_count", "before_fields", "after_fields")
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for pair in report["pairs"]:
        row = {"index": pair["index"], "status": pair["status"],
               "mismatched_fields": ";".join(pair["mismatched_fields"] or [])}
        for side in ("before", "after"):
            detail = pair.get("review_sides", {}).get(side, {})
            row[f"{side}_status"] = pair.get(f"{side}_status", detail.get("status"))
            for field in ("reason", "http_status", "issue_count"):
                row[f"{side}_{field}"] = detail.get(field)
            row[f"{side}_fields"] = ";".join(detail.get("fields", []))
        writer.writerow(row)


def comparison_junit_report(report=None):
    """Publish migration outcomes without paths, alert values or diagnostics."""
    name = "relay-comparison"
    if report is None:
        root = ET.Element("testsuite", name=name, tests="1", failures="0", errors="1")
        case = ET.SubElement(root, "testcase", classname=name, name="comparison-setup")
        ET.SubElement(case, "error", message="Comparison could not run.")
    else:
        counts = report["counts"]
        root = ET.Element("testsuite", name=name, tests=str(len(report["pairs"])),
                          failures=str(counts["mismatched"]), errors=str(counts["needs_review"]))
        for pair in report["pairs"]:
            case = ET.SubElement(root, "testcase", classname=name, name=f"pair-{pair['index']:02d}")
            if pair["status"] == "mismatched":
                ET.SubElement(case, "failure", message="Normalized relay intent changed.")
            elif pair["status"] == "needs_review":
                ET.SubElement(case, "error", message="Pair could not be compared; review private fixtures.")
    return ET.tostring(root, encoding="unicode")


def rehearse_suite(client, key, cases, *, diagnostics=False):
    """Return all named outcomes, even when an individual case fails."""
    if not key:
        raise RehearsalError("Set WEDGE_API_KEY to the local server's configured key.")
    results = []
    failed = 0
    for name, case in cases:
        try:
            result, = rehearse(client, key, (case,))
        except RehearsalError as exc:
            failed += 1
            result = {"status": "failed", "error": str(exc)}
            if diagnostics:
                result["failure_detail"] = redacted_failure_diagnostic(exc.diagnostic)
        results.append({"case": name, **result})
    return {"status": "failed" if failed else "passed", "passed": len(results) - failed,
            "failed": failed, "alerts": results}


def junit_report(report=None, *, diagnostics=False):
    """Render suite outcomes without fixture names, request IDs or alert values."""
    if report is None:
        root = ET.Element("testsuite", name="relay-rehearsal", tests="1", failures="0", errors="1")
        case = ET.SubElement(root, "testcase", classname="relay-rehearsal", name="suite-setup")
        ET.SubElement(case, "error", message="Suite could not run; inspect the private JSON diagnostic.")
    else:
        alerts = report["alerts"]
        root = ET.Element("testsuite", name="relay-rehearsal", tests=str(len(alerts)),
                          failures=str(report["failed"]), errors="0")
        for index, result in enumerate(alerts, 1):
            case = ET.SubElement(root, "testcase", classname="relay-rehearsal",
                                 name=f"case-{index:02d}")
            if result["status"] == "failed":
                if diagnostics:
                    detail = redacted_failure_diagnostic(result.get("failure_detail"))
                    parts = [detail["reason"]]
                    if detail["stage"] is not None:
                        parts.append(f"stage={detail['stage']}")
                    if "http_status" in detail:
                        parts.append(f"http_status={detail['http_status']}")
                    if detail.get("fields"):
                        parts.append("fields=" + ",".join(detail["fields"]))
                    ET.SubElement(case, "failure", type=detail["reason"], message="; ".join(parts))
                else:
                    ET.SubElement(case, "failure",
                                  message="Relay expectation did not match; inspect the private JSON report.")
    return ET.tostring(root, encoding="unicode")


@contextmanager
def _in_process_client():
    """Use the actual ASGI ingress with disposable credentials and no network."""
    from secrets import token_urlsafe
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    key = token_urlsafe(32)
    # This standalone CLI must never inherit execution or notification settings.
    with patch.dict(os.environ, {
        "WEDGE_API_KEY": key, "WEDGE_ENABLE_LIVE_MT5": "0",
        "WEDGE_ENABLE_SOLANA_QUOTES": "0", "DISCORD_WEBHOOK_URL": "",
        "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "",
    }):
        import app as webhook

        # Also isolate an app already imported by the caller (e.g. unit tests).
        with patch.multiple(webhook, API_KEY=key, DISCORD_WEBHOOK_URL="",
                            TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID=""):
            with TestClient(webhook.app, follow_redirects=False) as client:
                yield client, key


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, help="Local server port (default: 8000).")
    parser.add_argument("--preflight", action="store_true",
                        help="Check liveness, readiness and simulated adapter modes without sending an alert.")
    parser.add_argument("--check-auth", action="store_true",
                        help="With --preflight, verify credential rejection on safe endpoints.")
    parser.add_argument("--check-framing", action="store_true",
                        help="With --preflight, verify media, encoding, framing and upload-limit rejection.")
    parser.add_argument("--in-process", action="store_true",
                        help="Exercise the local ASGI app without a server or API key.")
    parser.add_argument("--alert-file", help="Raw JSON alert to validate and simulate.")
    parser.add_argument("--expect-file", help="JSON expected normalized intent or HTTP 422 issues.")
    parser.add_argument("--suite-file", help="JSON manifest of named alert/expectation file pairs.")
    parser.add_argument("--archive-manifest", help="Rehearse original alerts against saved simulation or rejection evidence without drafting files.")
    parser.add_argument("--archive-files", nargs=2, metavar=("ALERT", "ACK"),
                        help="Rehearse one archived alert and saved acknowledgement without drafting files.")
    parser.add_argument("--case-files", nargs=2, metavar=("ALERT", "EXPECT"),
                        help="Run a single alert/expectation pair with suite reporting, without a manifest.")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--junit", action="store_true",
                        help="Emit a redacted JUnit XML report (suite or comparison).")
    output.add_argument("--comparison-csv", action="store_true",
                        help="Emit redacted migration comparison rows as CSV.")
    output.add_argument("--inspect-csv", action="store_true",
                        help="Emit redacted raw-alert inspection rows as CSV.")
    parser.add_argument("--diagnostics", action="store_true",
                        help="Include stable failure categories in suite JSON or redacted JUnit.")
    parser.add_argument("--inspect-alert-file", action="append",
                        help="Preview raw alerts (in-process, or explicit loopback port with --inspect-summary).")
    parser.add_argument("--inspect-summary", action="store_true",
                        help="Emit redacted inspection triage metadata without alert values.")
    parser.add_argument("--compare-alert-files", nargs=2, metavar=("BEFORE", "AFTER"),
                        help="Compare two raw alerts (in-process or explicit loopback port; HTTP output is redacted).")
    parser.add_argument("--compare-manifest", help="Compare before/after alert pairs (in-process or explicit loopback port).")
    parser.add_argument("--capture-alert-file", help="Archived raw alert to capture as a simulated acknowledgement.")
    parser.add_argument("--draft-expectation-file", help="Raw alert to turn into a private expectation draft (in-process only).")
    parser.add_argument("--output-file", help="New UTF-8 file (capture or expectation draft mode).")
    args = parser.parse_args(argv)
    archive_mode = args.archive_manifest is not None or args.archive_files is not None
    suite_mode = any(value is not None for value in (args.suite_file, args.case_files)) or archive_mode
    if archive_mode:
        if args.archive_manifest is not None and args.archive_files is not None:
            parser.error("--archive-manifest and --archive-files are mutually exclusive")
        if not args.in_process and args.port is None:
            parser.error("Archive rehearsal requires --in-process or an explicit loopback --port")
        if args.preflight or any(value is not None for value in (
                args.alert_file, args.expect_file, args.suite_file, args.case_files,
                args.inspect_alert_file, args.compare_alert_files, args.compare_manifest,
                args.capture_alert_file, args.draft_expectation_file, args.output_file)):
            parser.error("Archive rehearsal cannot be combined with other alert operations")
    if args.comparison_csv and not (args.compare_manifest or args.compare_alert_files):
        parser.error("--comparison-csv requires --compare-manifest or --compare-alert-files")
    if args.diagnostics and not suite_mode:
        parser.error("--diagnostics requires a suite, case or archive rehearsal")
    if args.case_files is not None:
        if args.preflight or any(value is not None for value in (
                args.alert_file, args.expect_file, args.suite_file, args.inspect_alert_file,
                args.compare_alert_files, args.compare_manifest, args.capture_alert_file,
                args.draft_expectation_file, args.output_file)):
            parser.error("--case-files cannot be combined with other alert operations")
    if args.draft_expectation_file is not None:
        if not args.in_process or not args.output_file:
            parser.error("--draft-expectation-file requires --in-process and --output-file")
        if args.preflight or args.junit or any(value is not None for value in (
                args.alert_file, args.expect_file, args.suite_file, args.inspect_alert_file,
                args.compare_alert_files, args.compare_manifest, args.capture_alert_file)):
            parser.error("--draft-expectation-file cannot be combined with other alert operations")
    if (args.inspect_summary or args.inspect_csv) and args.inspect_alert_file is None:
        parser.error("Inspection output requires --inspect-alert-file")
    if args.check_auth and not args.preflight:
        parser.error("--check-auth requires --preflight")
    if args.check_framing and not args.preflight:
        parser.error("--check-framing requires --preflight")
    if args.junit and not (suite_mode or args.compare_manifest or args.compare_alert_files):
        parser.error("--junit requires a suite, case, archive or comparison rehearsal")
    if args.preflight and any(value is not None for value in (
            args.alert_file, args.expect_file, args.suite_file, args.capture_alert_file,
            args.inspect_alert_file, args.compare_alert_files, args.output_file)):
        parser.error("--preflight cannot be combined with alert, suite, inspection, comparison or capture fixtures")
    if args.compare_manifest is not None:
        if not args.in_process and args.port is None:
            parser.error("--compare-manifest requires --in-process or an explicit loopback --port")
        if args.preflight or any(value is not None for value in (
                args.alert_file, args.expect_file, args.suite_file, args.inspect_alert_file,
                args.compare_alert_files, args.capture_alert_file, args.output_file)):
            parser.error("--compare-manifest cannot be combined with other alert operations")
    if args.compare_alert_files is not None:
        if not args.in_process and args.port is None:
            parser.error("--compare-alert-files requires --in-process or an explicit loopback --port")
        if any(value is not None for value in (args.alert_file, args.expect_file,
                args.suite_file, args.inspect_alert_file, args.capture_alert_file, args.output_file)):
            parser.error("--compare-alert-files cannot be combined with other alert operations")
    if args.inspect_alert_file is not None:
        if len(args.inspect_alert_file) > _MAX_SUITE_CASES:
            parser.error(f"--inspect-alert-file accepts at most {_MAX_SUITE_CASES} files")
        if not args.in_process and not ((args.inspect_summary or args.inspect_csv) and args.port is not None):
            parser.error("--inspect-alert-file requires --in-process or redacted output with an explicit loopback --port")
        if any(value is not None for value in (args.alert_file, args.expect_file,
                args.suite_file, args.capture_alert_file, args.output_file)):
            parser.error("--inspect-alert-file cannot be combined with rehearsal or capture fixtures")
    if args.capture_alert_file:
        if not args.in_process or not args.output_file:
            parser.error("--capture-alert-file requires --in-process and --output-file")
        if args.alert_file or args.expect_file or args.suite_file:
            parser.error("--capture-alert-file cannot be combined with rehearsal fixtures")
    elif args.output_file and args.draft_expectation_file is None:
        parser.error("--output-file requires --capture-alert-file or --draft-expectation-file")
    if args.in_process and args.port is not None:
        parser.error("--in-process cannot be combined with --port")
    port = args.port if args.port is not None else 8000
    if not 1 <= port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if bool(args.alert_file) != bool(args.expect_file):
        parser.error("--alert-file and --expect-file must be supplied together")
    if args.suite_file and args.alert_file:
        parser.error("--suite-file cannot be combined with --alert-file or --expect-file")
    try:
        if args.preflight:
            if args.in_process:
                with _in_process_client() as (client, key):
                    report = preflight(client, key, check_auth=args.check_auth,
                                       check_framing=args.check_framing)
                report["transport"] = "in_process"
            else:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0,
                                  follow_redirects=False, trust_env=False) as client:
                    report = preflight(client, os.getenv("WEDGE_API_KEY", ""), check_auth=args.check_auth,
                                       check_framing=args.check_framing)
                report["transport"] = "local_http"
            print(json.dumps(report, indent=2))
            return 0 if report["status"] == "passed" else 1
        if args.compare_manifest is not None:
            root, entries = load_comparison_manifest(args.compare_manifest)
            if args.in_process:
                with _in_process_client() as (client, key):
                    report = compare_manifest(client, key, root, entries)
            else:
                key = os.getenv("WEDGE_API_KEY", "")
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0,
                                  follow_redirects=False, trust_env=False) as client:
                    if preflight(client, key)["status"] != "passed":
                        raise RehearsalError("Comparison requires both adapters in simulation mode.")
                    report = compare_manifest(client, key, root, entries)
                report["transport"] = "local_http"
            if args.comparison_csv:
                write_comparison_csv(report, sys.stdout)
            else:
                print(comparison_junit_report(report) if args.junit else json.dumps(report, indent=2, allow_nan=False))
            return {"matched": 0, "mismatched": 2, "needs_review": 1}[report["status"]]
        if args.compare_alert_files is not None:
            if args.in_process:
                with _in_process_client() as (client, key):
                    compare = compare_pair_summary if (args.junit or args.comparison_csv) else compare_alerts
                    report = compare(client, key, args.compare_alert_files)
                report["transport"] = "in_process"
            else:
                key = os.getenv("WEDGE_API_KEY", "")
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0,
                                  follow_redirects=False, trust_env=False) as client:
                    if preflight(client, key)["status"] != "passed":
                        raise RehearsalError("Comparison requires both adapters in simulation mode.")
                    report = compare_pair_summary(client, key, args.compare_alert_files)
                report["transport"] = "local_http"
            if args.comparison_csv:
                write_comparison_csv(report, sys.stdout)
            else:
                print(comparison_junit_report(report) if args.junit else json.dumps(report, indent=2, allow_nan=False))
            return {"matched": 0, "mismatched": 2, "needs_review": 1}[report["status"]]
        if args.inspect_alert_file is not None:
            if not args.in_process:
                key = os.getenv("WEDGE_API_KEY", "")
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0,
                                  follow_redirects=False, trust_env=False) as client:
                    if preflight(client, key)["status"] != "passed":
                        raise RehearsalError("Inspection requires both adapters in simulation mode.")
                    report = inspection_summary(inspect_batch(client, key, args.inspect_alert_file))
                report["transport"] = "local_http"
            elif args.inspect_summary or args.inspect_csv:
                with _in_process_client() as (client, key):
                    report = inspection_summary(inspect_batch(client, key, args.inspect_alert_file))
            elif len(args.inspect_alert_file) == 1:
                payload = _read_fixture(args.inspect_alert_file[0], "Alert")
                with _in_process_client() as (client, key):
                    report = inspect_alert(client, key, payload)
            else:
                with _in_process_client() as (client, key):
                    report = inspect_batch(client, key, args.inspect_alert_file)
            if args.in_process:
                report["transport"] = "in_process"
            if args.inspect_csv:
                write_inspection_csv(report, sys.stdout)
            else:
                print(json.dumps(report, indent=2, allow_nan=False))
            return 0 if report["status"] in ("simulated", "passed") else 1
        if args.draft_expectation_file is not None:
            payload = _read_fixture(args.draft_expectation_file, "Alert")
            with _in_process_client() as (client, key):
                draft = draft_expectation(client, key, payload)
            try:
                encoded = (json.dumps(draft, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
                if len(encoded) > _MAX_FIXTURE_BYTES:
                    raise RehearsalError("Draft exceeds the expectation fixture size limit.")
                with Path(args.output_file).open("xb") as file:
                    file.write(encoded)
            except (OSError, ValueError):
                raise RehearsalError("Cannot create new expectation draft file.") from None
            return 0
        if args.capture_alert_file:
            payload = _read_fixture(args.capture_alert_file, "Alert")
            with _in_process_client() as (client, key):
                ack = capture_simulation(client, key, payload)
            try:
                encoded = (json.dumps(ack, indent=2, allow_nan=False) + "\n").encode("utf-8")
                with Path(args.output_file).open("xb") as file:
                    file.write(encoded)
            except (OSError, ValueError):
                raise RehearsalError("Cannot create new acknowledgement file.") from None
            return 0
        cases = (load_archive_suite(args.archive_manifest) if args.archive_manifest is not None else
                 load_archive_case(*args.archive_files) if args.archive_files is not None else
                 [("single-case", load_custom_case(*args.case_files))] if args.case_files is not None else
                 load_suite(args.suite_file) if args.suite_file is not None else
                 (load_custom_case(args.alert_file, args.expect_file),) if args.alert_file else _CASES)
        if args.in_process:
            with _in_process_client() as (client, key):
                report = (rehearse_suite(client, key, cases, diagnostics=args.diagnostics) if suite_mode else
                          {"status": "passed", "alerts": rehearse(client, key, cases)})
            report["transport"] = "in_process"
        else:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0,
                              follow_redirects=False, trust_env=False) as client:
                key = os.getenv("WEDGE_API_KEY", "")
                if archive_mode and preflight(client, key)["status"] != "passed":
                    raise RehearsalError("Archive rehearsal requires both adapters in simulation mode.")
                report = (rehearse_suite(client, key, cases, diagnostics=args.diagnostics) if suite_mode else
                          {"status": "passed", "alerts": rehearse(client, key, cases)})
            if args.case_files is not None or archive_mode:
                report["transport"] = "local_http"
    except RehearsalError as exc:
        if args.junit:
            print(comparison_junit_report() if (args.compare_manifest is not None or
                                               args.compare_alert_files is not None) else junit_report())
        else:
            print(f"Rehearsal failed: {exc}", file=sys.stderr)
        return 1
    print(junit_report(report, diagnostics=args.diagnostics) if args.junit else json.dumps(report, indent=2))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
