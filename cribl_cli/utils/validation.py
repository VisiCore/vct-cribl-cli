"""Input validation helpers."""

from __future__ import annotations

import json as json_mod
import sys
from pathlib import Path
from typing import Any


def parse_port(value: str, label: str = "port") -> int:
    try:
        port = int(value)
    except ValueError:
        raise ValueError(f"Invalid {label}: {value!r} is not a number") from None
    if port < 1 or port > 65535:
        raise ValueError(f"Invalid {label}: {port} must be between 1 and 65535")
    return port


#: How a JSON argument may be given; reused in help text.
JSON_ARG_HELP = "inline JSON, @FILE to read a file, or @- to read stdin"


def parse_json(value: str, label: str = "JSON") -> Any:
    """Parse a JSON argument: inline JSON, ``@FILE`` or ``@-`` for stdin.

    Every command that takes JSON goes through here, so a large body never has
    to be shell-quoted: write it to a file and pass ``@body.json``, or pipe it
    in and pass ``@-``. Any problem is a ``ValueError`` naming where the JSON
    came from.
    """
    text, source = value, None
    if isinstance(value, str) and value.startswith("@"):  # JSON itself never starts with "@"
        name = value[1:]
        if name == "-":
            text, source = sys.stdin.read(), "stdin"
        else:
            try:
                text = Path(name).expanduser().read_text()
            except (OSError, UnicodeDecodeError) as exc:
                reason = getattr(exc, "strerror", None) or str(exc)
                raise ValueError(f"Cannot read {label} from {name}: {reason}") from exc
            source = name
        if not text.strip():
            raise ValueError(f"Invalid {label}: {source} is empty")
    try:
        return json_mod.loads(text)
    except json_mod.JSONDecodeError as e:
        where = f" (from {source})" if source else ""
        raise ValueError(f"Invalid {label}{where}: {e}") from e


# Server-computed fields that must not be sent back on an update.
SERVER_FIELDS: tuple[str, ...] = ("status", "notifications")


def merge_update(existing: object, updates: object) -> dict:
    """Build the body for a merge-on-update PATCH.

    Strips server-only fields from *existing*, then deep-merges *updates* into
    it so a partial nested update (e.g. ``{"conf": {"description": "x"}}``)
    keeps the sibling keys it did not mention.
    """
    if not isinstance(updates, dict):
        raise ValueError("Update must be a JSON object")
    if not isinstance(existing, dict):
        raise ValueError("Cannot update: the existing resource is not a JSON object")
    base = {k: v for k, v in existing.items() if k not in SERVER_FIELDS}
    return deep_merge(base, updates)


def deep_merge(base: dict, updates: dict) -> dict:
    """Recursively merge *updates* into *base*, returning a new dict.

    For nested dicts, values are merged rather than replaced.
    All other types (lists, scalars) are taken from *updates*.
    """
    merged = dict(base)
    for key, value in updates.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged
