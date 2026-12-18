def _format_bytes(value: int) -> tuple[str, bool]:
    for unit, size in (("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if value >= size:
            whole, remainder = divmod(value, size)
            if whole < 10 and remainder:
                number = whole + remainder / size
                return f"{number:.1f} {unit}".replace(".", ","), (remainder * 10) % size != 0
            half = size // 2
            if remainder > half or (remainder == half and whole % 2):
                whole += 1
            return f"{whole} {unit}", remainder != 0
    return f"{value} Bytes", False


def format_bytes(value: int) -> str:
    """Formatiert Größen in lesbaren Einheiten."""
    return _format_bytes(value)[0]


def _with_exact_bytes(text: str, value: int) -> str:
    # Werte unter 1 KB stehen schon in Bytes, eine Klammer wäre doppelt.
    return text if text.endswith(" Bytes") else f"{text} ({value} Bytes)"


def byte_limit_detail(limit: int, value: int, label: str) -> str:
    allowed, allowed_rounded = _format_bytes(limit)
    observed, observed_rounded = _format_bytes(value)
    if allowed_rounded or observed_rounded or (allowed == observed and limit != value):
        allowed = _with_exact_bytes(allowed, limit)
        observed = _with_exact_bytes(observed, value)
    return f"erlaubt sind höchstens {allowed}, {label}: {observed}"
