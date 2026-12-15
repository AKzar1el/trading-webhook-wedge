import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as webhook
import fastapi.testclient  # Load optional dependency before capturing CLI stderr.
import httpx
from archive_report import main
from relay_rehearsal import main as rehearsal_main


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ArchiveExpectationDraftTests(unittest.TestCase):
    def test_direct_archive_pair_rehearses_saved_evidence_without_output_files(self):
        archive = EXAMPLES / "archive"
        relay = EXAMPLES / "relay"
        solana = json.loads((relay / "solana-buy.expected.json").read_bytes())
        solana["status"] = "simulated"
        solana["details"]["comment"] = "private comment"
        cases = (
            ((archive / "mt5-alert.json").read_bytes(), (archive / "mt5-simulated.json").read_bytes(), 0),
            ((relay / "solana-buy.json").read_bytes(), json.dumps(solana).encode(), 0),
            ((archive / "mt5-rejected-alert.json").read_bytes(), (archive / "mt5-rejected-ack.json").read_bytes(), 0),
            (b"\xff", b'{"detail":"Webhook body must be UTF-8 JSON without a BOM."}', 0),
            ((archive / "mt5-changed-alert.json").read_bytes(), (archive / "mt5-simulated.json").read_bytes(), 1),
        )
        for payload, saved, expected in cases:
            with self.subTest(expected=expected, payload=payload[:30]), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                alert, ack = root / "private-alert.json", root / "private-ack.json"
                alert.write_bytes(payload)
                ack.write_bytes(saved)
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = rehearsal_main(["--in-process", "--archive-files", str(alert), str(ack), "--diagnostics"])
                self.assertEqual((code, stderr.getvalue()), (expected, ""))
                report = json.loads(stdout.getvalue())
                self.assertEqual((report["passed"], report["failed"]), (1 - expected, expected))
                self.assertEqual(report["alerts"][0]["case"], "case-01")
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()},
                                 {alert.name: payload, ack.name: saved})

    def test_direct_archive_pair_rejects_unsupported_evidence_before_requests(self):
        archive = EXAMPLES / "archive"
        for name in ("mt5-unknown.json", "solana-quote.json", "invalid-ack.json", "missing-file.json"):
            with self.subTest(name=name), patch("relay_rehearsal._in_process_client") as client:
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = rehearsal_main(["--in-process", "--archive-files",
                                           str(archive / "mt5-alert.json"), str(archive / name)])
                self.assertEqual((code, stdout.getvalue()), (1, ""))
                self.assertNotIn(name, stderr.getvalue())
                client.assert_not_called()

    def test_direct_archive_pair_requires_explicit_mode_and_excludes_other_operations(self):
        for options in ([], ["--in-process", "--archive-manifest", "manifest.json"],
                        ["--in-process", "--preflight"], ["--in-process", "--output-file", "out.json"],
                        ["--in-process", "--case-files", "alert.json", "expected.json"]):
            with self.subTest(options=options), patch("relay_rehearsal.load_archive_case") as loader, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                rehearsal_main(["--archive-files", "alert.json", "ack.json", *options])
            self.assertEqual(exc.exception.code, 2)
            loader.assert_not_called()

    def test_direct_archive_pair_over_disposable_loopback_pass_and_drift(self):
        archive = EXAMPLES / "archive"
        env = {**os.environ, "WEDGE_API_KEY": "synthetic-test-key",
               "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
               "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}
        for name, expected in (("mt5-alert.json", 0), ("mt5-changed-alert.json", 1)):
            with self.subTest(name=name):
                result = subprocess.run(
                    [sys.executable, "-B", str(EXAMPLES.parent / "local_relay_smoke.py"),
                     "--archive-files", str(archive / name), str(archive / "mt5-simulated.json"), "--diagnostics"],
                    cwd=EXAMPLES.parent, env=env, capture_output=True, text=True, timeout=60, check=False,
                )
                self.assertEqual((result.returncode, result.stderr), (expected, ""))
                report = json.loads(result.stdout)
                self.assertEqual((report["transport"], report["preflight"]), ("local_http", "passed"))
                self.assertEqual((report["suite_passed"], report["suite_failed"]), (1 - expected, expected))
                self.assertEqual(report["failed_cases"], [1] if expected else [])
                if expected:
                    self.assertEqual(report["failure_details"][0]["fields"], ["volume"])
                for private in (name, "EURUSD", "synthetic-test-key", "request_id"):
                    self.assertNotIn(private, result.stdout + result.stderr)

    def test_archive_manifest_rehearses_saved_evidence_without_drafting_files(self):
        source = EXAMPLES / "archive" / "rejections.json"
        before = {path.name: path.read_bytes() for path in source.parent.glob("*.json")}
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = rehearsal_main(["--in-process", "--archive-manifest", str(source), "--diagnostics"])
        self.assertEqual(code, 1)
        self.assertEqual(stderr.getvalue(), "")
        report = json.loads(stdout.getvalue())
        self.assertEqual((report["passed"], report["failed"]), (2, 1))
        self.assertEqual([case["case"] for case in report["alerts"]],
                         ["case-01", "case-02", "case-03"])
        self.assertEqual(report["alerts"][1]["status"], "failed")
        self.assertEqual(before, {path.name: path.read_bytes() for path in source.parent.glob("*.json")})

    def test_archive_manifest_rejects_missing_ambiguous_or_quote_evidence_before_requests(self):
        for filename in ("missing.json", "correlation-reuse.json", "clean.json"):
            with self.subTest(filename=filename), patch("relay_rehearsal._in_process_client") as client:
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = rehearsal_main(["--in-process", "--archive-manifest",
                                           str(EXAMPLES / "archive" / filename)])
                self.assertEqual(code, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("Manifest case", stderr.getvalue())
                client.assert_not_called()

    def test_archive_manifest_rehearses_over_disposable_loopback(self):
        root = EXAMPLES.parent
        env = {**os.environ, "WEDGE_API_KEY": "synthetic-test-key",
               "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
               "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}
        result = subprocess.run(
            [sys.executable, "-B", str(root / "local_relay_smoke.py"), "--archive-manifest",
             str(EXAMPLES / "archive" / "rejections.json"), "--diagnostics"],
            cwd=root, env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual((report["transport"], report["preflight"]), ("local_http", "passed"))
        self.assertEqual((report["suite_passed"], report["suite_failed"], report["failed_cases"]), (2, 1, [2]))
        self.assertEqual(report["failure_details"][0]["index"], 2)
        for private in ("changed-validation", "EURUSD", "synthetic-test-key", "request_id"):
            self.assertNotIn(private, result.stdout + result.stderr)

    def run_draft(self, source, output, *options):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("archive_report._in_process_client") as client, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--draft-expectation-from-ack", str(source),
                         "--output-file", str(output), *options])
        client.assert_not_called()
        return code, stdout.getvalue(), stderr.getvalue()

    def rehearse(self, alert, expectation):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(webhook, "execute_mt5_order") as mt5, \
                patch.object(webhook, "execute_solana_swap", new_callable=AsyncMock) as solana, \
                patch.object(webhook, "notify_safely", new_callable=AsyncMock) as notify, \
                patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("network prohibited")), \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("network prohibited")), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = rehearsal_main(["--in-process", "--case-files", str(alert), str(expectation), "--diagnostics"])
        mt5.assert_not_called()
        solana.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")
        return code, json.loads(stdout.getvalue())

    def test_saved_simulation_and_rejections_create_usable_expectations(self):
        mt5 = (EXAMPLES / "archive" / "mt5-simulated.json").read_bytes()
        solana_expected = json.loads((EXAMPLES / "relay" / "solana-buy.expected.json").read_bytes())
        solana = json.dumps({"status": "simulated", "platform": "Solana", "details": {
            **solana_expected["details"], "comment": "private comment"}}).encode()
        rejection = (EXAMPLES / "archive" / "mt5-rejected-ack.json").read_bytes()
        body_guard = b'{"detail":"Webhook body must be UTF-8 JSON without a BOM."}'
        cases = (
            (mt5, (EXAMPLES / "archive" / "mt5-alert.json").read_bytes()),
            (solana, (EXAMPLES / "relay" / "solana-buy.json").read_bytes()),
            (rejection, (EXAMPLES / "archive" / "mt5-rejected-alert.json").read_bytes()),
            (body_guard, b"\xff"),
        )
        for saved, alert in cases:
            with self.subTest(saved=saved[:30]), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, raw, output = (root / name for name in ("saved.json", "alert.json", "draft.json"))
                source.write_bytes(saved)
                raw.write_bytes(alert)
                self.assertEqual(self.run_draft(source, output), (0, "", ""))
                self.assertNotIn("comment", output.read_text(encoding="utf-8"))
                self.assertNotIn('"msg"', output.read_text(encoding="utf-8"))
                self.assertEqual(source.read_bytes(), saved)
                self.assertEqual(raw.read_bytes(), alert)
                code, report = self.rehearse(raw, output)
                self.assertEqual(code, 0)
                self.assertEqual(report["passed"], 1)
                original = output.read_bytes()
                self.assertEqual(self.run_draft(source, output)[0], 1)
                self.assertEqual(output.read_bytes(), original)

    def test_saved_values_are_not_replaced_with_current_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, alert, output = (root / name for name in ("saved.json", "alert.json", "draft.json"))
            source.write_bytes((EXAMPLES / "archive" / "mt5-simulated.json").read_bytes())
            alert.write_bytes((EXAMPLES / "archive" / "mt5-changed-alert.json").read_bytes())
            self.assertEqual(self.run_draft(source, output), (0, "", ""))
            self.assertEqual(json.loads(output.read_bytes())["details"]["volume"], 1)
            code, report = self.rehearse(alert, output)
            self.assertEqual(code, 1)
            self.assertEqual(report["failed"], 1)

    def test_invalid_non_simulated_or_oversized_evidence_is_not_promoted(self):
        cases = (
            b"", b" " * 65537, b'{"detail":"private unknown response"}',
            b'{"detail":[]}', b'{"detail":[],"detail":[]}',
            b'{"detail":[{"loc":["body"],"type":"private","msg":1}]}',
            b'{"detail":[{"loc":["body"],"type":"private","msg":"\\ud800"}]}',
            (EXAMPLES / "archive" / "mt5-unknown.json").read_bytes(),
            (EXAMPLES / "archive" / "solana-quote.json").read_bytes(),
            b'{"detail":[{"loc":["body"],"type":"' + b"x" * 17000 + b'","msg":"private"}]}',
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "private-source.json", root / "private-output.json"
            for saved in cases:
                with self.subTest(size=len(saved)):
                    source.write_bytes(saved)
                    code, stdout, stderr = self.run_draft(source, output)
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertNotIn("private", stderr)
                    self.assertFalse(output.exists())
                    self.assertEqual(source.read_bytes(), saved)

    def test_saved_expectation_rehearses_over_disposable_loopback(self):
        project = EXAMPLES.parent
        source = EXAMPLES / "archive" / "mt5-simulated.json"
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "draft.json"
            self.assertEqual(self.run_draft(source, output), (0, "", ""))
            env = {**os.environ, "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                   "WEDGE_API_KEY": "", "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "",
                   "TELEGRAM_CHAT_ID": "", "PYTHONDONTWRITEBYTECODE": "1"}
            for name, expected in (("mt5-alert.json", 0), ("mt5-changed-alert.json", 1)):
                with self.subTest(name=name):
                    result = subprocess.run([sys.executable, "-B", str(project / "local_relay_smoke.py"),
                                             "--case-files", str(EXAMPLES / "archive" / name), str(output)],
                                            cwd=directory, env=env, capture_output=True, text=True,
                                            timeout=60, check=False)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    report = json.loads(result.stdout)
                    if expected:
                        self.assertEqual(report["failed_cases"], [1])
                    else:
                        self.assertEqual(report["suite_passed"], 1)

    def test_incompatible_options_rejected_before_io(self):
        for extra in (["--manifest", "other.json"], ["--missing-ack-alert", "other.json"],
                      ["--review-summary"], ["--review-csv"], ["--review-junit"],
                      ["--require-correlation"], ["--require-clear-review"],
                      ["--detect-validation-drift"], ["ack.json", "alert.json"]):
            with self.subTest(extra=extra), patch("archive_report._in_process_client") as client, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(["--draft-expectation-from-ack", "saved.json", "--output-file", "out.json", *extra])
            self.assertEqual(exc.exception.code, 2)
            client.assert_not_called()

    def run_suite_draft(self, manifest, output):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("archive_report._in_process_client") as client, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--draft-suite-from-archive", str(manifest),
                         "--output-dir", str(output)])
        client.assert_not_called()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_archive_suite_preserves_saved_drift_and_original_bytes(self):
        project = EXAMPLES.parent
        archive = EXAMPLES / "archive"
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "draft"
            self.assertEqual(self.run_suite_draft(archive / "rejections.json", output), (0, "", ""))
            suite = output / "suite.json"
            entries = json.loads(suite.read_bytes())
            self.assertEqual([entry["name"] for entry in entries], ["case-01", "case-02", "case-03"])
            originals = json.loads((archive / "rejections.json").read_bytes())
            for entry, original in zip(entries, originals):
                self.assertEqual((output / entry["alert"]).read_bytes(),
                                 (archive / original["alert"]).read_bytes())
            self.assertEqual(json.loads((output / entries[0]["expect"]).read_bytes()),
                             json.loads((output / entries[1]["expect"]).read_bytes()))
            env = {**os.environ, "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                   "WEDGE_API_KEY": "", "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "",
                   "TELEGRAM_CHAT_ID": "", "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run([sys.executable, "-B", str(project / "local_relay_smoke.py"),
                                     "--suite-file", str(suite), "--diagnostics"],
                                    cwd=directory, env=env, capture_output=True, text=True,
                                    timeout=60, check=False)
            self.assertEqual(result.returncode, 1, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["suite_passed"], 2)
            self.assertEqual(report["failed_cases"], [2])
            before = {path.name: path.read_bytes() for path in output.iterdir()}
            self.assertEqual(self.run_suite_draft(archive / "rejections.json", output)[0], 1)
            self.assertEqual({path.name: path.read_bytes() for path in output.iterdir()}, before)

    def test_archive_suite_rejects_unsupported_or_ambiguous_evidence_before_output(self):
        archive = EXAMPLES / "archive"
        for manifest in ("clean.json", "missing.json", "invalid-ack.json", "correlation-reuse.json",
                         "correlation.json", "mixed.json"):
            with self.subTest(manifest=manifest), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "private-draft"
                code, stdout, stderr = self.run_suite_draft(archive / manifest, output)
                self.assertEqual((code, stdout), (1, ""))
                self.assertNotIn("private-draft", stderr)
                self.assertFalse(output.exists())

    def test_archive_suite_rehearses_all_supported_saved_outcomes(self):
        archive, relay = EXAMPLES / "archive", EXAMPLES / "relay"
        solana = json.loads((relay / "solana-buy.expected.json").read_bytes())
        solana["details"]["comment"] = "synthetic saved acknowledgement"
        saved = (
            ((archive / "mt5-alert.json").read_bytes(), (archive / "mt5-simulated.json").read_bytes()),
            ((relay / "solana-buy.json").read_bytes(), json.dumps({"status": "simulated", **solana}).encode()),
            ((archive / "mt5-rejected-alert.json").read_bytes(), (archive / "mt5-rejected-ack.json").read_bytes()),
            (b"\xff", b'{"detail":"Webhook body must be UTF-8 JSON without a BOM."}'),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entries = []
            for index, (alert, ack) in enumerate(saved):
                alert_name, ack_name = f"alert-{index}", f"ack-{index}"
                (root / alert_name).write_bytes(alert)
                (root / ack_name).write_bytes(ack)
                entries.append({"name": f"private-label-{index}", "alert": alert_name, "ack": ack_name,
                                "correlation": {"request_id": f"private-id-{index}",
                                                "acknowledgement_id": f"private-id-{index}"}})
            manifest, output = root / "archive.json", root / "draft"
            manifest.write_text(json.dumps(entries), encoding="utf-8")
            self.assertEqual(self.run_suite_draft(manifest, output), (0, "", ""))
            suite = output / "suite.json"
            self.assertNotIn(b"private-", suite.read_bytes())
            env = {**os.environ, "WEDGE_ENABLE_LIVE_MT5": "0", "WEDGE_ENABLE_SOLANA_QUOTES": "0",
                   "WEDGE_API_KEY": "", "DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "",
                   "TELEGRAM_CHAT_ID": "", "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run([sys.executable, "-B", str(EXAMPLES.parent / "local_relay_smoke.py"),
                                     "--suite-file", str(suite)], cwd=directory, env=env,
                                    capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["suite_passed"], 4)
            for index, (alert, ack) in enumerate(saved):
                self.assertEqual((root / f"alert-{index}").read_bytes(), alert)
                self.assertEqual((root / f"ack-{index}").read_bytes(), ack)
