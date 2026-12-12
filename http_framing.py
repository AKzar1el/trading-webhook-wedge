"""Shared HTTP framing and correlation header contracts."""


REQUEST_ID_PATTERN = r"[A-Za-z0-9._:-]{1,128}"


class InvalidHTTPFraming(ValueError):
    pass


class HTTPBodyTooLarge(ValueError):
    pass


def declared_body_length(lengths: list[str], transfers: list[str], maximum: int) -> int | None:
    """Accept only unambiguous length or chunked framing, without large int conversion."""
    if transfers:
        if lengths:
            raise InvalidHTTPFraming("conflicting response framing.")
        if (len(transfers) != 1 or not transfers[0].isascii()
                or transfers[0].strip(" \t").lower() != "chunked"):
            raise InvalidHTTPFraming("unsupported transfer encoding.")
    if not lengths:
        return None
    if len(lengths) != 1:
        raise InvalidHTTPFraming("ambiguous content length.")
    value = lengths[0].strip(" \t")
    if not value.isascii() or not value.isdecimal():
        raise InvalidHTTPFraming("invalid content length.")

    # Compare digits before conversion to avoid Python's global integer digit limit.
    digits = value.lstrip("0") or "0"
    limit = str(maximum)
    if len(digits) > len(limit) or (len(digits) == len(limit) and digits > limit):
        raise HTTPBodyTooLarge()
    return int(digits)
