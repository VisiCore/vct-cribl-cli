"""OAuth2 token management for Cribl Cloud and local auth."""

from __future__ import annotations

import threading
import time

import httpx

from cribl_cli.config.types import CriblConfig

_cached_token: dict | None = None  # {"token": str, "expires_at": float}
# Commands read many groups or nodes at once from a thread pool. Without the
# lock every thread that starts before the first token arrives asks for its
# own: eight sign-ins where one will do.
_token_lock = threading.Lock()


def clear_token_cache() -> None:
    global _cached_token
    _cached_token = None


def _valid(cached: dict | None) -> bool:
    return bool(cached) and time.time() < cached["expires_at"] - 60


def get_access_token(config: CriblConfig) -> str:
    global _cached_token
    cached = _cached_token
    if _valid(cached):
        return cached["token"]

    with _token_lock:
        # Another thread may have signed in while this one waited for the lock.
        cached = _cached_token
        if _valid(cached):
            return cached["token"]
        if config.auth_type == "cloud":
            token, expires_in = _get_cloud_token(config)
        else:
            token, expires_in = _get_local_token(config)
        _cached_token = {"token": token, "expires_at": time.time() + expires_in}
        return token


def _get_cloud_token(config: CriblConfig) -> tuple[str, int]:
    resp = httpx.post(
        "https://login.cribl.cloud/oauth/token",
        json={
            "grant_type": "client_credentials",
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "audience": "https://api.cribl.cloud",
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["access_token"], data.get("expires_in", 3600)


def _get_local_token(config: CriblConfig) -> tuple[str, int]:
    resp = httpx.post(
        f"{config.base_url}/api/v1/auth/login",
        json={
            "username": config.username,
            "password": config.password,
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["token"], data.get("expiresIn", 3600)
