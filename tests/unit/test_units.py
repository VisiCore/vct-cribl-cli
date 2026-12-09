"""Byte formatting uses binary units and labels them as such."""
from __future__ import annotations

import pytest

from cribl_cli.utils.units import format_bytes


@pytest.mark.parametrize("n,expected", [
    (0, "0 B"),
    (512, "512 B"),
    (1023, "1023 B"),
    (1024, "1.00 KiB"),
    (1536, "1.50 KiB"),
    (1024 ** 2, "1.00 MiB"),
    (1024 ** 3, "1.00 GiB"),
    (5 * 1024 ** 4, "5.00 TiB"),
    (-2048, "-2.00 KiB"),
    (0.5, "0.5 B"),
])
def test_format_bytes(n, expected):
    assert format_bytes(n) == expected


def test_format_bytes_decimals():
    assert format_bytes(1536, 1) == "1.5 KiB"


def test_format_bytes_never_uses_decimal_labels():
    for exp in range(1, 6):
        label = format_bytes(1024 ** exp).split()[1]
        assert label.endswith("iB")


def test_commands_share_the_helper():
    """The CLI's byte formatters all route through utils.units (no private copies)."""
    from cribl_cli.commands import edge, health, ingest, workers

    assert edge.format_bytes is format_bytes
    assert health._format_bytes is format_bytes
    assert workers._format_bytes is format_bytes
    assert ingest._format_bytes(1024 ** 3) == "1.0 GiB"
