"""Pure MT5 symbol validation shared by ingress and saved evidence readers."""

import unicodedata


BIDI_FORMAT_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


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
