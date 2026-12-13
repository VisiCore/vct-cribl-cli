"""Shared unit formatting."""

from __future__ import annotations

_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


def format_bytes(n: int | float, decimals: int = 2) -> str:
    """Human-readable byte count in binary units (1 KiB = 1024 B).

    Divides by 1024 and labels with the IEC names (KiB, MiB, GiB, TiB), so
    the label matches the arithmetic. Whole bytes print without a fraction.
    The number printed is always below 1024 of its unit (except PiB).
    """
    if not n:
        return "0 B"
    sign = "-" if n < 0 else ""
    value = abs(float(n))
    i = 0
    # Move up a unit while the value, as it will be printed, reaches 1024:
    # 1048575 B is 1023.999 KiB, which rounds to "1024.00 KiB"; it is "1.00 MiB".
    while i < len(_UNITS) - 1 and (value >= 1024 or (i > 0 and round(value, decimals) >= 1024)):
        value /= 1024
        i += 1
    if i == 0:
        return f"{sign}{value:g} B"
    return f"{sign}{value:.{decimals}f} {_UNITS[i]}"
