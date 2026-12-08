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
