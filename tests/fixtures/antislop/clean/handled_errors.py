try:
    result = operation()
except ValueError:
    logger.warning("Cannot parse schedule date")
    result = None
try:
    result = operation()
except ValueError:
    raise ValueError("Cannot parse schedule date") from None
try:
    result = operation()
except ValueError:
    return_value = ("", "Operation cannot parse input")
