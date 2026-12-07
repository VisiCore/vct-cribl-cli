"""Unit tests must not depend on the developer's CRIBL_* environment."""
from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _clean_cribl_env(monkeypatch):
    for name in [k for k in os.environ if k.startswith("CRIBL_")]:
        monkeypatch.delenv(name, raising=False)
