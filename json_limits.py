import re


_JSON_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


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
