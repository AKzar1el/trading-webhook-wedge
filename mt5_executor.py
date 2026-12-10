import sys
import os
import math
import logging
import json
import unicodedata
from threading import Lock
from typing import Literal

# Safe import of MetaTrader5 since it is Windows-only
MT5_AVAILABLE = False
MT5_LOCK = Lock()
MAX_MT5_MAGIC_NUMBER = 2**63 - 1
MAX_MT5_ORDER_TICKET = 2**64 - 1
BIDI_FORMAT_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
logger = logging.getLogger(__name__)

# Only documented rejection codes qualify as confirmed failures after submission.
# Other codes (including new/unknown broker codes) require reconciliation.
# https://www.mql5.com/en/docs/constants/errorswarnings/enum_trade_return_codes
# Classify the documented wire codes locally, without reading SDK attributes
# after an order may have executed.
MT5_RETCODE_DONE = 10009
MT5_RETCODE_DONE_PARTIAL = 10010
CONFIRMED_REJECTION_RETCODES = frozenset({
    10004, 10006, 10007,  # Requote, rejected, canceled by trader
    10013, 10014, 10015, 10016, 10017, 10018, 10019, 10020, 10021, 10022,
    10024, 10026, 10027, 10029, 10030,
    10032, 10033, 10034, 10035, 10038, 10040,
    10042, 10043, 10044, 10045, 10046,
})

try:
    if sys.platform == "win32":
        import MetaTrader5 as mt5
        MT5_AVAILABLE = True
except ImportError:
    pass


class MT5ExecutionUnknown(RuntimeError):
    """Submission was attempted, but no order outcome could be confirmed."""


def _read_order_result_field(result, field):
    # Native result access can fail after submission; this is not a rejection.
    try:
        return getattr(result, field, None)
    except Exception as exc:
        raise MT5ExecutionUnknown("MT5 returned unreadable execution details after submission.") from exc


def _positive_finite_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:
        return False


def has_invalid_symbol_characters(symbol: str) -> bool:
    # Keep symbols on one line and prevent explicit direction changes in alerts.
    return any(
        unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp")
        or char in BIDI_FORMAT_CONTROLS
        for char in symbol
    )


def is_valid_mt5_symbol(symbol: object) -> bool:
    """Reject malformed identifiers before passing them to the native terminal API."""
    return (
        isinstance(symbol, str)
        and 1 <= len(symbol) <= 128
        and bool(symbol.strip())
        and not has_invalid_symbol_characters(symbol)
    )


def mt5_execution_mode() -> Literal["simulated", "live_enabled", "live_unavailable"]:
    """Report the configured mode without contacting the terminal."""
    if os.getenv("WEDGE_ENABLE_LIVE_MT5", "") != "1":
        return "simulated"
    return "live_enabled" if MT5_AVAILABLE else "live_unavailable"


def simulated_mt5_details(symbol: str, action: str, volume: float, magic: int = 123456) -> dict:
    """Build the offline acknowledgement for a validated alert; never contact MT5."""
    return {
        "mock": True,
        "symbol": symbol,
        "action": action,
        "volume": volume,
        "magic_number": str(magic),
        "comment": "Simulation only; no order sent."
    }


def execute_mt5_order(symbol: str, action: str, volume: float, magic: int = 123456):
    """
    Connects to the MT5 terminal and places a market order.
    """
    if action not in ("buy", "sell") or not _positive_finite_number(volume):
        raise ValueError("Invalid MT5 action or volume.")
    if type(magic) is not int or not 0 <= magic <= MAX_MT5_MAGIC_NUMBER:
        raise ValueError("Invalid MT5 magic number.")
    if not is_valid_mt5_symbol(symbol):
        raise ValueError("Invalid MT5 symbol.")

    mode = mt5_execution_mode()
    if mode == "simulated":
        return simulated_mt5_details(symbol, action, volume, magic)

    if mode == "live_unavailable":
        raise RuntimeError("Live MT5 execution requested but MT5 is unavailable.")

    # MT5 uses a shared terminal connection; serialize initialize/send/shutdown.
    with MT5_LOCK:
        return _execute_live_order(symbol, action, volume, magic)


def _execute_live_order(symbol, action, volume, magic):
    if not mt5.initialize():
        raise Exception(f"initialize() failed, error code: {mt5.last_error()}")

    try:
        order_type = mt5.ORDER_TYPE_BUY if action == "buy" else mt5.ORDER_TYPE_SELL
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError("MT5 symbol tick unavailable.")
        price = getattr(tick, "ask" if action == "buy" else "bid", None)
        if not _positive_finite_number(price):
            raise RuntimeError("MT5 symbol tick price invalid.")
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": volume,
            "type": order_type,
            "price": price,
            "deviation": 20,
            "magic": magic,
            "comment": "Wedge Webhook Execution",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        try:
            result = mt5.order_send(request)
        except Exception as exc:
            raise MT5ExecutionUnknown("MT5 order outcome unavailable after submission.") from exc
        if result is None:
            raise MT5ExecutionUnknown("MT5 order outcome unavailable after submission.")
    finally:
        # A cleanup failure must not mask an order result or the primary error.
        try:
            mt5.shutdown()
        except Exception as exc:
            try:
                logger.warning("MT5 terminal shutdown failed (%s)", type(exc).__name__)
            except Exception:
                # A failing log handler must not replace the submission outcome.
                pass

    retcode = _read_order_result_field(result, "retcode")
    if type(retcode) is not int:
        raise MT5ExecutionUnknown("MT5 returned an invalid order outcome after submission.")
    partial = retcode == MT5_RETCODE_DONE_PARTIAL
    if retcode != MT5_RETCODE_DONE and not partial:
        if retcode in CONFIRMED_REJECTION_RETCODES:
            raise RuntimeError(f"order_send failed (code: {retcode})")
        raise MT5ExecutionUnknown("MT5 order outcome is not confirmed; reconciliation required.")

    # Incomplete or non-serializable execution data must not trigger a retry.
    ticket = _read_order_result_field(result, "order")
    filled_volume = _read_order_result_field(result, "volume")
    price = _read_order_result_field(result, "price")
    comment = _read_order_result_field(result, "comment")
    if (
        type(ticket) is not int or not 0 <= ticket <= MAX_MT5_ORDER_TICKET
        or not _positive_finite_number(filled_volume)
        or not _positive_finite_number(price)
        or not isinstance(comment, str)
    ):
        raise MT5ExecutionUnknown("MT5 returned incomplete execution details after submission.")

    # A fill code must agree with the reported volume; never guess at an inconsistent fill.
    if (partial and filled_volume >= volume) or (not partial and filled_volume != volume):
        raise MT5ExecutionUnknown("MT5 returned inconsistent fill details after submission.")

    details = {
        "ticket": ticket,
        "volume": filled_volume,
        "price": price,
        "retcode": retcode,
        "comment": comment
    }
    if partial:
        # A partial fill is an execution, not a rejection eligible for retry.
        details.update(partial=True, requested_volume=volume)
    # Validate the same UTF-8 JSON boundary used by the HTTP response before
    # returning a confirmed fill; rendering errors must not invite retries.
    try:
        json.dumps(details, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, OverflowError) as exc:
        raise MT5ExecutionUnknown("MT5 returned unrenderable execution details after submission.") from exc
    return details
