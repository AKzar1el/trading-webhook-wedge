# Trading Webhook Wedge 🔗

[![Release](https://img.shields.io/github/v/release/AKzar1el/trading-webhook-wedge)](https://github.com/AKzar1el/trading-webhook-wedge/releases)
[![CI](https://github.com/AKzar1el/trading-webhook-wedge/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/AKzar1el/trading-webhook-wedge/actions/workflows/ci.yml)
[![Stars](https://img.shields.io/github/stars/AKzar1el/trading-webhook-wedge?style=social)](https://github.com/AKzar1el/trading-webhook-wedge/stargazers)

A lightweight, simulation-first webhook bridge ("wedge") designed to link external charting platforms or custom scripts to these adapters:
*   **MetaTrader 5 (MT5)** (via official Python API)
*   **Solana DEX** (simulation and experimental Jupiter quotes only; no signing or execution)

The bridge accepts alerts from TradingView or custom scripts through a trusted relay that supplies the required authentication header. It supports offline simulation without a subscription to a hosted webhook bridge.

## 🛡️ Features
*   **Fail-closed Authentication**: Webhooks require a configured shared secret (`X-Wedge-Key`); missing configuration rejects requests. This is a bearer key, not a cryptographic signature.
*   **Decoupled Architecture**: Easily extendable to other platforms (e.g. Binance, Bybit, dYdX).
*   **Simulation First**: Both adapters simulate by default, including on Windows. Simulation responses never claim that a real trade occurred.

## 🚀 Setup Instructions

### 1. Installation
Clone the repository and use an isolated Python environment. CI tests Python 3.11 and 3.12 on Linux, and Python 3.13 on Windows (including the native MT5 import). The setup instructions describe the current `main` branch; older release tags may not contain the latest hardening.

Linux/macOS (Bash; macOS is not part of the CI matrix):
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
```

Windows (PowerShell):
```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip check
```

### 2. Configure Environment Variables
Set a unique, randomly generated API key. For first-time setup on Bash:
```bash
export WEDGE_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"

# Optional Discord/Telegram notifications (leave empty to disable)
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
export TELEGRAM_BOT_TOKEN="your-telegram-bot-token"
export TELEGRAM_CHAT_ID="your-chat-id"
```

On PowerShell, generate the key with `$env:WEDGE_API_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"`. Store the generated key securely and configure the trusted relay with the same value; reuse it across restarts rather than generating a different key each time. Never commit credentials. Missing or blank keys and the old example values `default-secure-wedge-key` and `your-super-secure-webhook-key` are rejected with HTTP 503 until replaced.

Configured keys must contain only printable ASCII characters without spaces, other whitespace, or commas. This avoids header normalization and ambiguity when an intermediary combines repeated headers. Invalid configuration returns HTTP 503 before reading the webhook body. If an existing key does not meet these requirements, generate a new key and update the trusted relay before accepting webhooks again.

Both adapters default to simulation. The legacy `SOLANA_PRIVATE_KEY` setting is no longer used: the Solana adapter never signs or submits a transaction. The optional `WEDGE_ENABLE_SOLANA_QUOTES=1` enables the existing experimental quote-only path (upstream availability is not guaranteed). Existing MT5 terminal execution now requires the explicit `WEDGE_ENABLE_LIVE_MT5=1` opt-in; enabling it without an available MT5 library fails instead of silently simulating. Both flags require the exact string `1`: unset values, `true`, `yes`, and values with surrounding whitespace leave simulation enabled. Use a demo terminal for testing.

### 3. Run the Webhook Server
Start the FastAPI server:
```bash
uvicorn app:app --host 127.0.0.1 --port 8000
```

Keep MT5 terminal execution in a single server process with one Uvicorn worker. The terminal connection is serialized by a process-local lock, which cannot coordinate separate workers, replicas, or other applications using the same terminal. Do not rely on that lock for durable deduplication or cross-process coordination.

Use `GET /health` for process liveness and `GET /ready` for webhook ingress readiness. The readiness check returns HTTP 200 with `{"status":"ready"}` when authentication is configured correctly, or HTTP 503 when the key is missing or invalid. Both probes also accept `HEAD` with the same status and headers but no response body. Either method works with or without a trailing slash, without redirects. Both probes work without an authentication header and never return the configured key. They do not contact MT5, Solana or notification providers, so readiness is not confirmation of broker connectivity or successful execution. Keep monitoring probes on the trusted internal network.

Probe responses and handled webhook POST responses include `Cache-Control: no-store` to prevent compliant intermediaries from caching stale health status or execution details. Configure any reverse proxy to respect this directive. The OpenAPI schema documents this response header for the canonical operations and the conditional `Accept-Encoding: identity` hint on HTTP 415 responses caused by unsupported content encodings.

The OpenAPI contract at `/openapi.json` describes the canonical GET probe responses: `{"status":"online"}` for liveness, `{"status":"ready"}` for readiness, and a JSON `detail` error for HTTP 503 readiness failures.

Before sending a test alert, use the authenticated, read-only `GET /capabilities` preflight to check the currently configured adapter modes without submitting a webhook. For example (Bash, with the key already configured in your shell):

```bash
curl --fail --silent --show-error -H "X-Wedge-Key: $WEDGE_API_KEY" http://127.0.0.1:8000/capabilities
```

With both opt-in flags disabled, the response is `{"mt5":"simulated","solana":"simulated"}`. MT5 may instead report `live_enabled` (explicit opt-in and local MT5 library available) or `live_unavailable` (explicit opt-in but library unavailable; requests fail rather than simulate). Solana may report `quote_only` when its explicit flag is enabled; it never signs or submits transactions. For offline practice, require `simulated` for both adapters and disable notification settings. The preflight does not contact the terminal, broker, quote provider or notification services, and is only a snapshot, not a guarantee of later request behavior or connectivity. It accepts `HEAD` and the trailing-slash alias, requires exactly one valid `X-Wedge-Key`, and returns `Cache-Control: no-store` on successes and authentication failures. Missing/invalid keys return 403; missing/invalid server key configuration returns 503. The canonical GET contract is documented in OpenAPI.

### Validate an alert without dispatching it

Use the authenticated `POST /webhook/validate` endpoint when setting up a relay or checking an alert payload before a simulation. It applies the same authentication, upload limits, JSON validation and engine-specific payload rules as `POST /webhook`, but never calls either adapter or sends a notification, even if execution flags are enabled. For example (Bash, with the key already configured):

```bash
curl --fail --silent --show-error \
  -H "X-Wedge-Key: $WEDGE_API_KEY" -H 'Content-Type: application/json' \
  --data '{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":0.1}' \
  http://127.0.0.1:8000/webhook/validate
```

HTTP 200 returns `{"status":"valid","engine":"mt5"}` (or `"solana"` for a Solana payload). Invalid alerts return the same ingress error status and body as `/webhook`; both URL spellings work without redirects and responses use `Cache-Control: no-store`. The validation result confirms only that the payload passed ingress checks, not broker symbol availability, tradability, liquidity, connectivity, or a successful execution. Do not treat it as an order acknowledgement or a deduplication check. The canonical operation is available in `/docs`.

### Rehearse a complete simulated acknowledgement

For relay development and offline integration tests, send the same authenticated alert to `POST /webhook/simulate` (or its trailing-slash alias) instead of `/webhook`. This endpoint returns the same `status: simulated`, `platform` and `details` as the ordinary simulated webhook, even when either adapter's opt-in flag is enabled. It never connects to MT5, requests a Solana quote or sends a notification. It shares the same ingress validation, error responses and `Cache-Control: no-store` policy.

For example, with the key already configured in your shell:

```bash
curl --fail --silent --show-error \
  -H "X-Wedge-Key: $WEDGE_API_KEY" -H 'Content-Type: application/json' \
  --data '{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":0.1}' \
  http://127.0.0.1:8000/webhook/simulate
```

The acknowledgement contains normalized MT5 symbol, action, lot size and `magic_number` (a decimal string so all 64-bit identifier digits survive JavaScript parsing), or the Solana input/output mints, raw input amount and `slippage_bps` (whole basis points, rounded down exactly as in the quote path). For example, a Solana slippage of 1.139% produces `slippage_bps: 113`. Both the explicit rehearsal and ordinary simulated webhook include these fields. It is not a market or fill simulation: it supplies no price, quote, order ticket or transaction signature. Use this endpoint to verify normalized request intent and acknowledgement parsing, not to infer execution readiness. The canonical operation is documented in `/docs`; its HTTP 200 response in `/openapi.json` describes two typed variants distinguished by `platform` (`MT5` or `Solana`), so relay clients can select the corresponding details schema without guessing from field names. This does not change the acknowledgement JSON.

### Check local simulation readiness without sending an alert

With the local server running and the relay key configured in your shell:

```bash
python relay_rehearsal.py --preflight
```

This GET-only check verifies `/health`, `/ready`, and authenticated `/capabilities`, including their `no-store` cache policy. It sends the key only to `/capabilities`, never follows redirects or uses environment proxies, and sends no webhook payload. Exit 0 means the probes passed and both adapter modes are `simulated`. If either adapter is configured for live MT5 or quote-only Solana, the JSON report includes the actual modes and exits 1. Failed probes also exit 1 with a redacted diagnostic identifying the endpoint. Use `--port` for another local port.

To check the bundled application without running a server or configuring a key, use `python relay_rehearsal.py --preflight --in-process`. This checks disposable simulation configuration, not the configuration of a separately running server. Neither mode checks provider connectivity, verifies execution readiness, or guarantees that configuration will remain unchanged. The command cannot be combined with alert, suite, or capture fixtures.

To verify the fail-closed authentication contract before rehearsing alerts, add:

```bash
python relay_rehearsal.py --preflight --check-auth
python relay_rehearsal.py --in-process --preflight --check-auth
```

The first command targets your existing loopback server and requires its configured key;
the second uses the disposable in-process app and needs no key or server. After a successful
simulation-mode preflight, the check requires HTTP 403, the documented redacted error,
`Cache-Control: no-store`, and no echoed correlation ID for missing, wrong, repeated,
and comma-combined keys on `/capabilities`, `/webhook/validate`, and `/webhook/simulate`.
The POST checks use intentionally invalid UTF-8 rather than an alert, so even an authentication
regression cannot turn these probes into valid orders. A successful report adds
`"auth_contract": {"status": "passed", "checks": 12}`; a failed check exits 1 with a
redacted route/credential-variant diagnostic. No ordinary webhook, adapter, notification,
or quote request is involved. Plain `--preflight` remains GET-only and unchanged.

To also verify the HTTP request framing contract before rehearsing alerts, run:

```bash
python relay_rehearsal.py --in-process --preflight --check-auth --check-framing
```

Omit `--in-process` to check your own trusted loopback server with its configured key.
`--check-framing` requires `--preflight` and only runs after both adapters report
simulation mode. It checks seven cases on each of `/webhook/validate` and
`/webhook/simulate`: unsupported and duplicate media types, compressed and duplicate
content encodings (HTTP 415), a partial representation (HTTP 400), and fixed-length
and chunked bodies one byte above the 16 KiB limit (HTTP 413). Each response must
have the documented redacted error, `Cache-Control: no-store`, the matching request
ID, and the `Accept-Encoding: identity` hint only for encoding rejection. All bodies
contain invalid UTF-8 rather than alerts. Success adds
`"framing_contract": {"status": "passed", "checks": 14}`; a mismatch exits 1 with
a redacted route and case diagnostic. This checks handled application responses,
not every malformed wire-level request or an upstream proxy's behavior.

### Run the local relay rehearsal

For a one-command check of the actual local HTTP integration, run after installing the dependencies:

```bash
python local_relay_smoke.py
```

This starts a disposable Uvicorn server on an OS-assigned loopback port, runs the actual rehearsal CLI preflight (including all 12 authentication and 14 framing rejection checks) and all six checked-in example cases over HTTP, and shuts the server down. It uses a fresh temporary key and disables live execution, quotes, notifications and outbound HTTP from the server. No existing server or configured key is required. Exit 0 confirms the preflight and all six cases passed; exit 1 indicates a failed smoke check. CI runs this separately from the mocked/ASGI unit tests on Linux and Windows. It verifies the local HTTP path, not production relay routing or broker connectivity.

To isolate the local HTTP readiness and ingress contract before preparing any alert fixtures, run:

```bash
python local_relay_smoke.py --preflight-only
```

This uses the same disposable server, simulation-mode checks, 12 authentication rejection checks and 14 framing rejection checks, then stops without loading or sending an alert fixture. The rejection probes use deliberately invalid UTF-8 rather than valid alerts. The JSON report includes readiness, capabilities and both rejection-check counts; exit 0 means all checks passed, and exit 1 means setup or preflight failed. It does not check normalized alert intent, broker connectivity or production routing. This mode is mutually exclusive with fixture modes and emits JSON only.

To rehearse your own [relay regression suite](#run-a-reusable-relay-regression-suite) over the same disposable HTTP transport, without starting a server or configuring a key:

```bash
python local_relay_smoke.py --suite-file fixtures/suite.json
```

The manifest and its relative fixtures follow the same rules as `relay_rehearsal.py --suite-file`. All cases are checked through the actual local HTTP client. The JSON summary reports `suite_passed`, `suite_failed` and one-based `failed_cases` positions in manifest order, without fixture names, alert values, correlation IDs or keys. Exit 0 means every case passed; exit 1 means a mismatch or setup failure. For private fixture diagnostics, use `relay_rehearsal.py --in-process --suite-file fixtures/suite.json`. Neither workflow submits a trade or contacts a quote provider.

To triage a failed regression on the same disposable HTTP transport, add `--diagnostics`:

```bash
python local_relay_smoke.py --suite-file fixtures/suite.json --diagnostics
python local_relay_smoke.py --case-files alert.json expected.json --diagnostics
```

The opt-in JSON `failure_details` list identifies each failed case by its one-based
index, a stable reason (for example `intent_mismatch`, `unexpected_http_status`,
`correlation_mismatch`, or `validation_issue_mismatch`), and the `validate` or
`simulate` stage when known. Unexpected HTTP statuses include the observed status;
intent mismatches list only known normalized field names. An empty list means no
case failed. Unknown failures use `rehearsal_failed`. No fixture values, paths,
request IDs, keys or raw diagnostics are copied into this report. Expected rejections
remain passes and exit codes are unchanged. Invalid fixture or preflight setup still
fails without a case report. This flag is for regression reports, not inspection
or migration comparisons. For private suite JSON from an existing local
server or an in-process run, `relay_rehearsal.py --suite-file ... --diagnostics`
adds the same structured metadata to failed cases but retains the private fixture
results; do not share that full report.

To publish redacted case outcomes to a CI test-report collector without managing a server:

```bash
python local_relay_smoke.py --suite-file fixtures/suite.json --junit > relay-results.xml
```

Omit `--suite-file` to report the six built-in cases. The XML uses numbered case positions in manifest order, includes failures for mismatched expectations and a setup error if the smoke check cannot run, and omits fixture names, request IDs, alert values and credentials. Exit codes and offline safety guards are unchanged. Rerun without `--junit` for the JSON summary; use the private in-process rehearsal for case diagnostics. Keep any CI diagnostic logs private.

For actionable failure messages directly in your CI test viewer, combine the two flags:

```bash
python local_relay_smoke.py --suite-file fixtures/suite.json --junit --diagnostics > relay-results.xml
python relay_rehearsal.py --in-process --suite-file fixtures/suite.json --junit --diagnostics > relay-results.xml
```

Each failed case then has a stable JUnit failure `type` and a redacted `message`
(for example `intent_mismatch; stage=simulate; fields=volume`). Only known field
names, categories, stages and applicable HTTP status codes are included. Expected
rejections still pass; setup errors and plain `--junit` output are unchanged.
The flags also work with `--case-files`. No additional requests are sent.

With the server running on `127.0.0.1` and the same `WEDGE_API_KEY` set in a second shell, run:

```bash
python relay_rehearsal.py
```

Use `--port 8001` if your local server listens on another port. The client sends two sample alerts (MT5 and Solana) to `/webhook/validate` and `/webhook/simulate` only. It checks the echoed correlation ID, simulated status, platform, and normalized intent, including the lossless MT5 magic number and Solana basis points. A successful run prints the verified sample acknowledgements as JSON and exits 0; a failed check exits 1 with a redacted diagnostic. It never follows redirects, uses environment proxies, sends the key to a remote host, or calls `/webhook`. Run it against your own local Wedge instance. It does not test broker or quote-provider connectivity, actual order submission, or production relay routing.

For a zero-server rehearsal after installing the dependencies, run:

```bash
python relay_rehearsal.py --in-process
```

This runs the actual local ASGI app through its validation and simulation routes, with a disposable in-memory key and execution/notification settings disabled for the rehearsal. It opens no HTTP socket, needs no configured API key, and adds `"transport": "in_process"` to the JSON report. Use it for offline development or CI, including custom fixtures and suites. It cannot be combined with `--port`. To test the separately running server or relay HTTP transport, use the normal loopback mode instead.

To inspect a new alert before writing an independent expectation, run the local, read-only inspector:

```bash
python relay_rehearsal.py --in-process --inspect-alert-file alert.json
```

A valid alert prints `status: simulated`, HTTP status 200, the platform and normalized intent fields (excluding the informational comment), and exits 0. A payload rejected by ingress prints `status: rejected` and its HTTP status, with stable issue locations and codes for HTTP 422 or the invalid-body diagnostic for HTTP 400, and exits 1. An unreadable, empty or oversized file also exits 1 with a redacted diagnostic. This inspects the original bytes with current simulation semantics, not an independently verified expectation, a quote, or a fill. It requires no server, key, network or output file; it never sends an ordinary webhook or changes the alert. Keep the output private, and use an independently derived expectation for subsequent regression tests.

To triage several raw alerts before authoring expectations, repeat the inspection option (up to 32 files):

```bash
python relay_rehearsal.py --in-process --inspect-alert-file alert-a.json --inspect-alert-file alert-b.json
```

Batch output lists each result by its one-based argument index, without printing file paths, and counts `simulated`, `rejected` and `failed` alerts. It continues after a rejected or unreadable file and exits 1 with `status: needs_review` if any file needs attention; otherwise it exits 0 with `status: passed`. Each file retains the original byte limit. A single file keeps its original output format. This is offline inspection, not proof of an independently expected result or execution readiness.

For integration triage where normalized intent values must remain private, add `--inspect-summary`:

```bash
python relay_rehearsal.py --in-process --inspect-alert-file alert-a.json --inspect-alert-file alert-b.json --inspect-summary
```

The redacted JSON uses the same indexed batch format even for one alert. It reports counts and per-alert status, HTTP status when available, platform for simulations, and stable rejection categories. HTTP 422 includes the issue count and recognized affected schema fields only; body-level issues may have an empty field list. Known HTTP 400 body errors have stable reason codes. Unreadable or otherwise failed inspections report `inspection_failed` without private diagnostics. No paths, correlation IDs, intent values or raw error messages are included. Exit 0 means every alert simulated; exit 1 means at least one requires review. Use the original private inspector for details. This is not an independent expectation, historical acknowledgement, quote or execution check.

To inspect raw alerts through the actual HTTP transport without starting or configuring
a server, run:

```bash
python local_relay_smoke.py --inspect-alert-file examples/relay/mt5-normalized.json --inspect-alert-file examples/relay/duplicate-member.json
```

The disposable loopback runner disables execution, quotes, notifications and
outbound server HTTP, verifies simulation readiness plus all authentication and
framing rejection checks, then inspects up to 32 files using the same redacted
summary above. The example intentionally exits 1 with one simulated and one
rejected alert. A successful batch exits 0; unreadable or rejected alerts are
retained by index and exit 1. The report adds `transport: local_http` and
`preflight: passed`, never includes raw intent or file paths, and does not
modify input files. For an existing trusted loopback server, use
`python relay_rehearsal.py --port 8000 --inspect-summary --inspect-alert-file alert.json`
with its configured key; inspection is refused unless simulation preflight passes.
Unredacted inspection remains in-process only. Inspection has no independent
expectations and does not support JUnit; use a regression suite for that purpose.
An HTTP 200 response counts as simulated only if its acknowledgement satisfies
the archived MT5 or Solana acknowledgement contract. Malformed acknowledgements
are inspection failures, not valid intent for migration comparisons.

For spreadsheet-based intake triage, export the same redacted inspection rows:

```bash
python relay_rehearsal.py --in-process --inspect-alert-file alert-a.json --inspect-alert-file alert-b.json --inspect-csv > intake.csv
python local_relay_smoke.py --inspect-alert-file examples/relay/mt5-normalized.json --inspect-alert-file examples/relay/duplicate-member.json --inspect-csv > intake-http.csv
```

Each row contains the one-based input index, outcome, HTTP status, platform, stable
reason, issue count and recognized field names (semicolon-separated); absent values
are empty. No paths, raw alert values, credentials, correlation IDs or private
diagnostics are exported. The second example intentionally exits 1 with one
simulated and one rejected alert. Exit 0 means every alert simulated; exit 1 means
review or setup failure. A setup failure produces no CSV, so check the exit code.
For a trusted existing loopback server, `--port` with `--inspect-csv` also requires
successful simulation preflight. This is inspection, not an independent regression
expectation or evidence of execution readiness.

To compare an old and revised relay template without creating expectation or acknowledgement files, run:

```bash
python relay_rehearsal.py --in-process --compare-alert-files before.json after.json
```

The report includes both inspection outcomes (index 1 is before, index 2 is after) and `mismatched_fields`. Exit 0 means both alerts normalize to the same simulated intent (`matched`); exit 2 means intent differs (`mismatched`), listing changed fields or `platform` if the engines differ. Exit 1 means at least one alert was rejected or unreadable (`needs_review`), so no comparison is made and `mismatched_fields` is null. Both files are read unchanged. This compares current normalized intent, not historical execution, quote accuracy, or independently expected behavior; it never sends a live webhook. Keep the report private.

To compare just two templates over real, disposable loopback HTTP without writing a manifest:

```bash
python local_relay_smoke.py --compare-alert-files before.json after.json
python local_relay_smoke.py --compare-alert-files before.json after.json --junit
```

The runner uses the same isolated simulation preflight, authentication and framing checks as the manifest workflow. The JSON uses the redacted comparison-manifest format with exactly one numbered pair; it reports changed field names or the affected review side, never raw values, file paths or credentials. JUnit reports one pass, failure or error. Exit 0 means matching intent, 2 means changed intent, and 1 means review or setup is needed. The input files are unchanged and no manifest is created. For an existing trusted loopback Wedge, use `python relay_rehearsal.py --port 8000 --compare-alert-files before.json after.json` with its configured key; it requires successful simulation preflight and also emits redacted JSON (or JUnit with `--junit`). The original in-process JSON comparison remains private; adding `--junit` emits a redacted single-pair test report. These checks do not establish execution readiness or authorize a trade.

For a relay migration involving several templates, try the [synthetic comparison manifest](examples/relay/comparison.json):

```bash
python relay_rehearsal.py --in-process --compare-manifest examples/relay/comparison.json
```

It intentionally contains one matched pair, one changed Solana intent and one rejected alert, so it exits 1 with all three outcomes retained. For your own alerts, create a private comparison manifest (paths relative to its directory):

```json
[
  {"before":"mt5-old.json","after":"mt5-new.json"},
  {"before":"solana-old.json","after":"solana-new.json"}
]
```

```bash
python relay_rehearsal.py --in-process --compare-manifest comparison.json
```

The manifest and each alert are limited to 16 KiB, with 1 to 32 pairs. File paths must resolve within the manifest directory. The report retains every pair in input order and lists counts of `matched`, `mismatched`, and `needs_review`. It includes changed normalized field names and the before/after inspection statuses (or invalid fixture sides), but not alert values, file paths, request IDs, or raw validation messages. Exit 0 means every pair matched; exit 2 means at least one mismatch and no review failures; exit 1 means at least one pair needs review or the manifest is invalid. No input files are changed, and no server, key, live order, quote, or notification is involved. A match does not establish independently expected behavior.

For `needs_review` pairs, `review_sides` identifies the affected `before` and/or `after` fixture using the same redacted categories as raw alert inspection. A 422 rejection includes the issue count and recognized affected schema fields (possibly none); a 400 rejection reports a stable body-error reason. `invalid_fixture` means the path could not be resolved safely to a file, and `inspection_failed` means inspection could not complete. If a fixture path is invalid, neither side is inspected for that pair. The other pairs still run. Use the individual comparison command privately if additional details are needed. These diagnostics are also available through the disposable loopback HTTP JSON report; JUnit output and exit codes are unchanged.

For CI test reporting during a relay migration, add `--junit` to the comparison manifest command:

```bash
python relay_rehearsal.py --in-process --compare-manifest comparison.json --junit > migration-results.xml
```

The JUnit report contains one numbered test case per pair: matched pairs pass, intent mismatches are failures, and rejected or unreadable pairs are errors. An invalid manifest produces one setup error. The same exit codes (0, 2, and 1) apply; the XML contains no alert values, fixture paths, request IDs, or raw diagnostics. Use the existing JSON report privately to investigate failures. The command remains in-process and does not execute trades or request quotes.

For spreadsheet-based migration review, export the redacted comparison rows:

```bash
python relay_rehearsal.py --in-process --compare-manifest examples/relay/comparison.json --comparison-csv > migration.csv
python local_relay_smoke.py --compare-manifest examples/relay/comparison.json --comparison-csv > migration-http.csv
```

The CSV includes one numbered row per pair, comparison status, changed field names,
and the before/after review status, reason, HTTP status, issue count and known field
names where available. Lists are separated by semicolons; an empty cell means no
reported value (including a side not inspected because a fixture path was invalid).
It omits raw alert values, fixture names and paths, request IDs and credentials.
Exit codes remain 0 (matched), 2 (changed intent), and 1 (review needed or setup error).
A setup error emits no CSV rows and reports a redacted diagnostic on stderr;
check the exit code rather than treating an empty export as a successful review.
The flag also supports `--compare-alert-files` and an explicit trusted loopback
port with successful simulation preflight; it cannot be combined with `--junit`.
The checked-in mixed example intentionally exits 1. This is an offline migration
review aid, not evidence of execution readiness or permission to submit an order.

To check the same migration over real loopback HTTP without configuring a key or starting a server, use the disposable smoke runner:

```bash
python local_relay_smoke.py --compare-manifest examples/relay/comparison.json
python local_relay_smoke.py --compare-manifest examples/relay/comparison.json --junit > migration-http.xml
```

The runner starts an isolated loopback server, disables execution, quotes and notifications, verifies all 12 authentication and 14 framing rejection checks, and compares each pair through the actual HTTP simulation route. The JSON report adds `transport: local_http` and `preflight: passed` to the redacted comparison results. JUnit retains the same numbered pair outcomes; setup failures produce a setup error. Exit 0 means all pairs matched, 2 means intent changed without review failures, and 1 means at least one pair needs review or setup failed. The synthetic manifest intentionally exits 1. This is a local HTTP contract test, not production relay routing or execution readiness. For an already-running trusted loopback Wedge with both adapters simulated, you can also use `python relay_rehearsal.py --port 8000 --compare-manifest comparison.json` with its configured key; it requires an explicit port and successful simulation preflight.

To regression-test your own relay alert, save its original JSON body in `alert.json` and the independently expected normalized intent in `expected.json`. For example, `alert.json`:

```json
{"engine":"mt5","symbol":" EURUSD ","action":"sell","volume":1,"magic_number":9223372036854775807}
```

`expected.json` (include all fields shown, but omit the adapter's informational `comment`):

```json
{"platform":"MT5","details":{"mock":true,"symbol":"EURUSD","action":"sell","volume":1,"magic_number":"9223372036854775807"}}
```

```bash
python relay_rehearsal.py --alert-file alert.json --expect-file expected.json
```

For Solana, the expected `platform` is `Solana` and `details` contains `mock`, `input_mint`, `output_mint`, `amount` (raw integer units), and `slippage_bps` (whole basis points). Both files must be nonempty and at most 16 KiB; the expectation is UTF-8 JSON with no duplicate keys. Supply both options together. The original alert bytes are sent unchanged to both safe endpoints, preserving exact decimals, large integer identifiers, and duplicate-key validation. A mismatch fails with exit 1 and identifies the mismatched intent fields without printing their values. Keep API keys and other secrets out of both files. This is a local, simulation-only regression check, not a quote, fill, or execution guarantee.

To rehearse a relay's handling of invalid alerts, use the same command with an expectation containing `issues` instead of `platform` and `details`. For example, save an alert with duplicate JSON members in `alert.json` and the following in `expected.json`:

```json
{"issues":[{"loc":["body"],"type":"duplicate_json_key"}]}
```

Both safe endpoints must return HTTP 422 with the expected issue locations and error codes, including the number of occurrences, and echo the request ID. The client ignores issue order and human-readable message wording. A successful rehearsal reports `status: rejected`, `http_status: 422`, and the issue count for that alert within an overall `status: passed` report. An unexpected acceptance, different error, missing correlation ID, or mismatched issues exits 1 without printing the response body. This expectation tests HTTP 422 payload-validation issues, not authentication, transport, or provider failures.

To assert a pre-parse HTTP 400 body rejection instead, use an expectation such as:

```json
{"body_error":"json_depth"}
```

Supported reasons are `invalid_utf8` (invalid UTF-8, BOM or raw NUL), `json_depth` (more than 64 nested objects or arrays), and `integer_digits` (an integer literal over 640 digits). Both safe endpoints must return HTTP 400, the exact corresponding Wedge error body, and the original correlation ID. A successful check reports the stable `body_error` reason without echoing the rejected body. These expectations work for individual fixtures and reusable suites, including JUnit output. They do not test transport framing, authentication or provider failures; malformed JSON syntax may instead be a 422 validation issue.

### Run a reusable relay regression suite

Start with the checked-in [example suite](examples/relay/suite.json), using the installed dependencies and running from the repository root:

```bash
python relay_rehearsal.py --in-process --suite-file examples/relay/suite.json
```

The expected result is `status: passed`, `passed: 6`, `failed: 0`: three simulated acknowledgements (MT5 normalization and lossless magic number, Solana buy and sell mint direction with exact slippage conversion) and three expected rejections (duplicate members, fractional raw amounts, and excessive JSON nesting). No API key, server, broker, wallet, or external network is needed. Copy the whole `examples/relay/` directory to create your own regression suite; preserve raw alert bytes, adjust the independently expected outcomes, and keep credentials out of the fixtures. The intentionally invalid duplicate-member fixture is raw input, not a JSON document to reformat.

When maintaining several alert templates, save their raw alert and expectation files together and create a manifest such as `fixtures/suite.json`:

```json
[
  {"name":"mt5-normalized","alert":"mt5.json","expect":"mt5.expected.json"},
  {"name":"solana-normalized","alert":"solana.json","expect":"solana.expected.json"},
  {"name":"duplicate-member","alert":"duplicate.json","expect":"duplicate.expected.json"}
]
```

```bash
python relay_rehearsal.py --suite-file fixtures/suite.json
# Or run without starting a server:
python relay_rehearsal.py --in-process --suite-file fixtures/suite.json
```

Each expectation uses the same normalized-intent, HTTP 422 issue, or HTTP 400 body-error format documented above. A suite contains 1 to 32 cases, with unique non-secret names (1 to 64 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit). Fixture paths must be relative to the manifest's directory and resolve to files within it. The manifest and each fixture are limited to 16 KiB. All fixtures are loaded and checked before any requests; invalid configuration exits 1 with a redacted diagnostic.

The JSON report includes the overall `status`, counts of `passed` and `failed` cases, and the named `alerts` in manifest order. A verified rejection counts as a pass. Failed checks identify the case and redacted reason, and subsequent cases still run. Exit 0 means every case matched its expectation; exit 1 means at least one failed. The suite cannot be combined with the single-fixture options. Like the individual rehearsal, it sends only local validation and simulation requests, never dispatches an order, contacts a quote provider or sends a notification. Keep keys and sensitive payloads out of committed fixtures. Relay checks reject ambiguous JSON responses (including duplicate members, non-UTF-8 encodings, non-finite numbers, or excessive JSON nesting or integer lengths) rather than reporting a false pass.

For CI test-report viewers, use the same suite with the optional `--junit` flag:

```bash
python relay_rehearsal.py --in-process --suite-file examples/relay/suite.json --junit > relay-results.xml
```

This writes JUnit XML to standard output instead of JSON. Cases are identified as `case-01`, `case-02`, and so on in manifest order; expected rejections count as passes. A failed expectation becomes a test failure, and a suite setup error becomes one `suite-setup` error. Exit 0 still means all cases passed; exit 1 means a case or suite setup failed. The XML omits fixture labels, paths, request IDs, submitted values, and raw diagnostics; rerun the default JSON command privately to investigate failures. It does not send any additional requests or enable execution. The flag requires `--suite-file` and also works with the existing local HTTP rehearsal. On Windows PowerShell, use `| Out-File -Encoding utf8 relay-results.xml` instead of shell redirection if your report importer requires UTF-8.

### Draft an expectation for a reusable regression fixture

To bootstrap a reusable regression fixture from a raw alert instead of copying
the inspector output by hand, draft an expectation in a new private file:

```bash
python relay_rehearsal.py --in-process --draft-expectation-file alert.json --output-file draft.expected.json
python relay_rehearsal.py --in-process --alert-file alert.json --expect-file draft.expected.json
```

Review and, where necessary, correct the draft against the intended relay
behavior **before** using it as a regression expectation. It reflects the
current implementation, not an independent specification or historical result.
It uses the original alert bytes and writes the existing expectation schema:
normalized MT5 or Solana intent, HTTP 422 issue locations and codes (without
messages), or a recognized HTTP 400 body error code. It can be added directly
to a suite manifest after review. Exit 0 means a draft was created, including
for a recognized rejection; exit 1 means no usable draft was produced. Both
input and output are limited to 16 KiB, and existing files are never overwritten.
The draft is private and can contain normalized alert values; do not publish
it without reviewing its contents. This mode requires `--in-process` and
never dispatches orders, requests quotes or sends notifications.

After reviewing the draft, run the single fixture through the real disposable
HTTP transport without creating a suite manifest or starting a server:

```bash
python local_relay_smoke.py --case-files alert.json draft.expected.json
python local_relay_smoke.py --case-files alert.json draft.expected.json --junit
```

The runner uses the same isolated simulation preflight and regression checks
as a suite. The redacted JSON reports one numbered case, and the optional
JUnit report contains one test. A matching expectation (including an expected
400 or 422 rejection) exits 0; a mismatch exits 1 with failed case 1; an
unreadable or invalid fixture exits 1 with a setup diagnostic (a JUnit error).
No input files are changed, and no alert values, paths or credentials appear
in the smoke report. To troubleshoot privately, use
`python relay_rehearsal.py --in-process --case-files alert.json draft.expected.json`
for suite-style JSON, or add `--junit` for redacted test output. This does not
establish independent expectations or authorize execution.

### Draft a regression expectation from saved evidence

If the relay already captured a simulated acknowledgement or a recognized
HTTP 400/422 validation body, draft a regression expectation from that saved
body rather than deriving the expected result from today's implementation:

```bash
python archive_report.py --draft-expectation-from-ack examples/archive/mt5-simulated.json --output-file saved.expected.json
python relay_rehearsal.py --in-process --case-files examples/archive/mt5-alert.json saved.expected.json
```

The draft preserves the saved normalized MT5 or Solana simulation intent, or
the saved rejection's issue locations and codes (including repeated issues)
or known body-guard reason. It omits free-text comments and validation
messages. The first command uses only the saved file, not the current app or
an HTTP server; the second independently compares that expectation with the
original raw alert using current ingress and simulation. For a real disposable
loopback rehearsal, use `python local_relay_smoke.py --case-files alert.json saved.expected.json`.
Exit 0 from the draft command means a new fixture was written, not that it
matched current behavior. A subsequent rehearsal exits 1 on drift.

Only bounded, unambiguous UTF-8 evidence (up to 64 KiB) and a draft of at most
16 KiB are accepted. Partial/unknown MT5 outcomes, quote-only acknowledgements,
missing responses and unrecognized error bodies cannot become simulation
expectations. Existing files are never overwritten. Review the draft against
the intended contract before adding it to a suite; it can contain private
intent values. The saved body is unverified evidence, not proof of historical
HTTP status, authenticity, execution or permission to retry. No order,
quote, notification or external network request is made.

To turn several saved alert/acknowledgement pairs into one portable regression
suite, create a new private directory from an archive manifest:

```bash
python archive_report.py --draft-suite-from-archive examples/archive/rejections.json --output-dir regression-draft
python local_relay_smoke.py --suite-file regression-draft/suite.json --diagnostics
```

The draft copies original alert bytes and derives expectations exclusively from
saved simulation or recognized rejection bodies. Cases use numbered filenames
and names in original manifest order, without copying correlation IDs or the
original case labels. The command rejects the entire draft before writing if
any pair is missing, invalid, unsupported, or has recorded mismatched/reused
correlation IDs; absent correlation metadata is still unverified. It requires a
new output directory and never overwrites existing files. An I/O error may leave
partial output; inspect that directory rather than treating it as a valid suite.
The example deliberately contains one historical validation mismatch, so the
second command exits 1 with case 2 failing. Review the draft, keep its private
alert bytes and intent values out of shared logs, and use only independently
approved expectations. Drafting itself uses no app, webhook, or network.

For a one-command check of saved evidence without creating a regression-draft
directory, use the same archive manifest directly:

```bash
python local_relay_smoke.py --archive-manifest examples/archive/rejections.json --diagnostics
python relay_rehearsal.py --in-process --archive-manifest examples/archive/rejections.json --junit --diagnostics
```

The original alert bytes and expectations derived from saved simulation or
recognized rejection bodies are loaded in memory, using the same validation
as archive suite drafting. No fixture files are created or changed. Missing,
unsupported or invalid acknowledgements and mismatched or reused recorded
correlation IDs reject the entire suite before alert rehearsal. Cases use
numbered positions in manifest order. The mixed example intentionally exits 1
with case 2 failing and cases 1 and 3 passing; exit 0 means every expectation
matched. The disposable HTTP runner checks simulation readiness, authentication
and framing and emits redacted JSON (or JUnit with `--junit`). For a trusted
running loopback server, `relay_rehearsal.py --port 8000 --archive-manifest`
with a manifest path requires simulation preflight; keep its default JSON
report private. Saved bodies remain unverified historical evidence, not proof
of execution, authenticity, or authorization to retry. No ordinary webhook,
live adapter, quote provider or notification is used.

For a single incident with only the original alert and saved acknowledgement,
skip both the manifest and expectation draft:

```bash
python local_relay_smoke.py --archive-files examples/archive/mt5-alert.json examples/archive/mt5-simulated.json --diagnostics
python relay_rehearsal.py --in-process --archive-files examples/archive/mt5-alert.json examples/archive/mt5-simulated.json --junit --diagnostics
```

This checks both validation and simulation against the saved expectation, using
the same bounded evidence rules as archive manifest rehearsal. The disposable
HTTP report is redacted; the in-process JSON report is private. Exit 0 means the
single case matched, while exit 1 means drift or invalid/unsupported evidence.
No draft or manifest is written, and neither input is modified. Explicit
`--port` mode requires successful simulation preflight. A saved response body
alone does not verify correlation headers, historical delivery or execution;
use the archive manifest workflow when recorded correlation evidence matters.

### Capture a simulated acknowledgement from an archived alert

If you kept the original raw alert but did not save its simulated response, create a standalone acknowledgement using the local ASGI app and no server or API key:

```bash
python relay_rehearsal.py --in-process --capture-alert-file alert.json --output-file simulation.json
```

The command sends the original alert bytes (up to 16 KiB) through validation and simulation only, checks both response correlation IDs, validates the simulated acknowledgement against the archive reader's contract, and writes it as UTF-8 JSON without a BOM. The output must be a new file; existing files, including the input alert, are never overwritten. Exit 0 means the file was created; invalid alerts, malformed acknowledgements or file errors exit 1 with a redacted diagnostic.

Use the resulting file directly with `reconciliation_report.py ack.json --simulation-file simulation.json` for MT5 partial or unknown outcomes, or `quote_report.py quote.json simulation.json` for saved Solana quotes. This is a new simulation of archived intent using the current code, not a reconstruction of a historical response, proof of execution, or permission to retry. Unlike a rehearsal with an independent expectation, capture mode does not verify that the normalized intent matches your intended outcome. It never calls a live adapter or quote provider and cannot be combined with the suite or expectation options.

### Compare a saved acknowledgement directly with an archived alert

If you have the original raw alert and a saved simulated acknowledgement (MT5 or Solana), MT5 partial/unknown acknowledgement, or Solana quote-only acknowledgement, you can compare them without creating an intermediate simulation file:

```bash
python archive_report.py ack.json alert.json
```

The command uses the same offline ingress and report validators as the two-step capture workflow. It reads both input files without modifying them, needs no server or API key, and never contacts a terminal, quote provider, or notification service. The JSON report includes `comparison_source: archived_alert_current_simulation`, the reported intent comparison, and the same reconciliation caveats as the existing reports. Exit 0 means the reported fields match; exit 2 means valid but different intent; exit 1 means invalid input, an unsupported or cross-platform acknowledgement, or a file error. The raw alert limit is 16 KiB, and the existing acknowledgement limits apply. Keep saved data private.

To check whether normalized intent has changed since a previous offline capture, run `python archive_report.py simulation.json alert.json` against the saved output of capture mode. The report uses `status: simulated` and includes `simulated_intent` and `context_comparison`; it compares only normalized fields, not free-text comments. MT5 intent uses `requested_volume` for the simulated lot size, consistent with the reconciliation report. Both platforms limit saved simulated acknowledgements to 64 KiB. No broker or quote-provider contact is needed.

For a saved HTTP 422 validation response body (`{"detail":[{"loc":["body"],"type":"duplicate_json_key","msg":"..."}]}`), use the same command with the original raw alert. It compares the saved issue locations and codes (including repeated issues, ignoring order and messages) against the current offline simulation endpoint. The saved body must be unambiguous UTF-8 JSON, at most 64 KiB, and contain a nonempty issue list with exactly `loc`, `type`, and `msg` per issue. A matching rejection exits 0; different issues or a current HTTP 200/400 outcome exit 2; malformed evidence or an unexpected local response exits 1. The report uses `status: rejected`, `platform: null`, issue counts, and the current HTTP status, without echoing issue locations, codes, messages, or submitted values. It cannot establish the historical HTTP status from the body alone. For a saved HTTP 400 body-guard response, the same command accepts exactly one of the three known Wedge messages: `{"detail":"Webhook body must be UTF-8 JSON without a BOM."}`, `{"detail":"Webhook JSON exceeds 64 nesting levels."}`, or `{"detail":"Webhook JSON exceeds the integer digit limit."}`. It compares the stable reason (`invalid_utf8`, `json_depth`, or `integer_digits`) with current offline ingress. Matching reasons exit 0; a different reason or HTTP 200/422 outcome exits 2 and enters the batch review queue. Both full and redacted reports expose only the known reason codes and current HTTP status, not the raw messages or alert. Unknown or ambiguous saved error bodies remain invalid evidence (exit 1). The body alone does not establish historical HTTP status. Other saved HTTP error shapes, including transport and authentication failures, are not supported.

To detect the reverse transition (a structurally valid saved acknowledgement paired with an alert that current ingress rejects), opt into validation-drift review:

```bash
python archive_report.py examples/archive/mt5-simulated.json examples/archive/mt5-rejected-alert.json --detect-validation-drift --review-summary
```

This synthetic example exits 2 and reports `validation_outcome` as mismatched, the saved acknowledgement status, current HTTP 422, and `validation_mismatch` in the review queue. The option independently validates saved MT5 or Solana simulations, MT5 partial/unknown acknowledgements, and Solana quote-only acknowledgements using their existing bounded validators. A recognized current HTTP 400 body rejection also reports its stable reason. Invalid saved evidence, unreadable files and unsupported responses still exit 1. Without the option, a currently rejected alert paired with a saved non-rejection acknowledgement remains invalid input (exit 1). The flag also works with `--manifest`, `--review-summary`, `--review-csv`, and strict review options; MT5 partial/unknown evidence still requires reconciliation, and explicitly missing acknowledgements remain unknown. No historical HTTP status, authenticity, execution or permission to retry is established. No network request or live adapter is involved.

A matching report is not evidence that the acknowledgement is authentic or that a trade took place. It compares current simulation semantics with saved fields only; reconcile uncertain MT5 outcomes with terminal or broker records before any retry.



### Review an alert when the original acknowledgement is missing

If the relay lost the response or never stored it, do not manufacture a historical
acknowledgement from a new simulation. Inspect the original alert offline instead:

```bash
python archive_report.py --missing-ack-alert examples/archive/mt5-alert.json
python archive_report.py --missing-ack-alert examples/archive/solana-alert.json --review-summary
```

The report explicitly marks the historical outcome as unknown, includes the current
offline inspection (normalized simulation intent or validation rejection), and records
a mandatory review reason. A current rejection does not establish that the original
alert was rejected. Exit 3 always indicates outstanding review, even without
`--require-clear-review`; exit 1 indicates an unreadable or invalid input file or
an inspection error. The original alert is unchanged, and no credentials, live
adapter, quote request, notification, or external server is used.

Keep the full report private. The optional redacted summary retains the current
status, HTTP status and platform, but omits values, issue details and file paths.
Review the original relay records and, for MT5, terminal or broker records before
considering any retry. The report does not establish delivery or execution.

### Reconcile multiple archived alert pairs offline

Try the checked-in [synthetic archive examples](examples/archive/) first, without a running server, API key, broker or quote provider:

```bash
python archive_report.py --manifest examples/archive/review.json --require-clear-review
```

All three intent comparisons match, but the intentionally synthetic MT5 unknown acknowledgement remains in the review queue, so the command exits 3. Replace `review.json` with `clean.json` (exit 0, no review items), `mismatch.json` (exit 2, changed MT5 lot size) or `mixed.json` (exit 1, also includes malformed evidence). The sample quote and unknown acknowledgement are fabricated fixtures, not market data or evidence of any order. No input files are changed. Copy the manifest pattern into a separate private directory for your own archived evidence.

The [synthetic rejection archive](examples/archive/rejections.json) demonstrates a matching historical 422-shaped body, a previously rejected body paired with a now-valid alert, and a matching simulation:

```bash
python archive_report.py --manifest examples/archive/rejections.json --review-summary --require-clear-review
```

This exits 2 with two matches and one `validation_mismatch` review item. The redacted summary gives the current HTTP status for each rejected-body case. Archived HTTP 400 body-guard rejections can also be mixed into any manifest; their saved and current reason codes identify changes without exposing raw messages. An unchanged rejection is not an execution or readiness result, and a newly accepted alert still requires independent review before any submission.

For an incident review or relay archive with several records, keep the original alerts and saved acknowledgements together in a private directory. Create a manifest such as `archive/manifest.json`:

```json
[
  {"name":"mt5-case","alert":"mt5-alert.json","ack":"mt5-ack.json"},
  {"name":"solana-case","alert":"solana-alert.json","ack":"solana-quote.json"}
]
```

```bash
python archive_report.py --manifest archive/manifest.json
```

The report contains counts of `matched`, `mismatched` and `invalid` pairs, and the named cases in manifest order. Each valid case contains the same report as the single-pair command, including mismatched field names and MT5 reconciliation guidance for partial or unknown outcomes. A manifest can mix saved simulated, partial/unknown and quote-only acknowledgements. An invalid pair gets a redacted diagnostic; later cases still run. Exit 0 means every pair matched; exit 2 means at least one mismatch and no invalid pairs; exit 1 means at least one invalid pair or an invalid manifest. A match does not authenticate an acknowledgement, establish execution, or permit a retry.

To include alerts whose response was never saved, use an explicit JSON null instead of an acknowledgement filename:

```json
[
  {"name":"mt5-missing","alert":"mt5-alert.json","ack":null},
  {"name":"solana-quote","alert":"solana-alert.json","ack":"solana-quote.json"}
]
```

Try the synthetic example:

```bash
python archive_report.py --manifest examples/archive/missing.json --review-summary
```

This reports `status: needs_review` and exits 3 even without `--require-clear-review`: one match and two missing acknowledgements (a currently accepted alert and a currently rejected alert). A manifest containing explicit nulls adds a `missing_acknowledgement` count. These cases are not comparisons: their historical outcome is unknown, they always enter the review queue, and redacted summaries show only current status, HTTP status and platform, with `mismatched_fields: null`. A missing or unreadable filename remains invalid evidence, not an explicit missing acknowledgement. If the original request ID was saved, use `"correlation":{"request_id":"relay-alert-001"}` with `ack: null`. Do not invent an acknowledgement ID; the correlation status is `acknowledgement_missing`, never matched. The request ID still participates in cross-case reuse review without being printed. Exit 1 for invalid evidence and exit 2 for a mismatch still take precedence over exit 3; all cases remain in the report. Existing saved-pair-only manifests retain their report shape and exit behavior.

The separate `review_queue` lists case names and machine-readable reasons in manifest order: `mt5_reconciliation_required` (partial or unknown acknowledgement, even if intent matched), `intent_mismatch` (compare the saved and expected fields), `validation_mismatch` (inspect changed validation behavior), `correlation_mismatch` (check the archived header pairing), `correlation_reuse` (inspect other manifest cases sharing a request or acknowledgement ID), `missing_acknowledgement` (recover the original response or reconcile with the relay and relevant terminal or broker records), or `invalid_pair` (inspect the redacted diagnostic and original evidence). A case can have multiple reasons. The queue is empty when no such cases are identified. It is an offline review aid, not a dispatch or retry list; the comparison status and exit codes remain unchanged. Always inspect the queue even when the command exits 0.

For automated review workflows, opt into `--require-clear-review` on either a single pair or a manifest:

```bash
python archive_report.py --manifest archive/manifest.json --require-clear-review
```

This returns exit 3 when all intent comparisons match but the saved evidence still requires review (for example, MT5 reconciliation or reused correlation IDs). Exit 1 (invalid evidence) and exit 2 (intent mismatch) retain precedence. Exit 0 means matching intent and no identified review item, not authenticated evidence or permission to dispatch or retry. The JSON report is unchanged and remains available on standard output for every successfully generated report, including exit 3. Without this option, existing exit behavior is unchanged.

For a compact review report that omits submitted values and manifest labels, add `--review-summary` to either the single-pair or manifest command:

```bash
python archive_report.py --manifest examples/archive/review.json --review-summary --require-clear-review
```

This produces `report_format: redacted_review_summary`, the comparison counts, and each case's one-based input index, comparison status, validated platform and acknowledgement status, and mismatched field names. The review queue uses indices instead of case names. Invalid pairs retain their status and review reason, but omit diagnostics; inspect the ordinary private report for details. Symbol and mint values, amounts, prices, order tickets, magic numbers, paths, labels, and provider metadata are not emitted. A single valid pair uses the same format with index 1. Invalid single inputs and invalid manifests retain the existing redacted stderr error and exit 1. The default full report, all comparison results, and exit codes (including exit 3 with `--require-clear-review`) remain unchanged. Review even the summary before sharing: it still reveals the number and types of cases, and it does not authenticate evidence, verify execution, or authorize a retry.

For spreadsheet-based incident triage, export the same redacted manifest metadata as CSV:

```bash
python archive_report.py --manifest examples/archive/missing.json --review-csv --require-clear-review > review.csv
```

This produces one row per case in manifest order, with a one-based index, comparison and acknowledgement status, current inspection status when available, correlation status and peer indices, mismatched fields, and review reasons. Multi-value cells use semicolons; an empty cell means no value was reported. Filter by nonempty `review_reasons` to find items requiring investigation. The export excludes case names, correlation IDs, raw alert values, prices, tickets, file paths and provider details. It is mutually exclusive with `--review-summary` and requires `--manifest`. The same exit codes and `--require-clear-review` behavior apply; keep the CSV even on exits 1, 2 or 3 if a valid manifest produced a report. A missing acknowledgement or a match does not establish historical execution, authenticity, or permission to retry. Inspect the original private evidence when investigating any row.

For automated incident-review gates, export redacted JUnit XML for a CI test-report collector:

```bash
python archive_report.py --manifest examples/archive/review.json --review-junit > archive-review.xml
python archive_report.py examples/archive/mt5-simulated.json examples/archive/mt5-alert.json --review-junit
python archive_report.py --missing-ack-alert examples/archive/mt5-alert.json --review-junit
```

This format supports a manifest, a single saved pair, or an explicitly missing acknowledgement without creating a manifest. It is mutually exclusive with the JSON summary and CSV formats and implies `--require-clear-review`. Each manifest position (or the single record as `case-01`) becomes a numbered test case: clear comparisons pass, outstanding review reasons become failures, and invalid evidence becomes an error. An unreadable or invalid manifest or single input produces one setup error. The XML contains only numbered cases and stable review reason codes, never fixture names, paths, request IDs, alert values or provider details. The manifest example exits 3 with one failure for the synthetic unknown MT5 outcome; `clean.json` exits 0, `mismatch.json` exits 2, and `mixed.json` exits 1. The single matching pair exits 0; the explicitly missing acknowledgement exits 3 with `missing_acknowledgement`, even if the current alert is valid. Retain the report on nonzero exits. Add `--require-correlation` for manifest reviews or `--detect-validation-drift` for saved acknowledgement evidence when relevant. A passing review does not authenticate evidence, establish execution or authorize retry; keep private source records for investigation.

If the relay archived both original and echoed `X-Wedge-Request-ID` headers, add an optional `correlation` object to a manifest entry:

```json
{
  "name": "mt5-case",
  "alert": "mt5-alert.json",
  "ack": "mt5-simulated.json",
  "correlation": {"request_id": "relay-alert-001", "acknowledgement_id": "relay-alert-001"}
}
```

Copy the values from the original request and response records independently. For saved acknowledgements, both are required when the object is present and must follow the same 1-to-128 ASCII-character ID contract as ingress. For an explicitly missing acknowledgement, only the request ID may be supplied. Malformed metadata invalidates the manifest. For valid evidence, the report adds a separate `correlation_comparison.status` (or `correlation_status` in the redacted summary). A mismatch makes the case mismatched and adds `correlation_mismatch` to the review queue, even when intent matches. Invalid alert or acknowledgement evidence still takes precedence. Neither report emits the ID values. Entries without the object retain their previous behavior: correlation was not checked.

Run the synthetic example to see two otherwise identical MT5 acknowledgements with different header pairing:

```bash
python archive_report.py --manifest examples/archive/correlation.json --review-summary --require-clear-review
```

It exits 2 with two matched cases and one correlation mismatch. The labels are fabricated, and matching archived IDs do not authenticate the evidence, establish unique delivery, prove execution, or permit a retry.

To identify ambiguous correlation across cases, run the synthetic reuse example:

```bash
python archive_report.py --manifest examples/archive/correlation-reuse.json --review-summary --require-clear-review
```

Even when each request matches its own acknowledgement and all intents match, the same ID appearing in two or more cases (in either header role) adds `correlation_reuse` to each affected case's review queue. Both report formats include `correlation_reused_with`, the sorted one-based indices of other cases sharing an ID. An ID appearing in both headers of only one case is normal and is not flagged. No ID values are printed. Affected cases with invalid or mismatched evidence retain those outcomes and their existing review reasons. Reuse alone does not change comparison counts or the default exit status; `--require-clear-review` exits 3 if comparisons otherwise match. The synthetic example has two matched cases with a shared ID and one unrelated match; it exits 3 in strict mode. Review the original relay records for duplicate logging, reused identifiers or mispaired responses. This is not deduplication, authentication, or evidence that a trade was submitted twice. Try `python archive_report.py --manifest examples/archive/missing-correlation.json --review-summary` to see reuse between an alert without an acknowledgement and a saved pair. It exits 3 with both cases in the review queue; the missing historical outcome remains unknown.

For incident reviews where the relay is expected to archive correlation headers, require that evidence explicitly:

```bash
python archive_report.py --manifest examples/archive/clean.json --review-summary --require-correlation
```

This exits 3: both intent comparisons match, but neither synthetic case has recorded correlation metadata. `--require-correlation` requires a manifest and implies `--require-clear-review`. Omitted metadata adds `correlation_missing` to the case review queue and `correlation_status: not_recorded` to full, redacted JSON, and CSV case output, including cases with invalid or missing acknowledgement evidence. A missing acknowledgement with a recorded request ID still requires historical review, but is not missing correlation metadata. Exit 1 for invalid evidence and exit 2 for mismatches retain precedence. Exit 0 requires matching intent, recorded correlation metadata and no identified review items; it does not authenticate the evidence, establish delivery or execution, or permit a retry. Recover the actual archived headers rather than inventing IDs. Without this option, existing report shapes and exit behavior are unchanged.

Use 1 to 32 cases, with unique non-secret names (1 to 64 ASCII letters, digits, dots, underscores or hyphens, beginning with a letter or digit). The manifest is limited to 16 KiB; alert and acknowledgement size limits remain unchanged. All supplied file paths must be relative to and resolve inside the manifest's directory. Invalid manifest structure is rejected before processing; missing or invalid individual files are reported per case. The command never changes input files, calls execution adapters or makes external requests. Keep the report private: valid cases contain selected saved intent and quote or partial-fill fields.

### Correlate relay requests with acknowledgements

A trusted relay can attach an optional `X-Wedge-Request-ID` header to `/webhook/validate`, `/webhook/simulate`, or `/webhook`. The bridge echoes the same ID in the response header on handled successes and errors after authentication, including simulated acknowledgements, quote-only results and MT5 reconciliation responses. This lets a relay associate a response with its own alert record without changing the JSON payload or response envelope.

For example, rehearse a relay acknowledgement without contacting any provider (Bash, with the key already configured):

```bash
curl --silent --show-error --include \
  -H "X-Wedge-Key: $WEDGE_API_KEY" -H 'Content-Type: application/json' \
  -H 'X-Wedge-Request-ID: relay-alert-001' \
  --data '{"engine":"mt5","symbol":"EURUSD","action":"buy","volume":0.1}' \
  http://127.0.0.1:8000/webhook/simulate
```

Use a unique, non-secret ID per alert, with 1 to 128 ASCII letters, digits, dots, underscores, colons or hyphens. An omitted header leaves the response unchanged; malformed or repeated IDs return HTTP 400 without echoing the ID or dispatching an adapter. Authentication failures never echo it. Both URL spellings support the header, and the canonical operations document it in OpenAPI.

The ID is only an echoed correlation label. It is not stored, sent to providers, checked for uniqueness, or used to deduplicate requests. It does not prove that a trade was submitted or executed. For a lost or uncertain acknowledgement, reconcile with terminal or broker records before retrying; the ID cannot recover a missing result.

---

## 🎯 Connecting to TradingView
In your TradingView Alert settings, configure the alert:
1.  **Webhook URL**: `https://your-webhook-gateway.example/webhook` (use HTTPS and a trusted relay or gateway that adds the authentication header; do not expose the development server directly).
2.  **Message Body (JSON)**:
    ```json
    {
      "engine": "solana",
      "symbol": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
      "action": "buy",
      "volume": 100000000
    }
    ```
    Or for MetaTrader 5:
    ```json
    {
      "engine": "mt5",
      "symbol": "EURUSD",
      "action": "buy",
      "volume": 0.1
    }
    ```
3.  **HTTP Headers**: The request must include exactly one `X-Wedge-Key` header with your configured secret. Repeated authentication headers are rejected with HTTP 403, even if their values match. If the sender cannot set custom headers, use a trusted relay; do not put the key in the URL or alert body.

For Solana, `volume` is a positive integer in raw units of the **input** token (wrapped SOL for buys, the specified mint for sells), limited to safely representable integers. The mint must be a base58-encoded 32-byte address; this checks its format, not whether the mint exists on-chain. For MT5, it is a positive lot size. Only `buy` and `sell` are accepted.

Wrapped SOL itself is not a valid target mint: both buy and sell would otherwise have identical input and output mints. These requests return HTTP 422 before adapter dispatch; direct executor calls reject them in both simulation and quote-only modes.

Both `/webhook` (the canonical URL) and `/webhook/` accept POST requests directly without a redirect, with identical authentication and body validation. Use the canonical URL when configuring a sender.

Response status is `simulated` for a dry run, `quote_only` for a Solana quote, `success` for a reported full MT5 execution, `partially_executed` for an MT5 partial fill, or `execution_unknown` when an MT5 submission cannot be reconciled from its result. Both partial and unknown executions return HTTP 200 and require reconciliation before another order is submitted. A partial fill includes the filled and requested volumes and order ticket; an unknown outcome is not a confirmed rejection. No simulated response contains a fake transaction signature or order ticket. Invalid payloads return 422, invalid keys return 403, and missing authentication configuration returns 503.

For both MT5 reconciliation statuses, `details` includes the validated `symbol`, `action`, `requested_volume` (lots), and `magic_number` (the request's MT5 magic number as a decimal string, preserving all 64-bit identifier digits in JavaScript clients). Use these fields alongside the original alert time and terminal or broker records. The magic number is not a unique order ID or deduplication key. An unknown outcome includes a review message but no invented ticket or filled volume; only a partial fill includes confirmed fill details. Do not retry an ambiguous submission merely because a matching record is not immediately visible.

**Inspect a saved reconciliation acknowledgement offline**

Save the original HTTP 200 response body for a partial or unknown MT5 outcome as `ack.json` (keep the original alert time and optional correlation ID separately). Create a concise, machine-readable review record without starting the server or contacting a terminal:

```bash
python reconciliation_report.py ack.json
```

The report includes the request context, `reconciliation_required: true`, and, for a partial outcome only, `reported_fill` with the reported volume, price and order ticket as a lossless decimal string ("0" means no ticket available). An unknown outcome never invents a fill or ticket. It omits free-text broker comments and marks the source as `saved_acknowledgement_unverified`: the file itself cannot prove authenticity or actual execution. Use the record for manual comparison with the original alert and terminal or broker records, not as permission to retry.

The command accepts only the two reconciliation acknowledgement shapes, as unambiguous UTF-8 JSON up to 64 KiB. Exit 0 means the record was parsed, not that reconciliation succeeded; exit 1 means the input could not be read or was invalid or unsupported. It does not interpret missing acknowledgements, other statuses or HTTP errors. No credentials, adapter imports, requests, order placement or notification configuration are needed.

To check whether the saved acknowledgement describes the same normalized intent as a rehearsed alert, save the original alert's MT5 response body from `/webhook/simulate` as `simulation.json` and compare the two files:

```bash
python reconciliation_report.py ack.json --simulation-file simulation.json
```

Both files are read locally; the comparison itself never calls an endpoint. The report adds `context_comparison` with status `matched` or `mismatched` and a list of differing fields (symbol, action, requested volume and magic number). Exit 2 indicates valid files with mismatching context; exit 1 indicates an unreadable or invalid file. Both saved MT5 acknowledgement shapes and simulated evidence must contain normalized symbols satisfying the ingress symbol rules and renderable UTF-8 JSON, including omitted metadata. Malformed evidence is invalid rather than a match or validation drift in an archive report. Exit 0 with matching context confirms only that the four reported fields agree, not that the records describe the same order, that execution occurred, or that a retry is safe. Continue to reconcile with original alert timestamps and terminal or broker records.

For incident archives containing saved MT5 acknowledgements and optional saved simulation
responses (but not necessarily the original raw alerts), review them together offline:

```bash
python reconciliation_report.py --manifest examples/archive/mt5-reconciliation-review.json
```

The synthetic example exits 3: one comparison matches and one has no independent
simulation. Use a private manifest directory with 1 to 32 entries, each containing
`ack` and `simulation` paths relative to that directory, or explicit JSON null
for an absent simulation. The manifest is limited to 16 KiB and each evidence
file to 64 KiB. Invalid evidence is reported by case index and side without
preventing review of later cases. The report omits paths, symbol and volume
values, tickets, magic numbers and broker text; it retains acknowledgement
status, comparison status, differing field names and the review requirement.
Exit 1 indicates invalid evidence or manifest, exit 2 a mismatch without invalid
evidence, and exit 3 valid evidence still requiring reconciliation (even if
every comparison matches). No batch result establishes execution or authorizes
retry. Review the original private records; no network or adapter calls occur.
The existing single-pair command and exit codes are unchanged.

For a CI test-report collector, export the same batch review as redacted JUnit XML:

```bash
python reconciliation_report.py --manifest examples/archive/mt5-reconciliation-review.json --review-junit > mt5-review.xml
```

Every valid case is a JUnit failure requiring manual reconciliation, even when
its independent simulation matches. Failures distinguish matched intent, mismatched
fields and missing simulation; invalid evidence is an error with the affected
side, and an invalid manifest is a setup error. Only numbered case positions,
known acknowledgement statuses, reason codes and known field names are included.
Exit codes remain 1, 2 and 3; the synthetic example intentionally exits 3 with
two failures. Retain the report on nonzero exits. This offline review neither
verifies a fill nor authorizes retry.

The generated OpenAPI contract at `/openapi.json` (interactive documentation at `/docs`) describes webhook authentication, ingress errors and adapter failures. The request schema includes example payloads for both engines. Use examples only in a simulation-only environment; the examples do not override the server's execution settings. Its HTTP 200 acknowledgement schema describes six typed variants, identified by `status` and `platform`: two simulated variants, Solana quote-only, and MT5 full, partial and unknown outcomes. HTTP 200 is an acknowledgement, not necessarily a confirmed execution: inspect the response `status`, especially `partially_executed` and `execution_unknown`, before deciding whether to submit another order.

The quote-only schema describes the validated input and output mints, decimal-string raw amounts, exact-input swap mode and slippage while retaining additional provider metadata. MT5 partial and unknown variants expose the original request context for reconciliation; an unknown outcome has no confirmed fill or ticket. Existing JSON responses are unchanged. The MT5 ticket remains an unsigned 64-bit JSON integer, so clients that use JavaScript numbers should use a lossless parser for large tickets. The typed schemas document existing responses without introducing response validation after an order might have been submitted.

**Compare a saved Solana quote with its simulation offline**

Save the JSON response body of a Solana `/webhook/simulate` request as `simulation.json` and an already captured `quote_only` acknowledgement as `quote.json`. To inspect both without requesting another quote:

```bash
python quote_report.py quote.json simulation.json
```

The report checks both acknowledgement shapes and the quote's internal exact-input and minimum-output constraints, then compares input mint, output mint, raw input amount and slippage basis points. It retains quoted and minimum output amounts as decimal strings (including full unsigned 64-bit values), omits provider metadata and free-text comments, and identifies the source as unverified. Exit 0 means matching reported intent, exit 2 means valid but differing intent (with differing field names), and exit 1 means invalid or unreadable input. Quote files are limited to 2 MiB and simulation files to 64 KiB, both unambiguous UTF-8 JSON. This command uses only local files: it does not fetch a quote, call a webhook, use a wallet or establish authenticity, liquidity, current pricing, or execution. It does not authorize any transaction.

If the independent simulation acknowledgement was not saved, inspect the quote alone explicitly:

```bash
python quote_report.py examples/archive/solana-quote.json --inspect-only
```

This example uses a fabricated quote, not market data. The command applies the same saved-quote size, JSON, mint, exact-input and minimum-output checks without reading or generating a simulation. The result marks `context_comparison.status` as `not_compared` and `mismatched_fields` as `null`; exit 0 means only that the quote passed its internal checks, not that it matched an independently recorded alert or simulation. Invalid evidence exits 1. Omitting both the simulation file and `--inspect-only`, or supplying both, is a usage error (exit 2). Recover independent evidence for a comparison; do not treat an inspection as authorization to submit or retry anything.

For several saved quotes with or without independent simulation acknowledgements, run a redacted batch review:

```bash
python quote_report.py --manifest examples/archive/quote-review.json
```

The synthetic example intentionally exits 3: one comparison matches and one quote
passes its internal checks without independent simulation evidence. The two rows
reuse the same fabricated quote to demonstrate the two review paths. For your own
private evidence, create a manifest like this:

```json
[
  {"quote":"quote-a.json","simulation":"simulation-a.json"},
  {"quote":"quote-b.json","simulation":null}
]
```

Use 1 to 32 cases in an unambiguous UTF-8 JSON manifest of at most 16 KiB.
Each quote and simulation path must be relative to and resolve inside the
manifest directory; use explicit `null` only if no independent simulation was
recorded. The existing per-acknowledgement size and validation limits apply.
The report contains counts and one-based case indices, comparison status,
changed normalized field names, and the affected evidence side for invalid
records. It omits paths, mints, amounts, provider metadata, and free text from
the saved records. Invalid cases do not prevent review of later cases.

Exit 0 means every comparison matched; exit 1 means invalid evidence or manifest;
exit 2 means mismatched intent without invalid evidence; exit 3 means at least
one internally valid quote was not compared, without invalid or mismatched
evidence. Retain the report on nonzero exits; use the corresponding private
single-record command to inspect details. An invalid manifest emits a redacted
error instead of a case report. This mode cannot be combined with positional
files or `--inspect-only`. No files are modified, no quotes are requested, and
no comparison establishes authenticity, liquidity, current pricing, execution,
or permission to submit or retry a transaction.

For a CI test-report collector, export the same batch review as redacted JUnit XML:

```bash
python quote_report.py --manifest examples/archive/quote-review.json --review-junit > quote-review.xml
```

Each numbered case is a test: matched intent passes, mismatched intent and missing
independent simulation evidence are failures, and invalid evidence is an error.
The report includes only stable reason codes, known changed field names, and the
invalid evidence side. Invalid manifests produce a single setup error. The exit
codes remain 0, 1, 2 and 3; the synthetic example intentionally exits 3 with one
failure. Retain the report on nonzero exits. This is an offline evidence review,
not an execution, quote authenticity, or retry authorization check.

HTTP 422 validation responses use a `detail` array of issues, each with a `loc` path (field names or numeric positions), a `msg` message and a `type` error code. This contract covers malformed JSON, invalid payloads and duplicate JSON members. Validation errors identify known fields but do not echo submitted values or unknown field names. Multiple unknown fields produce one body-level `extra_forbidden` error.

Webhook authentication is checked before reading the request body. Missing, invalid or repeated keys return HTTP 403 (HTTP 503 if authentication is not configured), even for malformed, oversized or stalled uploads. Authenticated webhook POST bodies are limited to 16 KiB (16,384 bytes). Larger requests return HTTP 413 before JSON parsing or adapter dispatch. The limit counts actual bytes received, including streamed requests without a Content-Length header. The entire body must arrive within ten seconds of the application starting to read it; slow or stalled uploads return HTTP 408 before dispatch. This deadline does not limit order execution or notification delivery. Configure equivalent request-size and timeout limits at the reverse proxy for defense in depth.

After authentication, a single valid `Content-Length` larger than 16,384 bytes is rejected immediately with HTTP 413, without waiting for any body bytes. Invalid, repeated or combined lengths, or a request declaring both `Transfer-Encoding` and `Content-Length`, return HTTP 400 before the body is read. If `Transfer-Encoding` is present, only a single case-insensitive `chunked` value is accepted; empty, repeated, combined or unsupported transfer codings return HTTP 400. A supplied length must match the complete body in bytes; a mismatch within the size limit also returns HTTP 400 before adapter dispatch. If a streamed chunk exceeds the declared length, the application rejects the request immediately rather than waiting for the rest of the upload. The independent streamed byte limit is checked first for each received chunk, including with understated lengths and ordinary chunked requests without a Content-Length header. HTTP framing validation at the server and reverse proxy remains necessary; the application checks only the headers and body delivered to it by ASGI.

Send the complete webhook representation in one request. Any `Content-Range` header (including an empty or repeated value) returns HTTP 400 after authentication and before reading the body. Partial or resumable uploads are not supported.

Send uncompressed JSON without a `Content-Encoding` header (a single case-insensitive `identity` value is also accepted). Unsupported, empty, repeated or combined content encodings return HTTP 415 with `Accept-Encoding: identity` after authentication and before any body bytes are read. The webhook does not decompress requests.

Set `Content-Type: application/json` (JSON-suffixed application media types and ordinary parameters such as `charset=utf-8` are also accepted). Explicitly non-JSON, empty, repeated or comma-containing Content-Type headers return HTTP 415 after authentication and before the body is read. Media type and parameter names must use ASCII tokens; malformed parameter values and repeated parameter names (case-insensitive, even with identical values) are rejected. Well-formed quoted parameters, including escaped quotes and semicolons, remain supported. An absent header retains the framework's default handling; always set the header for compatibility.

Encode webhook JSON as UTF-8 without a byte-order mark (BOM). UTF-16/32, invalid UTF-8, BOM-prefixed bodies and raw NUL bytes return HTTP 400 before adapter dispatch. Valid UTF-8 characters may span streamed chunks; ordinary JSON escapes remain supported.

Webhook JSON is limited to 64 nested objects or arrays, counting the root container as level one. Deeper bodies return HTTP 400 before JSON decoding or adapter dispatch. Brackets and braces inside JSON strings do not count toward the limit.

Webhook JSON integer literals are limited to 640 decimal digits (excluding the sign), regardless of Python's process-wide integer conversion limit. Longer integer literals return HTTP 400 before decoding or adapter dispatch. Quoted strings and decimal or exponent notation retain their existing validation rules.

Unrelated POST routes are handled by the router without buffering their request bodies; unknown paths return HTTP 404 and unsupported methods return HTTP 405. The application-level upload limit applies to webhook routes, not future unrelated upload endpoints.

Webhook symbols containing control characters (including NUL, tabs and line breaks), Unicode line or paragraph separators, explicit bidirectional formatting controls, or invalid Unicode are rejected before whitespace normalization or adapter dispatch, even at the beginning or end of the identifier. This keeps symbols from injecting lines or changing the display direction of alerts. Ordinary surrounding spaces are still trimmed, and broker-specific suffixes, punctuation, ordinary Unicode letters and internal spaces remain supported for MT5. The MT5 executor also rejects malformed symbols when called directly, including in simulation mode.

MT5 lot sizes must be positive finite numbers, and magic numbers must be integers from 0 through `2**63 - 1`. Boolean values and numeric strings are not accepted. The same numeric checks apply to direct executor calls before either simulation or terminal access. The shared webhook `slippage` field is validated against the exact decimal range of 0 through 100 for both engines, even when a value outside that range would round to a permitted float. MT5 does not use this field to set terminal deviation.

JSON object member names must be unique, even when repeated names have identical values or use different escape sequences. Duplicate members anywhere in the body return HTTP 422 with a body-level `duplicate_json_key` error, without dispatching an adapter or exposing the submitted names or values.

Unquoted `NaN`, `Infinity` and `-Infinity` are not valid JSON. They return HTTP 422 with a body-level `json_invalid` error wherever they appear, including in otherwise unknown fields, before adapter dispatch. Quoted strings remain subject to normal field validation.

Solana amounts must also be exact integers in the original JSON, before floating-point conversion. Fractional values that would round to an integer are rejected with HTTP 422 and a `solana_raw_amount` error on `volume`. Integer-valued decimal and exponent notation remain supported within the safe range.

Solana quote slippage is a numeric percentage from 0 to 100. The adapter converts it to whole basis points using decimal arithmetic, rounding down any sub-basis-point precision (for example, 1.139% becomes 113 basis points). The original JSON decimal is checked and preserved so values just outside the permitted range cannot round into it, and values just below a basis-point boundary cannot round up. Boolean values, numeric strings, and non-finite numbers are rejected at both input boundaries.

The experimental Solana quote path explicitly requests an exact-input quote and checks that the returned mints, input amount, swap mode and slippage match the request. The output must be a positive unsigned 64-bit raw amount encoded as a decimal string. The minimum output (`otherAmountThreshold`) must also be a decimal string between the output reduced by the requested slippage (rounded down to raw units) and the quoted output itself. Error payloads, missing or inconsistent thresholds, mismatched quotes, duplicate JSON object members (including nested members) and responses that cannot be rendered as valid UTF-8 JSON are reported as a redacted HTTP 500 failure, not a successful quote. These checks do not verify liquidity, price accuracy or the safety of a route; no transactions are signed or submitted.

Discord and Telegram notifications are best-effort and run after the HTTP response is sent, so a slow notification service does not delay the webhook acknowledgement. Each provider has an independent five-second delivery deadline; a stalled Discord request is cancelled so Telegram can still be attempted. A delivery failure is logged without changing the execution outcome or retrying the order. Notifications are not durably queued and can be lost if the process stops. Discord mentions are disabled, and Telegram alerts use plain text so symbols do not interfere with message parsing.

Notification delivery checks the provider's HTTP status and closes the response without reading or decompressing its body. Redirects are rejected rather than followed, so notification requests are not forwarded to a redirected destination. The application does not accumulate response bodies in memory or wait for them before proceeding to the next provider. A successful HTTP status does not independently confirm that the provider displayed the message.

HTTPX request logs and HTTPcore transport debug logs are suppressed only within notification requests because Discord webhook URLs and Telegram bot URLs contain credentials, and transport traces can include sensitive response headers or exceptions. Other HTTP traffic retains its normal logging, and notification failures retain provider-specific, redacted warnings. Avoid logging notification URLs in external proxies or custom instrumentation as well.

Experimental Solana quotes have a five-second overall asynchronous request deadline in addition to HTTPX's per-operation timeouts. A stalled request is cancelled and reported as a redacted HTTP 500 failure; no automatic retry or transaction submission occurs.

Only upstream HTTP 200 responses without a Content-Range header are eligible for quote validation. Other success statuses (including 202 Accepted and 206 Partial Content), redirects (which are never followed), or an unexpected Content-Range header even on HTTP 200 are rejected before reading the body and return the same redacted HTTP 500 failure.

Quote responses are streamed and limited to 256 KiB (262,144 bytes) before JSON parsing, even if the upstream server omits Content-Length. A supplied Content-Length must be a single valid, positive decimal byte count within the limit; zero, invalid, repeated, combined or oversized declarations are rejected before reading any response bytes. Responses that declare both Transfer-Encoding and Content-Length are also rejected before reading the body. If Transfer-Encoding is present, only a single case-insensitive `chunked` value is accepted; empty, repeated, combined or unsupported transfer codings are rejected before reading the body. The actual body must match the declared length exactly, and the streamed byte limit always applies. The adapter requests uncompressed responses and accepts only an absent Content-Encoding header or a single case-insensitive `identity` value. Empty, repeated, combined or unsupported encodings are rejected before reading the body. Conflicting framing, invalid lengths, oversized bodies or invalid encodings fail with the same redacted HTTP 500 error; no partial quote is returned.

If a streamed quote chunk exceeds the remaining declared length, the adapter closes the response immediately without consuming subsequent chunks, even when the total received bytes are still below the 256 KiB limit.

The quote client also requests JSON (`Accept: application/json`). An explicitly non-JSON, empty, repeated or comma-containing Content-Type is rejected before the response body is read, with the same redacted HTTP 500 failure. A single `application/json` or JSON-suffixed application media type is accepted with the same ASCII token, parameter syntax and unique parameter-name requirements as webhook ingress. A missing Content-Type remains compatible, but the body must still pass all JSON and quote validation checks.

Quote bodies must contain UTF-8 JSON without a byte-order mark. UTF-16, UTF-32, invalid UTF-8, BOM-prefixed bodies and raw NUL bytes are rejected before JSON parsing with the same redacted HTTP 500 failure, even when the upstream declares a JSON media type. Valid UTF-8 characters may span streamed chunks; ordinary JSON escapes remain supported.

Quote JSON is limited to 64 nested object or array levels, counting the root object as level one. Deeper responses are rejected before recursive JSON decoding with the same redacted HTTP 500 failure; braces and brackets in quoted strings do not count toward the limit.

Quote JSON also rejects non-finite numeric values and integer literals longer than 640 decimal digits (excluding the sign), before conversion to Python integers. The integer limit applies even when the interpreter's own conversion limit is disabled. Normal unsigned 64-bit amounts and integer metadata remain supported; raw quote amounts must still use decimal strings.

MT5 validates the selected tick price (ask for a buy, bid for a sell) before submitting an order. Missing, non-numeric, non-finite, zero, or negative prices cause a pre-submission failure. MT5 terminal shutdown failures are logged on a best-effort basis and do not replace a confirmed order result or the original execution error, even if logging fails. The `execution_unknown` acknowledgement also survives a logging failure. Inspect local diagnostics if shutdown fails; do not assume an order was rejected solely because cleanup failed.

If MT5's order submission call raises an exception, returns no result, returns malformed or incomplete execution details, or returns a code that does not confirm a fill or a recognized rejection, the webhook acknowledges the request with HTTP 200 and `status: execution_unknown`. This includes placed or locked requests, processing errors, timeouts, connection failures, unexpected order states, and unrecognized return codes. This conservative policy is neither a success nor a confirmed rejection: reconcile the order in the terminal or with the broker before any retry. Recognized rejection codes (such as invalid volume, closed market, or insufficient funds) still return HTTP 500. The bridge does not automatically retry or provide durable deduplication.

MT5 fill responses must be consistent with the requested volume: a full fill must match it exactly, a partial fill must be smaller, and the reported execution price must be positive. Inconsistent results return `execution_unknown` (HTTP 200), not a success or a retryable failure. Even small discrepancies require reconciliation rather than an assumed fill.

Broker result fields must also be readable and representable as finite numbers and valid UTF-8 JSON. Order tickets must be unsigned 64-bit integers (`0` through `2**64 - 1`); zero remains permitted when no order ticket is available. Exceptions while reading the broker's result, out-of-range ticket values, oversized numeric values, or malformed text that cannot be rendered safely require reconciliation instead of returning a retryable HTTP error after submission.

## Development tests

Run the offline regression suite (no real orders, wallet keys, or network notifications):

```bash
python -m unittest discover -s tests -v
```

The test module overrides inherited execution flags and notification settings, substitutes the native MT5 adapter, and rejects unexpected real HTTP transport calls. Tests of enabled modes use explicit mocks. The separate Windows CI import check still verifies native MT5 availability without connecting to a terminal.

## Disclaimer
This software is for educational purposes only. Automated trading involves significant risk. Always test configurations on demo/paper accounts before exposing live capital.

## License

This repository currently does not declare a license. Do not assume that public access grants permission to redistribute or modify the software; contact the repository owner for licensing terms.

---

*If you find this project helpful, please consider leaving a star.*
