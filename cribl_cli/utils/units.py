"""Shared unit formatting."""

from __future__ import annotations

_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


def format_bytes(n: int | float, decimals: int = 2) -> str:
    """Human-readable byte count in binary units (1 KiB = 1024 B).

    Divides by 1024 and labels with the IEC names (KiB, MiB, GiB, TiB), so
    the label matches the arithmetic. Whole bytes print without a fraction.
    """
    if not n:
        return "0 B"
    sign = "-" if n < 0 else ""
    value = abs(float(n))
    i = 0
    while value >= 1024 and i < len(_UNITS) - 1:
        value /= 1024
        i += 1
    if i == 0:
        return f"{sign}{value:g} B"
    return f"{sign}{value:.{decimals}f} {_UNITS[i]}"
