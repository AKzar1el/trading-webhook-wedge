import re


_JSON_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_JSON_MEDIA_TYPE = re.compile(r"application/(?:json|[!#$%&'*+.^_`|~0-9a-z-]+\+json)")


_HTTP_TOKEN = r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]+"
_QUOTED_PARAMETER = r'"(?:[^\x00-\x08\x0a-\x1f\x7f"\\]|\\[^\x00-\x08\x0a-\x1f\x7f])*"'
_MEDIA_PARAMETER = re.compile(
    rf";[ \t]*(?:({_HTTP_TOKEN})[ \t]*=[ \t]*(?:{_HTTP_TOKEN}|{_QUOTED_PARAMETER})[ \t]*)?"
)


def decode_json_wire_text(body: bytes | bytearray) -> str:
    """Decode only UTF-8 JSON wire text, without a BOM or literal NUL bytes."""
    text = body.decode("utf-8")
    # json.loads(bytes) auto-detects UTF-16/32 and strips a BOM. Raw NUL
    # cannot occur in valid JSON, but an escaped NUL remains valid JSON syntax.
    if text.startswith("\ufeff") or "\x00" in text:
        raise ValueError("Invalid JSON wire encoding.")
    return text


def is_supported_json_media_type(values: list[str]) -> bool:
    """Accept absent or unambiguous JSON media types at either HTTP boundary."""
    if not values:
        return True
    if len(values) != 1 or "," in values[0]:
        return False
    value = values[0].strip(" \t")
    media_type, separator, _ = value.partition(";")
    position = len(media_type)
    media_type = media_type.strip(" \t")
    # Unicode lowercasing can turn a non-ASCII token into an ASCII lookalike.
    if not media_type.isascii() or _JSON_MEDIA_TYPE.fullmatch(media_type.lower()) is None:
        return False
    if not separator:
        return True

    # Parse complete parameters, including quoted semicolons and escapes.
    # Repeated names are ambiguous even when their values happen to agree.
    seen = set()
    while position < len(value):
        match = _MEDIA_PARAMETER.match(value, position)
        if match is None:
            return False
        name = match.group(1)
        if name is not None:
            name = name.lower()
            if name in seen:
                return False
            seen.add(name)
        position = match.end()
    return True


def exceeds_json_depth(text: str, maximum: int) -> bool:
    """Bound nesting before recursive decoding, leaving syntax checks to JSON."""
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > maximum:
                return True
        elif char in "]}":
            depth -= 1
    return False


def exceeds_json_integer_digits(text: str, maximum: int) -> bool:
    """Bound integer tokens before conversion, ignoring quoted strings and floats."""
    quoted = escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "-0123456789":
            match = _JSON_NUMBER.match(text, index)
            if match is not None:
                digits = match.group().removeprefix("-")
                if len(digits) > maximum and digits.isdecimal():
                    return True
                index = match.end()
                continue
        index += 1
    return False
