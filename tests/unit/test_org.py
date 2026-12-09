"""Tests for org ID extraction utility."""
from __future__ import annotations

import pytest

from cribl_cli.utils.org import extract_org_id


@pytest.mark.parametrize("url, expected", [
    ("https://myorg.cribl.cloud", "myorg"),
    ("https://myorg.cribl.cloud/", "myorg"),                          # trailing slash
    ("https://test-org.cribl.cloud", "test-org"),                     # hyphenated
    ("https://acme-prod-x1y2z3a.cribl.cloud", "acme-prod-x1y2z3a"),
    ("https://main-acme-prod-x1y2z3a.cribl.cloud", "acme-prod-x1y2z3a"),   # workspace prefix
    ("https://my-ws-acme-prod-x1y2z3a.cribl.cloud", "acme-prod-x1y2z3a"),
])
def test_org_id_from_a_cloud_url(url, expected):
    assert extract_org_id(url) == expected


def test_localhost_raises():
    with pytest.raises(ValueError, match="Billing commands require a Cribl Cloud URL"):
        extract_org_id("https://localhost:9000")


def test_onprem_raises():
    with pytest.raises(ValueError, match="Billing commands require a Cribl Cloud URL"):
        extract_org_id("https://cribl.internal.company.com")


def test_bare_cribl_cloud_raises():
    with pytest.raises(ValueError, match="Billing commands require a Cribl Cloud URL"):
        extract_org_id("https://cribl.cloud")
