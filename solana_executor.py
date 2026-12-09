import asyncio
import os
import json
import math
import re
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_DOWN
import httpx
from json_limits import exceeds_json_depth

BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
WSOL_MINT = "So11111111111111111111111111111111111111112"
MAX_SAFE_RAW_AMOUNT = 2**53 - 1
QUOTE_TIMEOUT_SECONDS = 5.0
MAX_QUOTE_BODY_BYTES = 256 * 1024
MAX_QUOTE_JSON_DEPTH = 64
# Keep conversion bounded even when Python's process-wide digit limit is disabled.
MAX_QUOTE_INTEGER_DIGITS = 640


def is_valid_raw_amount(amount: object) -> bool:
    """Accept only positive integer-valued numbers in the safe JSON integer range."""
    return (
        isinstance(amount, (int, float))
        and not isinstance(amount, bool)
        and 0 < amount <= MAX_SAFE_RAW_AMOUNT
        and int(amount) == amount
    )


def is_valid_mint_address(address: str) -> bool:
    """Check that a base58 address decodes to exactly 32 bytes."""
    if not isinstance(address, str) or not 32 <= len(address) <= 44:
        return False

    value = 0
    for char in address:
        digit = BASE58_ALPHABET.find(char)
        if digit < 0:
            return False
        value = value * 58 + digit

    # Each leading '1' encodes a zero byte, not part of the numeric value.
    leading_zeroes = len(address) - len(address.lstrip("1"))
    return leading_zeroes + (value.bit_length() + 7) // 8 == 32


def _unique_quote_object(pairs):
    # Reject ambiguous JSON before the decoder can discard earlier values.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise RuntimeError("Solana quote contains duplicate JSON members.")
    return result


def _finite_quote_float(value: str) -> float:
    # Reject both non-standard JSON constants and finite literals that overflow
    # the float representation before they can reach quote validation.
    number = float(value)
    if not math.isfinite(number):
        raise RuntimeError("Solana quote contains a non-finite JSON number.")
    return number


def _bounded_quote_int(value: str) -> int:
    digits = len(value) - int(value.startswith("-"))
    if digits > MAX_QUOTE_INTEGER_DIGITS:
        raise RuntimeError("Solana quote exceeds the JSON integer digit limit.")
    return int(value)


def _validate_quote_depth(quote):
    # Leave ample recursion headroom for the HTTP response envelope and encoder.
    pending = [(quote, 1)]
    while pending:
        container, depth = pending.pop()
        if depth > MAX_QUOTE_JSON_DEPTH:
            raise RuntimeError("Solana quote exceeds the JSON nesting limit.")
        children = container.values() if isinstance(container, dict) else container
        pending.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))


def _validate_quote(quote, input_mint, output_mint, amount, slippage_bps):
    # HTTP success alone does not establish that a quote matches this request.
    if (
        not isinstance(quote, dict)
        or "error" in quote
        or quote.get("inputMint") != input_mint
        or quote.get("outputMint") != output_mint
        or quote.get("inAmount") != str(amount)
        or quote.get("swapMode") != "ExactIn"
        or type(quote.get("slippageBps")) is not int
        or quote["slippageBps"] != slippage_bps
    ):
        raise RuntimeError("Solana quote does not match the requested swap.")
    output = quote.get("outAmount")
    if (
        not isinstance(output, str)
        or not 1 <= len(output) <= 20
        or not output.isascii()
        or not output.isdecimal()
        or not 0 < int(output) <= 2**64 - 1
    ):
        raise RuntimeError("Solana quote has an invalid output amount.")
    # ExactIn quotes express the minimum output in raw units. Allow integer
    # rounding down, but never a threshold weaker than the requested slippage.
    threshold = quote.get("otherAmountThreshold")
    output_amount = int(output)
    minimum = output_amount * (10000 - slippage_bps) // 10000
    if (
        not isinstance(threshold, str)
        or not 1 <= len(threshold) <= 20
        or not threshold.isascii()
        or not threshold.isdecimal()
        or not minimum <= int(threshold) <= output_amount
    ):
        raise RuntimeError("Solana quote has an invalid minimum output threshold.")
    _validate_quote_depth(quote)
    try:
        json.dumps(quote, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise RuntimeError("Solana quote cannot be rendered as valid JSON.") from exc


def _declared_quote_length(headers: httpx.Headers) -> int | None:
    lengths = headers.get_list("content-length")
    transfer_encodings = headers.get_list("transfer-encoding")
    # Accept only framing that the quote transport can unambiguously decode.
    if transfer_encodings:
        if lengths:
            raise RuntimeError("Solana quote has conflicting response framing.")
        if len(transfer_encodings) != 1 or transfer_encodings[0].strip(" \t").lower() != "chunked":
            raise RuntimeError("Solana quote has unsupported transfer encoding.")
    if not lengths:
        return None
    if len(lengths) != 1:
        raise RuntimeError("Solana quote has ambiguous content length.")
    value = lengths[0].strip(" \t")
    if not value.isascii() or not value.isdecimal():
        raise RuntimeError("Solana quote has invalid content length.")
    # Compare digits without converting an arbitrarily large header to int.
    digits = value.lstrip("0") or "0"
    maximum = str(MAX_QUOTE_BODY_BYTES)
    if len(digits) > len(maximum) or (len(digits) == len(maximum) and digits > maximum):
        raise RuntimeError("Solana quote exceeds the response body limit.")
    return int(digits)


async def _fetch_quote(url, params):
    async with httpx.AsyncClient() as client:
        async with client.stream("GET", url, params=params, follow_redirects=False, headers={
            "Accept": "application/json", "Accept-Encoding": "identity",
        }) as response:
            response.raise_for_status()
            # A quote must be a complete response, not an accepted or partial result.
            if response.status_code != 200:
                raise RuntimeError("Solana quote has unexpected success status.")
            if "content-range" in response.headers:
                raise RuntimeError("Solana quote has unexpected content range.")
            # Only absent or unambiguous identity encoding is supported.
            # Reject malformed declarations before consuming any response bytes.
            encodings = response.headers.get_list("content-encoding")
            if encodings and (len(encodings) != 1 or encodings[0].strip(" \t").lower() != "identity"):
                raise RuntimeError("Solana quote has unsupported content encoding.")
            # Preserve missing-header compatibility, but reject ambiguous or
            # explicitly non-JSON responses without consuming their bodies.
            media_types = response.headers.get_list("content-type")
            if media_types and (
                len(media_types) != 1 or "," in media_types[0]
                or re.fullmatch(r"application/(?:json|[!#$%&'*+.^_`|~0-9a-z-]+\+json)",
                                media_types[0].partition(";")[0].strip(" \t").lower()) is None
            ):
                raise RuntimeError("Solana quote has unsupported media type.")
            declared_length = _declared_quote_length(response.headers)
            if declared_length == 0:
                # An empty representation cannot contain a valid quote.
                raise RuntimeError("Solana quote has an empty response body.")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(chunk) > MAX_QUOTE_BODY_BYTES - len(body):
                    raise RuntimeError("Solana quote exceeds the response body limit.")
                if declared_length is not None and len(chunk) > declared_length - len(body):
                    raise RuntimeError("Solana quote does not match declared content length.")
                body.extend(chunk)
            if declared_length is not None and len(body) != declared_length:
                raise RuntimeError("Solana quote does not match declared content length.")
            # Decode explicitly: json.loads(bytes) also auto-detects UTF-16/32
            # and strips a BOM, which are not part of our upstream JSON contract.
            text = body.decode("utf-8")
            if exceeds_json_depth(text, MAX_QUOTE_JSON_DEPTH):
                raise RuntimeError("Solana quote exceeds the JSON nesting limit.")
            return json.loads(
                text, object_pairs_hook=_unique_quote_object,
                parse_int=_bounded_quote_int,
                parse_float=_finite_quote_float, parse_constant=_finite_quote_float,
            )


async def execute_solana_swap(token_address: str, action: str, amount: float, slippage: int | float | Decimal = 1.0):
    """
    Simulates a swap or retrieves a quote. Never signs or sends transactions.
    """
    if action not in ("buy", "sell") or not is_valid_raw_amount(amount):
        raise ValueError("Invalid Solana action or raw input amount.")
    amount = int(amount)
    if (type(slippage) not in (int, float, Decimal)
            or (isinstance(slippage, Decimal) and not slippage.is_finite())
            or not 0 <= slippage <= 100):
        raise ValueError("Invalid slippage percentage.")
    if not is_valid_mint_address(token_address):
        raise ValueError("Solana mint must be a base58-encoded 32-byte address.")
    if token_address == WSOL_MINT:
        raise ValueError("Solana swap requires a mint other than wrapped SOL.")
    
    input_mint = WSOL_MINT if action.lower() == "buy" else token_address
    output_mint = token_address if action.lower() == "buy" else WSOL_MINT
    
    # Quotes are public data; a wallet private key is neither needed nor accepted.
    if os.getenv("WEDGE_ENABLE_SOLANA_QUOTES", "") != "1":
        return {
            "mock": True,
            "input_mint": input_mint,
            "output_mint": output_mint,
            "amount": amount,
            "comment": "Simulation only; no transaction sent."
        }

    # 1. Fetch quote from Jupiter API
    # Jupiter API expects amounts in raw decimals. We assume amount is pre-formatted, or we can fetch decimals.
    # For SOL, decimals is 9. For USDC, it is 6.
    # This is a basic illustration.
    quote_url = "https://quote-api.jup.ag/v6/quote"
    # The integer quotient is at most 10000. Explicit context settings avoid
    # inheriting even a customized decimal.DefaultContext from the host.
    bps_context = Context(
        prec=5, Emin=0, Emax=4, rounding=ROUND_DOWN, clamp=0,
        flags=[], traps=[InvalidOperation, DivisionByZero, Overflow],
    )
    slippage_bps = int(bps_context.divide_int(Decimal(str(slippage)), Decimal("0.01")))
    
    # Bound total upstream delivery time, not just individual HTTPX operations.
    quote_data = await asyncio.wait_for(
        _fetch_quote(quote_url, {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": amount,
            "swapMode": "ExactIn",
            "slippageBps": slippage_bps,
        }),
        timeout=QUOTE_TIMEOUT_SECONDS,
    )
    _validate_quote(quote_data, input_mint, output_mint, amount, slippage_bps)

    return {
        "quote": quote_data,
        "status": "quote_only",
        "info": "No transaction was built, signed or submitted."
    }
