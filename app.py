import asyncio
import os
import hmac
import json
import logging
import re
from contextvars import ContextVar
from decimal import Context, Decimal, DecimalException, InvalidOperation
import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security.api_key import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator, model_validator
from typing import Annotated, Literal
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

# Import executors
from http_framing import HTTPBodyTooLarge, InvalidHTTPFraming, declared_body_length
from json_limits import decode_json_wire_text, exceeds_json_depth, exceeds_json_integer_digits, is_supported_json_media_type
from mt5_executor import MAX_MT5_MAGIC_NUMBER, MAX_MT5_ORDER_TICKET, MT5ExecutionUnknown, execute_mt5_order, has_invalid_symbol_characters, is_valid_mt5_symbol, mt5_execution_mode, simulated_mt5_details
from solana_executor import MAX_SAFE_RAW_AMOUNT, WSOL_MINT, execute_solana_swap, is_valid_mint_address, is_valid_raw_amount, solana_execution_mode, simulated_solana_details

MAX_WEBHOOK_BODY_BYTES = 16 * 1024
MAX_WEBHOOK_JSON_DEPTH = 64
MAX_WEBHOOK_INTEGER_DIGITS = 640
WEBHOOK_BODY_TIMEOUT_SECONDS = 10.0
REQUEST_ID_HEADER = "X-Wedge-Request-ID"
REQUEST_ID_PATTERN = r"[A-Za-z0-9._:-]{1,128}"


class _WebhookBodyTooLarge(Exception):
    pass


class _InvalidWebhookFraming(Exception):
    pass


def _declared_webhook_length(headers: Headers) -> int | None:
    # Webhooks require a complete representation, not a partial upload.
    if "content-range" in headers:
        raise _InvalidWebhookFraming()
    try:
        return declared_body_length(headers.getlist("content-length"),
                                    headers.getlist("transfer-encoding"), MAX_WEBHOOK_BODY_BYTES)
    except InvalidHTTPFraming:
        raise _InvalidWebhookFraming() from None
    except HTTPBodyTooLarge:
        raise _WebhookBodyTooLarge() from None


class WebhookBodyLimitMiddleware:
    """Bound webhook uploads and prevent caching operational responses."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def _read_body(self, receive: Receive, declared_length: int | None) -> bytes | None:
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            chunk = message.get("body", b"")
            if len(chunk) > MAX_WEBHOOK_BODY_BYTES - len(body):
                raise _WebhookBodyTooLarge()
            if declared_length is not None and len(chunk) > declared_length - len(body):
                raise _InvalidWebhookFraming()
            body.extend(chunk)
            if not message.get("more_body", False):
                return bytes(body)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        root_path = scope.get("root_path", "")
        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path):]
        is_webhook = scope["method"] == "POST" and path in (
            "/webhook", "/webhook/", "/webhook/validate", "/webhook/validate/",
            "/webhook/simulate", "/webhook/simulate/"
        )
        is_probe = scope["method"] in ("GET", "HEAD") and path in (
            "/health", "/health/", "/ready", "/ready/", "/capabilities", "/capabilities/"
        )
        request_id = None
        if is_webhook or is_probe:
            original_send = send

            async def send_no_store(message):
                if message["type"] == "http.response.start":
                    response_headers = MutableHeaders(scope=message)
                    response_headers["Cache-Control"] = "no-store"
                    if request_id is not None:
                        response_headers[REQUEST_ID_HEADER] = request_id
                await original_send(message)

            send = send_no_store

        if not is_webhook:
            # Leave other requests to routing without buffering their bodies.
            await self.app(scope, receive, send)
            return

        # Reject unauthenticated webhook uploads before consuming any body bytes.
        headers = Headers(scope=scope)
        try:
            _require_api_key(headers.getlist(API_KEY_NAME))
        except HTTPException as exc:
            await JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})(scope, receive, send)
            return

        # Correlate handled responses only after authenticating the relay.
        request_ids = headers.getlist(REQUEST_ID_HEADER)
        if request_ids:
            if len(request_ids) != 1 or re.fullmatch(REQUEST_ID_PATTERN, request_ids[0]) is None:
                await JSONResponse(status_code=400, content={"detail": "Invalid webhook request ID."})(scope, receive, send)
                return
            request_id = request_ids[0]

        # The webhook accepts only uncompressed JSON. Do not read bodies whose
        # declared encoding is unsupported or ambiguous.
        encodings = headers.getlist("content-encoding")
        if encodings and (len(encodings) != 1 or encodings[0].strip(" \t").lower() != "identity"):
            response = JSONResponse(
                status_code=415,
                content={"detail": "Unsupported webhook content encoding."},
                headers={"Accept-Encoding": "identity"},
            )
            await response(scope, receive, send)
            return

        if not is_supported_json_media_type(headers.getlist("content-type")):
            response = JSONResponse(status_code=415, content={"detail": "Unsupported webhook media type."})
            await response(scope, receive, send)
            return

        try:
            # Validate framing before reading, while independently limiting actual bytes.
            declared_length = _declared_webhook_length(headers)
            # One deadline for the entire body, not a fresh timeout per chunk.
            buffered = await asyncio.wait_for(
                self._read_body(receive, declared_length), timeout=WEBHOOK_BODY_TIMEOUT_SECONDS
            )
            if buffered is not None and declared_length is not None and len(buffered) != declared_length:
                raise _InvalidWebhookFraming()
        except _InvalidWebhookFraming:
            response = JSONResponse(status_code=400, content={"detail": "Invalid webhook body framing."})
            await response(scope, receive, send)
            return
        except _WebhookBodyTooLarge:
            response = JSONResponse(status_code=413, content={
                "detail": f"Webhook body exceeds {MAX_WEBHOOK_BODY_BYTES} bytes."
            })
            await response(scope, receive, send)
            return
        except asyncio.TimeoutError:
            response = JSONResponse(status_code=408, content={"detail": "Webhook body read timed out."})
            await response(scope, receive, send)
            return

        if buffered is None:
            return

        try:
            text = decode_json_wire_text(buffered)
        except ValueError:
            response = JSONResponse(status_code=400, content={
                "detail": "Webhook body must be UTF-8 JSON without a BOM."
            })
            await response(scope, receive, send)
            return

        if exceeds_json_depth(text, MAX_WEBHOOK_JSON_DEPTH):
            response = JSONResponse(status_code=400, content={
                "detail": f"Webhook JSON exceeds {MAX_WEBHOOK_JSON_DEPTH} nesting levels."
            })
            await response(scope, receive, send)
            return

        # FastAPI decodes the body before route dependencies run. Keep integer
        # conversion bounded regardless of Python's process-wide digit limit.
        if exceeds_json_integer_digits(text, MAX_WEBHOOK_INTEGER_DIGITS):
            response = JSONResponse(status_code=400, content={
                "detail": "Webhook JSON exceeds the integer digit limit."
            })
            await response(scope, receive, send)
            return

        async def replay_body():
            nonlocal buffered
            if buffered is not None:
                message = {"type": "http.request", "body": buffered, "more_body": False}
                buffered = None
                return message
            return await receive()

        await self.app(scope, replay_body, send)


app = FastAPI(
    title="Trading Webhook Wedge",
    description=(
        "A simulation-first webhook bridge for TradingView alerts and custom scripts. "
        "MetaTrader 5 defaults to simulation; terminal execution requires explicit server opt-in. "
        "Solana supports simulation and experimental quotes only; it never signs or submits transactions."
    ),
    version="1.0.0"
)
app.add_middleware(WebhookBodyLimitMiddleware)

API_KEY = os.getenv("WEDGE_API_KEY", "")
API_KEY_NAME = "X-Wedge-Key"
api_key_header = APIKeyHeader(
    name=API_KEY_NAME,
    auto_error=False,
    description=(
        "Send exactly one X-Wedge-Key header containing the configured bearer key. "
        "This is not a cryptographic signature. Use HTTPS and a trusted relay if the sender "
        "cannot set custom headers; never put the key in the URL or body."
    ),
)
logger = logging.getLogger(__name__)


@app.exception_handler(RequestValidationError)
async def invalid_payload(request, exc: RequestValidationError):
    # Unknown field names are also untrusted input; report them once without echoing them.
    details = []
    unknown_field_reported = False
    for error in exc.errors():
        if error["type"] == "extra_forbidden":
            if unknown_field_reported:
                continue
            unknown_field_reported = True
            details.append({"loc": ["body"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"})
        else:
            details.append({"loc": error["loc"], "msg": error["msg"], "type": error["type"]})
    return JSONResponse(status_code=422, content={"detail": details})

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
NOTIFICATION_TIMEOUT_SECONDS = 5.0
_notification_http_active = ContextVar("notification_http_active", default=False)


class _NotificationHTTPLogFilter(logging.Filter):
    def filter(self, record):
        # HTTPX logs full URLs; HTTPcore traces can expose headers or exceptions.
        # Suppress only notification requests, not concurrent quote traffic.
        return not _notification_http_active.get()


# Logger filters are not inherited by descendants; attach to the transport's
# emitting loggers as well as HTTPX itself.
_notification_log_filter = _NotificationHTTPLogFilter()
for _logger_name in (
    "httpx", "httpcore", "httpcore.connection", "httpcore.http11",
    "httpcore.http2", "httpcore.proxy", "httpcore.socks",
):
    logging.getLogger(_logger_name).addFilter(_notification_log_filter)

def _require_configured_api_key() -> str:
    # A configured key must survive HTTP header transport without normalization.
    # Commas are ambiguous because intermediaries can combine repeated headers.
    if (
        not API_KEY
        or any(not "!" <= char <= "~" or char == "," for char in API_KEY)
        or API_KEY in ("default-secure-wedge-key", "your-super-secure-webhook-key")
    ):
        raise HTTPException(status_code=503, detail="Webhook authentication is not configured.")
    return API_KEY


def _require_api_key(header_values: list[str]) -> str:
    configured_key = _require_configured_api_key()
    # Reject ambiguous credentials instead of relying on the first header value.
    if len(header_values) != 1:
        raise HTTPException(status_code=403, detail="Invalid X-Wedge-Key.")
    header_key = header_values[0]
    if header_key and hmac.compare_digest(header_key.encode("utf-8"), configured_key.encode("utf-8")):
        return header_key
    raise HTTPException(status_code=403, detail="Invalid X-Wedge-Key.")


async def get_api_key(request: Request, header_key: str | None = Depends(api_key_header)):
    # Keep route-level authentication and the OpenAPI security scheme as defense in depth.
    return _require_api_key(request.headers.getlist(API_KEY_NAME))


class _DuplicateJSONMember(ValueError):
    pass


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _DuplicateJSONMember()
    return result


def _reject_json_constant(_value: str):
    # Python's decoder accepts NaN and Infinity by default; JSON does not.
    raise ValueError("Non-standard JSON constant.")


def _parse_json_decimal(value: str) -> Decimal:
    # Decimal construction is exact, but unrepresentable exponents can produce
    # NaN instead of raising if the caller has disabled the InvalidOperation trap.
    return Decimal(value, context=Context(traps=[InvalidOperation]))


async def validate_raw_json(request: Request) -> Decimal | None:
    # FastAPI's decoded body has already lost duplicate keys and decimal precision.
    # Inspect the cached raw bytes before allowing adapter dispatch.
    body = await request.body()
    if not body:
        return
    try:
        raw = json.loads(
            body, object_pairs_hook=_unique_json_object, parse_float=_parse_json_decimal,
            parse_constant=_reject_json_constant,
        )
    except _DuplicateJSONMember:
        raise HTTPException(status_code=422, detail=[{
            "loc": ["body"],
            "msg": "Duplicate JSON object members are not permitted",
            "type": "duplicate_json_key",
        }]) from None
    except (ValueError, RecursionError, DecimalException):
        raise HTTPException(status_code=422, detail=[{
            "loc": ["body"],
            "msg": "Invalid JSON body",
            "type": "json_invalid",
        }]) from None

    if isinstance(raw, dict) and raw.get("engine") in ("mt5", "solana"):
        engine = raw["engine"]
        volume = raw.get("volume")
        if engine == "solana" and isinstance(volume, Decimal) and volume != volume.to_integral_value():
            raise HTTPException(status_code=422, detail=[{
                "loc": ["body", "volume"],
                "msg": "Solana volume must be an integer in raw input units",
                "type": "solana_raw_amount",
            }])

        slippage = raw.get("slippage")
        if isinstance(slippage, Decimal):
            if not 0 <= slippage <= 100:
                raise HTTPException(status_code=422, detail=[{
                    "loc": ["body", "slippage"],
                    "msg": f"{'Solana' if engine == 'solana' else 'MT5'} slippage must be between 0 and 100 percent",
                    "type": f"{engine}_slippage_range",
                }])
            # Only the Solana adapter uses slippage; preserve its original decimal.
            if engine == "solana":
                return slippage
    return None


async def _post_notification(url: str, payload: dict):
    token = _notification_http_active.set(True)
    try:
        async with httpx.AsyncClient() as client:
            # Only the HTTP status is used; do not buffer or decode provider bodies.
            async with client.stream("POST", url, json=payload, follow_redirects=False) as response:
                response.raise_for_status()
    finally:
        _notification_http_active.reset(token)


def _warn_safely(message: str, *args):
    # Diagnostics must not interrupt acknowledgements or notification fallback.
    try:
        logger.warning(message, *args)
    except Exception:
        pass


async def send_notification(title: str, message: str, success: bool = True):
    # 1. Discord Alerts
    if DISCORD_WEBHOOK_URL:
        color = 3066993 if success else 15158332
        payload = {
            "allowed_mentions": {"parse": []},
            "embeds": [{
                "title": title,
                "description": message,
                "color": color
            }]
        }
        try:
            # HTTPX's per-operation timeouts do not cap total delivery time.
            await asyncio.wait_for(
                _post_notification(DISCORD_WEBHOOK_URL, payload),
                timeout=NOTIFICATION_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _warn_safely("Discord notification failed (%s)", type(e).__name__)

    # 2. Telegram Alerts
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        emoji = "✅" if success else "❌"
        text = f"{emoji} {title}\n\n{message}"
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        try:
            await asyncio.wait_for(
                _post_notification(url, {"chat_id": TELEGRAM_CHAT_ID, "text": text}),
                timeout=NOTIFICATION_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _warn_safely("Telegram notification failed (%s)", type(e).__name__)


async def notify_safely(title: str, message: str, success: bool = True):
    # A notification failure must never turn an executed order into a retryable error.
    try:
        await send_notification(title, message, success=success)
    except Exception as e:
        _warn_safely("Notification dispatch failed (%s)", type(e).__name__)


class AlertPayload(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={"examples": [
            {"engine": "mt5", "symbol": "EURUSD", "action": "buy", "volume": 0.1},
            {
                "engine": "solana",
                "symbol": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                "action": "buy",
                "volume": 100000000,
            },
        ]},
    )

    engine: Literal["mt5", "solana"]
    symbol: str = Field(
        min_length=1, max_length=128,
        description="MT5 broker symbol or Solana base58-encoded 32-byte mint address other than wrapped SOL.",
    )
    action: Literal["buy", "sell"]
    volume: float = Field(
        gt=0, allow_inf_nan=False, strict=True,
        description=(
            "Positive MT5 lot size, or exact positive Solana integer in raw input units "
            f"(up to {MAX_SAFE_RAW_AMOUNT}; wrapped SOL for buys, specified mint for sells)."
        ),
    )
    slippage: float = Field(
        default=1.0, ge=0, le=100, allow_inf_nan=False, strict=True,
        description="Percentage; Solana converts to whole basis points rounded down; not used by MT5.",
    )
    magic_number: int = Field(
        default=123456, ge=0, le=MAX_MT5_MAGIC_NUMBER, strict=True,
        description=f"MT5 order identifier (magic number), integer from 0 to {MAX_MT5_MAGIC_NUMBER}; not used by Solana.",
        json_schema_extra={"format": "int64"},
    )

    @field_validator("symbol", mode="before")
    @classmethod
    def reject_raw_symbol_controls(cls, value):
        # Reject malformed input before Pydantic strips surrounding whitespace.
        if isinstance(value, str) and has_invalid_symbol_characters(value):
            raise ValueError("Symbol must not contain control characters, line separators or invalid Unicode.")
        return value

    @model_validator(mode="after")
    def validate_solana_amount(self):
        if self.engine == "solana":
            if not is_valid_raw_amount(self.volume):
                raise ValueError("Solana volume must be a positive, safely representable integer in raw input units.")
            if not is_valid_mint_address(self.symbol):
                raise ValueError("Solana symbol must be a base58-encoded 32-byte mint address.")
            if self.symbol == WSOL_MINT:
                raise ValueError("Solana swap requires a mint other than wrapped SOL.")
        elif not is_valid_mt5_symbol(self.symbol):
            raise ValueError("MT5 symbol must not contain control characters, line separators or invalid Unicode.")
        return self

class WebhookError(BaseModel):
    detail: str


class WebhookValidationIssue(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class WebhookValidationError(BaseModel):
    detail: list[WebhookValidationIssue]


class WebhookValidationResult(BaseModel):
    status: Literal["valid"]
    engine: Literal["mt5", "solana"]


class MT5SimulationDetails(BaseModel):
    mock: Literal[True]
    symbol: str
    action: Literal["buy", "sell"]
    volume: float = Field(gt=0, allow_inf_nan=False, description="Requested lot size.")
    magic_number: str = Field(
        pattern=r"^(0|[1-9][0-9]{0,18})$",
        description=f"MT5 magic number from 0 to {MAX_MT5_MAGIC_NUMBER}, encoded as a decimal string.",
    )
    comment: str


class SolanaSimulationDetails(BaseModel):
    mock: Literal[True]
    input_mint: str
    output_mint: str
    amount: int = Field(gt=0, le=MAX_SAFE_RAW_AMOUNT, description="Raw input token units.")
    slippage_bps: int = Field(ge=0, le=10000, description="Whole basis points, rounded down.")
    comment: str


class MT5SimulationResult(BaseModel):
    status: Literal["simulated"]
    platform: Literal["MT5"]
    details: MT5SimulationDetails


class SolanaSimulationResult(BaseModel):
    status: Literal["simulated"]
    platform: Literal["Solana"]
    details: SolanaSimulationDetails


WebhookSimulationResult = Annotated[
    MT5SimulationResult | SolanaSimulationResult, Field(discriminator="platform")
]


class MT5FillDetails(BaseModel):
    ticket: int = Field(
        ge=0, le=MAX_MT5_ORDER_TICKET,
        description="Unsigned 64-bit order ticket; use a lossless JSON parser for large values. Zero means no ticket available.",
    )
    volume: float = Field(gt=0, allow_inf_nan=False, description="Reported filled lots.")
    price: float = Field(gt=0, allow_inf_nan=False)
    comment: str


class MT5FullFillDetails(MT5FillDetails):
    retcode: Literal[10009]


class MT5ReconciliationContext(BaseModel):
    symbol: str
    action: Literal["buy", "sell"]
    requested_volume: float = Field(gt=0, allow_inf_nan=False, description="Originally requested lots.")
    magic_number: str = Field(
        pattern=r"^(0|[1-9][0-9]{0,18})$",
        description=f"MT5 magic number from 0 to {MAX_MT5_MAGIC_NUMBER}, encoded as a decimal string.",
    )


class MT5PartialFillDetails(MT5FillDetails, MT5ReconciliationContext):
    retcode: Literal[10010]
    partial: Literal[True]


class MT5UnknownDetails(MT5ReconciliationContext):
    message: str


class MT5SuccessResult(BaseModel):
    status: Literal["success"]
    platform: Literal["MT5"]
    details: MT5FullFillDetails


class MT5PartialResult(BaseModel):
    status: Literal["partially_executed"]
    platform: Literal["MT5"]
    details: MT5PartialFillDetails


class MT5UnknownResult(BaseModel):
    status: Literal["execution_unknown"]
    platform: Literal["MT5"]
    details: MT5UnknownDetails


class SolanaQuote(BaseModel):
    # Provider metadata is passed through unchanged after quote validation.
    model_config = ConfigDict(extra="allow")
    inputMint: str
    outputMint: str
    inAmount: str = Field(pattern=r"^[1-9][0-9]{0,15}$", description="Requested raw input units as a decimal string.")
    outAmount: str = Field(pattern=r"^[0-9]{1,20}$", description="Positive quoted raw output units as an unsigned 64-bit decimal string.")
    otherAmountThreshold: str = Field(
        pattern=r"^[0-9]{1,20}$",
        description="Minimum raw output units as a decimal string, validated against requested slippage.",
    )
    swapMode: Literal["ExactIn"]
    slippageBps: int = Field(ge=0, le=10000)


class SolanaQuoteDetails(BaseModel):
    status: Literal["quote_only"]
    quote: SolanaQuote
    info: str


class SolanaQuoteResult(BaseModel):
    status: Literal["quote_only"]
    platform: Literal["Solana"]
    details: SolanaQuoteDetails


class WebhookAcknowledgement(RootModel[
    MT5SimulationResult | SolanaSimulationResult | SolanaQuoteResult
    | MT5SuccessResult | MT5PartialResult | MT5UnknownResult
]):
    """Document existing wire outcomes without validating responses after dispatch."""


class HealthResponse(BaseModel):
    status: Literal["online"]


class ReadinessResponse(BaseModel):
    status: Literal["ready"]


class AdapterCapabilities(BaseModel):
    mt5: Literal["simulated", "live_enabled", "live_unavailable"] = Field(
        description="Configured MT5 mode and local library availability, not terminal or broker readiness."
    )
    solana: Literal["simulated", "quote_only"] = Field(
        description="Configured Solana mode; neither mode signs or submits transactions."
    )


def _document_operational_responses(responses: dict[int, dict]) -> dict[int, dict]:
    # Document the middleware's existing cache policy without changing responses.
    return {
        status: {**response, "headers": {
            **response.get("headers", {}),
            "Cache-Control": {
                "description": "Operational responses must not be stored by caches.",
                "required": True,
                "schema": {"type": "string", "enum": ["no-store"]},
            },
        }}
        for status, response in responses.items()
    }


def _webhook_ingress_responses() -> dict[int, dict]:
    return {
        400: {"model": WebhookError, "description": "Invalid request ID, body framing, unreadable body, excessive JSON nesting or integer digits, or unsupported JSON encoding."},
        403: {"model": WebhookError, "description": "Missing, invalid or ambiguous webhook key."},
        408: {"model": WebhookError, "description": "Webhook body read timed out."},
        413: {"model": WebhookError, "description": "Webhook body exceeds the upload limit."},
        415: {"model": WebhookError, "description": "Unsupported webhook media type or content encoding.",
              "headers": {"Accept-Encoding": {
                  "description": "Present only when the request content encoding is unsupported.",
                  "schema": {"type": "string", "enum": ["identity"]},
              }}},
        422: {"model": WebhookValidationError, "description": (
            "Invalid JSON syntax or webhook payload, including duplicate JSON members. "
            "Validation details omit submitted values and unknown field names."
        )},
        503: {"model": WebhookError, "description": "Webhook authentication is not configured correctly."},
    }


_REQUEST_ID_SCHEMA = {"type": "string", "minLength": 1, "maxLength": 128, "pattern": f"^{REQUEST_ID_PATTERN}$"}
_REQUEST_ID_OPENAPI = {"parameters": [{
    "name": REQUEST_ID_HEADER, "in": "header", "required": False,
    "description": "Optional single relay correlation ID. Use non-secret ASCII letters, digits, dot, underscore, colon or hyphen. Not an idempotency key.",
    "schema": _REQUEST_ID_SCHEMA,
}]}


def _document_webhook_responses(responses: dict[int, dict]) -> dict[int, dict]:
    documented = _document_operational_responses(responses)
    for status, response in documented.items():
        if status not in (403, 503):
            response["headers"][REQUEST_ID_HEADER] = {
                "description": "Echoed only for authenticated requests carrying a valid relay correlation ID. Not proof of execution or deduplication.",
                "schema": _REQUEST_ID_SCHEMA,
            }
    return documented


# Accept both URL spellings directly; webhook senders may not follow redirects.
@app.post("/webhook/", dependencies=[Depends(get_api_key)], include_in_schema=False)
@app.post(
    "/webhook",
    dependencies=[Depends(get_api_key)],
    description=(
        f"Accepts uncompressed UTF-8 JSON without a BOM (maximum {MAX_WEBHOOK_BODY_BYTES} bytes). "
        "Use the request examples only in a simulation-only environment; they do not override "
        "server execution settings. HTTP 200 acknowledges the request, not necessarily a fill. "
        "The bridge provides no durable deduplication: reconcile partial or unknown outcomes "
        "and lost acknowledgements with the terminal or broker before retrying."
    ),
    openapi_extra=_REQUEST_ID_OPENAPI,
    responses=_document_webhook_responses({
        # Document the envelope without adding response validation after submission.
        200: {"model": WebhookAcknowledgement, "description": (
            "Acknowledged: simulated, quote_only, success, partially_executed, or "
            "execution_unknown. Reconcile partial or unknown executions before retrying."
        )},
        **_webhook_ingress_responses(),
        500: {"model": WebhookError, "description": "Adapter request failed; inspect local diagnostics."},
    }),
)
async def handle_alert(payload: AlertPayload, background_tasks: BackgroundTasks,
                       raw_slippage: Decimal | None = Depends(validate_raw_json)):
    if payload.engine == "mt5":
        # Preserve the validated request context even if the broker result is unavailable.
        reconciliation = {
            "symbol": payload.symbol,
            "action": payload.action,
            "requested_volume": payload.volume,
            "magic_number": str(payload.magic_number),
        }
        try:
            result = await run_in_threadpool(
                execute_mt5_order,
                symbol=payload.symbol,
                action=payload.action,
                volume=payload.volume,
                magic=payload.magic_number
            )
            msg = f"Platform: MetaTrader 5\nSymbol: {payload.symbol}\nAction: {payload.action.upper()}\nVolume: {payload.volume}"
            if result.get("mock"):
                status, title = "simulated", "Trade Simulated"
                msg += "\nSimulation only; no order sent."
            elif result.get("partial"):
                status, title = "partially_executed", "Trade Partially Executed (Review Required)"
                result = {**result, **reconciliation}
                msg = (
                    f"Platform: MetaTrader 5\nSymbol: {payload.symbol}\nAction: {payload.action.upper()}"
                    f"\nRequested volume: {payload.volume}\nFilled volume: {result['volume']}"
                    f"\nTicket: {result.get('ticket', 'N/A')}\nReview the fill before submitting another order."
                )
            else:
                status, title = "success", "Trade Executed Successfully"
                msg += f"\nTicket: {result.get('ticket', 'N/A')}"
            background_tasks.add_task(notify_safely, title, msg, success=status != "partially_executed")
            return {"status": status, "platform": "MT5", "details": result}
        except MT5ExecutionUnknown:
            _warn_safely("MT5 order outcome unknown after submission; reconciliation required.")
            msg = "MetaTrader 5 order outcome is unknown. Check the terminal or broker before submitting another order."
            alert = (
                f"Platform: MetaTrader 5\nSymbol: {payload.symbol}\nAction: {payload.action.upper()}"
                f"\nRequested volume: {payload.volume}\n{msg}"
            )
            background_tasks.add_task(notify_safely, "Trade Outcome Unknown (Review Required)", alert, success=False)
            # Acknowledging an ambiguous submission prevents HTTP-error-driven retries.
            return {"status": "execution_unknown", "platform": "MT5", "details": {**reconciliation, "message": msg}}
        except Exception as e:
            _warn_safely("MT5 execution failed (%s)", type(e).__name__)
            msg = "MetaTrader 5 execution failed; inspect local diagnostics."
            background_tasks.add_task(notify_safely, "Trade Execution Failed", msg, success=False)
            return JSONResponse(status_code=500, content={"detail": "MT5 execution failed."}, background=background_tasks)
            
    elif payload.engine == "solana":
        try:
            result = await execute_solana_swap(
                token_address=payload.symbol,
                action=payload.action,
                amount=int(payload.volume),
                slippage=raw_slippage if raw_slippage is not None else payload.slippage
            )
            msg = (
                f"Platform: Solana DEX\nToken: {payload.symbol}\nAction: {payload.action.upper()}"
                f"\nInput amount (raw units): {int(payload.volume)}\nNo transaction signed or submitted."
            )
            status = "simulated" if result.get("mock") else "quote_only"
            title = "Trade Simulated" if status == "simulated" else "Quote Retrieved (No Trade Executed)"
            # The adapter returns JSON-native data. Avoid FastAPI's ORM-oriented
            # encoder, which silently drops provider keys beginning with "_sa".
            response = JSONResponse(
                content={"status": status, "platform": "Solana", "details": result},
                background=background_tasks,
            )
            background_tasks.add_task(notify_safely, title, msg, success=True)
            return response
        except Exception as e:
            _warn_safely("Solana request failed (%s)", type(e).__name__)
            msg = "Solana request failed; inspect local diagnostics."
            background_tasks.add_task(notify_safely, "Solana Request Failed", msg, success=False)
            return JSONResponse(status_code=500, content={"detail": "Solana request failed."}, background=background_tasks)
            
    else:
        raise HTTPException(status_code=400, detail="Invalid engine specified. Choose 'mt5' or 'solana'.")

@app.post("/webhook/validate/", dependencies=[Depends(get_api_key), Depends(validate_raw_json)], include_in_schema=False)
@app.post(
    "/webhook/validate", response_model=WebhookValidationResult,
    dependencies=[Depends(get_api_key), Depends(validate_raw_json)],
    description=(
        "Validate an alert using the same ingress and payload rules as POST /webhook. "
        "Never dispatches an adapter, requests a quote, or sends a notification, regardless of execution mode. "
        "A valid result confirms payload validation only, not provider connectivity or execution readiness."
    ),
    openapi_extra=_REQUEST_ID_OPENAPI,
    responses=_document_webhook_responses({200: {}, **_webhook_ingress_responses()}),
)
async def validate_alert(payload: AlertPayload):
    return WebhookValidationResult(status="valid", engine=payload.engine)


@app.post("/webhook/simulate/", response_model=WebhookSimulationResult,
          dependencies=[Depends(get_api_key), Depends(validate_raw_json)], include_in_schema=False)
@app.post(
    "/webhook/simulate", response_model=WebhookSimulationResult,
    dependencies=[Depends(get_api_key), Depends(validate_raw_json)],
    description=(
        "Return the same acknowledgement as the simulated webhook, using the same ingress validation. "
        "Always offline, even if execution or quote flags are enabled. Never contacts adapters or "
        "notification providers. Does not verify prices, fills, liquidity or provider connectivity."
    ),
    openapi_extra=_REQUEST_ID_OPENAPI,
    responses=_document_webhook_responses({200: {}, **_webhook_ingress_responses()}),
)
async def simulate_alert(payload: AlertPayload, raw_slippage: Decimal | None = Depends(validate_raw_json)):
    if payload.engine == "mt5":
        return MT5SimulationResult(
            status="simulated", platform="MT5",
            details=simulated_mt5_details(payload.symbol, payload.action, payload.volume, payload.magic_number),
        )
    return SolanaSimulationResult(
        status="simulated", platform="Solana",
        details=simulated_solana_details(
            payload.symbol, payload.action, int(payload.volume),
            raw_slippage if raw_slippage is not None else payload.slippage,
        ),
    )


@app.api_route("/health/", methods=["GET", "HEAD"], include_in_schema=False)
@app.head("/health", include_in_schema=False)
@app.get(
    "/health", response_model=HealthResponse,
    description="Process liveness only; does not contact trading or notification providers.",
    responses=_document_operational_responses({200: {}}),
)
async def health_check():
    return {"status": "online"}


@app.api_route("/ready/", methods=["GET", "HEAD"], include_in_schema=False)
@app.head("/ready", include_in_schema=False)
@app.get(
    "/ready", response_model=ReadinessResponse,
    description="Ingress authentication configuration only; does not contact trading or notification providers.",
    responses=_document_operational_responses({
        200: {},
        503: {"model": WebhookError, "description": "Webhook authentication is not configured"},
    }),
)
async def readiness_check():
    # Check ingress configuration without accessing either trading adapter.
    _require_configured_api_key()
    return {"status": "ready"}


@app.api_route("/capabilities/", methods=["GET", "HEAD"], dependencies=[Depends(get_api_key)], include_in_schema=False)
@app.head("/capabilities", dependencies=[Depends(get_api_key)], include_in_schema=False)
@app.get(
    "/capabilities", response_model=AdapterCapabilities, dependencies=[Depends(get_api_key)],
    description=(
        "Read-only snapshot of configured adapter modes and MT5 library availability. "
        "Does not dispatch an alert, connect to a terminal, request a quote or send a notification. "
        "Not a provider connectivity check or a guarantee of future request behavior."
    ),
    responses=_document_operational_responses({
        200: {},
        403: {"model": WebhookError, "description": "Missing, invalid or ambiguous webhook key."},
        503: {"model": WebhookError, "description": "Webhook authentication is not configured correctly."},
    }),
)
async def adapter_capabilities():
    return AdapterCapabilities(mt5=mt5_execution_mode(), solana=solana_execution_mode())
