"""Tests for config loading cascades: CLI > env > saved profiles."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cribl_cli.config.loader import load_config, load_rc, save_rc
from cribl_cli.config.types import CriblRc, ProfileConfig


# ---------------------------------------------------------------------------
# load_rc
# ---------------------------------------------------------------------------


def test_load_rc_returns_default_when_file_missing(mocker):
    """When ~/.criblrc does not exist, load_rc returns empty CriblRc defaults."""
    mock_path = MagicMock(spec=Path)
    mock_path.read_text.side_effect = FileNotFoundError

    rc = load_rc(path=mock_path)

    assert rc.profiles == {}
    assert rc.active_profile == "default"


def test_load_rc_parses_valid_file(mocker):
    """A valid .criblrc JSON is correctly parsed into profiles."""
    rc_data = {
        "profiles": {
            "prod": {
                "baseUrl": "https://cribl.example.com",
                "authType": "cloud",
                "clientId": "cid123",
                "clientSecret": "csec456",
            },
            "local": {
                "baseUrl": "https://localhost:9000",
                "authType": "local",
                "username": "admin",
                "password": "secret",
            },
        },
        "activeProfile": "prod",
    }
    mock_path = MagicMock(spec=Path)
    mock_path.read_text.return_value = json.dumps(rc_data)

    rc = load_rc(path=mock_path)

    assert "prod" in rc.profiles
    assert "local" in rc.profiles
    assert rc.active_profile == "prod"
    assert rc.profiles["prod"].client_id == "cid123"
    assert rc.profiles["prod"].client_secret == "csec456"
    assert rc.profiles["local"].username == "admin"
    assert rc.profiles["local"].auth_type == "local"


# ---------------------------------------------------------------------------
# save_rc
# ---------------------------------------------------------------------------


def _rc() -> CriblRc:
    return CriblRc(
        profiles={
            "default": ProfileConfig(
                base_url="https://cribl.example.com",
                auth_type="cloud",
                client_id="cid",
                client_secret="csec",
            )
        },
        active_profile="default",
    )


def test_save_rc_writes_json(tmp_path):
    """save_rc writes the profiles as JSON, readable by the owner only."""
    path = tmp_path / ".criblrc"
    save_rc(_rc(), path=path)

    parsed = json.loads(path.read_text())
    assert parsed["activeProfile"] == "default"
    assert parsed["profiles"]["default"]["baseUrl"] == "https://cribl.example.com"
    assert parsed["profiles"]["default"]["clientId"] == "cid"
    assert parsed["profiles"]["default"]["clientSecret"] == "csec"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == [".criblrc"]  # no temporary file left behind


def test_save_rc_is_never_readable_by_others(tmp_path, monkeypatch):
    """The file is 0600 from the moment it exists, whatever the umask, and an
    existing world-readable file is replaced by a private one."""
    path = tmp_path / ".criblrc"
    path.write_text("{}")
    path.chmod(0o644)
    old_umask = os.umask(0)
    try:
        seen_modes = []
        real_replace = os.replace

        def spy_replace(src, dst):
            seen_modes.append(stat.S_IMODE(os.stat(src).st_mode))
            real_replace(src, dst)

        monkeypatch.setattr("cribl_cli.config.loader.os.replace", spy_replace)
        save_rc(_rc(), path=path)
    finally:
        os.umask(old_umask)
    assert seen_modes == [0o600]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_save_rc_follows_a_symlink(tmp_path):
    real = tmp_path / "real-rc"
    real.write_text("{}")
    link = tmp_path / ".criblrc"
    link.symlink_to(real)
    save_rc(_rc(), path=link)
    assert link.is_symlink()
    assert json.loads(real.read_text())["activeProfile"] == "default"


def test_save_rc_failure_leaves_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / ".criblrc"
    path.write_text('{"profiles": {}, "activeProfile": "old"}')

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("cribl_cli.config.loader.os.replace", boom)
    with pytest.raises(OSError):
        save_rc(_rc(), path=path)
    assert json.loads(path.read_text())["activeProfile"] == "old"
    assert [p.name for p in tmp_path.iterdir()] == [".criblrc"]


# ---------------------------------------------------------------------------
# load_config — priority cascades
# ---------------------------------------------------------------------------


def test_load_config_cli_overrides_env(monkeypatch, mocker):
    """CLI arguments take priority over environment variables."""
    monkeypatch.setenv("CRIBL_BASE_URL", "https://env.example.com")
    monkeypatch.setenv("CRIBL_CLIENT_ID", "env_cid")
    monkeypatch.setenv("CRIBL_CLIENT_SECRET", "env_csec")

    # Stub load_rc so it doesn't read the real file
    mocker.patch(
        "cribl_cli.config.loader.load_rc",
        return_value=CriblRc(),
    )

    cfg = load_config(
        base_url="https://cli.example.com",
        client_id="cli_cid",
        client_secret="cli_csec",
    )

    assert cfg.base_url == "https://cli.example.com"
    assert cfg.client_id == "cli_cid"
    assert cfg.client_secret == "cli_csec"


def test_load_config_env_overrides_saved(monkeypatch, mocker):
    """Environment variables override saved profile values."""
    saved_profile = ProfileConfig(
        base_url="https://saved.example.com",
        auth_type="cloud",
        client_id="saved_cid",
        client_secret="saved_csec",
    )
    mocker.patch(
        "cribl_cli.config.loader.load_rc",
        return_value=CriblRc(profiles={"default": saved_profile}, active_profile="default"),
    )

    monkeypatch.setenv("CRIBL_BASE_URL", "https://env.example.com")
    monkeypatch.setenv("CRIBL_CLIENT_ID", "env_cid")
    monkeypatch.setenv("CRIBL_CLIENT_SECRET", "env_csec")

    cfg = load_config()

    assert cfg.base_url == "https://env.example.com"
    assert cfg.client_id == "env_cid"
    assert cfg.client_secret == "env_csec"


def test_load_config_auto_detects_cloud(monkeypatch, mocker):
    """When client_id and client_secret are provided, auth_type is 'cloud'."""
    mocker.patch(
        "cribl_cli.config.loader.load_rc",
        return_value=CriblRc(),
    )

    cfg = load_config(
        base_url="https://example.cribl.cloud",
        client_id="cid",
        client_secret="csec",
    )

    assert cfg.auth_type == "cloud"


def test_load_config_auto_detects_local(monkeypatch, mocker):
    """When only username and password are provided, auth_type is 'local'."""
    mocker.patch(
        "cribl_cli.config.loader.load_rc",
        return_value=CriblRc(),
    )

    cfg = load_config(
        base_url="https://localhost:9000",
        username="admin",
        password="pass",
    )

    assert cfg.auth_type == "local"


def test_load_config_raises_without_base_url(mocker):
    """ValueError is raised when no base URL is configured anywhere."""
    mocker.patch(
        "cribl_cli.config.loader.load_rc",
        return_value=CriblRc(),
    )

    with pytest.raises(ValueError, match="No base URL configured"):
        load_config()
