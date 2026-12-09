"""Output formatting: JSON (default) and table mode."""

from __future__ import annotations

import json
from typing import Any

import click


def _get_fields_from_context() -> list[str] | None:
    """Read --fields from the Click context if available."""
    try:
        ctx = click.get_current_context(silent=True)
        if ctx:
            obj = ctx.find_root().params.get("fields") or (ctx.obj or {}).get("fields")
            if obj:
                # "id," and "id, ,type" are the fields they name, not also an empty one.
                return [f.strip() for f in obj.split(",") if f.strip()] or None
    except RuntimeError:
        pass
    return None


class _Found:
    """What became of each requested field while the output was filtered."""

    def __init__(self) -> None:
        self.matched: set[str] = set()  # found somewhere
        self.vacuous: set[str] = set()  # led to an empty list or object: nothing to be missing from
        self.missed: set[str] = set()   # led to something that exists and does not have it

    def unknown(self, fields: list[str]) -> list[str]:
        """Fields that are in none of the output.

        An empty list says nothing either way (``unhealthy.id`` when nothing
        is unhealthy), so it excuses a field only while nothing contradicts
        it: one row with objects that lack the field is enough to report it.
        """
        return [f for f in fields
                if f not in self.matched and (f in self.missed or f not in self.vacuous)]


def _rows(data: Any) -> list | None:
    """The rows fields apply to: a list, or the ``items`` list of an envelope."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    return None


def _filter_fields(data: Any, fields: list[str], found: _Found | None = None) -> Any:
    """Filter data to only include the specified fields.

    The fields apply to each row: a list's items, or the ``items`` of a
    ``{"items": [...], ...}`` envelope, whose other keys (``count``, ``total``)
    are kept as they are. Rows that are not objects have no fields to choose
    from and are passed through. An object whose ``items`` is not a list is an
    ordinary object. What became of each field is recorded in *found*.
    """
    found = found if found is not None else _Found()
    wanted = [(f, f) for f in fields]
    rows = _rows(data)
    if rows is not None:
        kept = [_pick(row, wanted, found) if isinstance(row, dict) else row for row in rows]
        if isinstance(data, list):
            return kept
        out = {**data, "items": kept}
        out.setdefault("count", len(rows))
        return out
    if isinstance(data, dict):
        return _pick(data, wanted, found)
    return data


def _pick(d: dict, wanted: list[tuple[str, str]], found: _Found, nested: bool = False) -> dict:
    """Keep the wanted fields of *d*. ``a.b`` keeps only ``b`` inside ``a``.

    *wanted* pairs each path, relative to *d*, with the field as the user
    wrote it, which is what *found* records. A dotted field reaches into
    nested objects and into each object of a nested list (``status.health``,
    ``unhealthy.id``), keeping the nesting; a key that itself contains a dot
    is matched whole. This one walk decides both what is kept and what counts
    as found, so the two cannot disagree.

    A nested object or list in which none of the fields are found is left out,
    not kept as ``{}`` or ``[{}, {}]``. A nested list in which some are found
    keeps one entry per object, so the number of rows is still right; what is
    not an object in it cannot have the field and is dropped.

    *nested*: *d* was reached through a field's path, so a path that goes no
    further here is a miss. Top-level rows differ from one another too much
    for a missing key to mean that.
    """
    out: dict = {}
    touched: set[str] = set()
    for key, value in d.items():
        exact = [field for path, field in wanted if path == key]
        inner = [(path[len(key) + 1:], field) for path, field in wanted if path.startswith(key + ".")]
        touched.update(exact, (field for _path, field in inner))
        if exact:
            found.matched.update(exact)
            out[key] = value
            if inner:
                _pick_nested(value, inner, found)  # only to note which of them exist
            continue
        if inner:
            kept = _pick_nested(value, inner, found)
            if kept is not None:
                out[key] = kept
    if nested:
        found.missed.update(field for _path, field in wanted if field not in touched)
    return out


def _pick_nested(value: Any, wanted: list[tuple[str, str]], found: _Found) -> Any:
    """What is left of a nested *value* after choosing *wanted*; None for nothing."""
    fields = [field for _path, field in wanted]
    if value is None or value == {} or value == []:
        # Nothing here that a field could be missing from.
        found.vacuous.update(fields)
        return [] if value == [] and isinstance(value, list) else None
    if isinstance(value, dict):
        return _pick(value, wanted, found, nested=True) or None
    if isinstance(value, list):
        objects = [v for v in value if isinstance(v, dict)]
        if not objects:
            found.missed.update(fields)
            return None
        kept = [_pick(v, wanted, found, nested=True) for v in objects]
        return kept if any(kept) else None
    found.missed.update(fields)  # a plain value has nothing inside it
    return None


def _note_unknown_fields(data: Any, fields: list[str], found: _Found) -> list[str]:
    """Say so on stderr when a requested field is in none of the output; return those fields.

    Otherwise a mistyped --fields returns empty objects, which reads as "no
    data". *found* is what the filter itself recorded. Nothing is said about
    empty output: there is nothing to be missing from.
    """
    rows = _rows(data)
    rows = [r for r in (rows if rows is not None else [data]) if isinstance(r, dict)]
    if not rows:
        return []
    unknown = found.unknown(fields)
    if unknown:
        available = sorted({key for row in rows[:50] for key in row})
        shown = ", ".join(available[:25]) + (f", +{len(available) - 25} more" if len(available) > 25 else "")
        click.echo(
            f"--fields: nothing in the output is named {', '.join(unknown)}. Available: {shown}.",
            err=True,
        )
    return unknown


def _lookup(item: Any, column: str) -> Any:
    """A table cell: the key itself, or a dotted path into what it holds.

    The path goes through nested objects, through keys that contain a dot
    themselves, and through lists (one value per object in the list), the
    same way ``--fields`` does.
    """
    if not isinstance(item, dict):
        return None
    if column in item:
        return item[column]
    for key, value in item.items():
        if not column.startswith(str(key) + "."):
            continue
        rest = column[len(str(key)) + 1:]
        if isinstance(value, list):
            found = [v for v in (_lookup(entry, rest) for entry in value) if v is not None]
            if found:
                return found
        else:
            found = _lookup(value, rest)
            if found is not None:
                return found
    return None


def json_default_options(fn):
    """Options for a command that also has a human-readable report.

    JSON is the default, like every other command; ``--text`` asks for the
    report. ``--json`` is still accepted (it used to be required) and does
    nothing.
    """
    fn = click.option("--json", "as_json", is_flag=True, hidden=True,
                      help="JSON output. This is the default; the flag is kept for older scripts.")(fn)
    fn = click.option("--text", "as_text", is_flag=True,
                      help="Human-readable report instead of JSON.")(fn)
    return fn


def format_output(data: Any, *, table: bool = False, columns: list[str] | None = None) -> str:
    fields = _get_fields_from_context()
    if fields:
        found = _Found()
        filtered = _filter_fields(data, fields, found)
        unknown = _note_unknown_fields(data, fields, found)
        if unknown:
            # A field that is nowhere keeps nothing. While filtering, a row
            # with an empty list could not know that (`unhealthy.id` when
            # nothing is unhealthy keeps the `[]`), so filter once more without
            # it: every row then looks the same.
            filtered = _filter_fields(data, [f for f in fields if f not in unknown])
        data = filtered
        # The fields are all that is left, so they are the table's columns:
        # a command's own column list would show the others as blanks.
        columns = fields
    if not table:
        return json.dumps(data, indent=2)
    return format_table(data, columns)


def format_table(data: Any, columns: list[str] | None = None) -> str:
    from tabulate import tabulate

    rows = _rows(data)
    if rows is not None:
        data = rows

    if isinstance(data, list):
        if not data:
            return "(no results)"
        if isinstance(data[0], dict):
            cols = columns or list(data[0].keys())
            rows = []
            for item in data:
                rows.append([_truncate(_format_value(_lookup(item, c))) for c in cols])
            return tabulate(rows, headers=cols, tablefmt="grid")
        return tabulate([[_truncate(str(v))] for v in data], tablefmt="grid")

    if isinstance(data, dict):
        rows = [[k, _truncate(_format_value(v))] for k, v in data.items()]
        return tabulate(rows, headers=["Key", "Value"], tablefmt="grid")

    return str(data)


def _format_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if value is None:
        return ""
    return str(value)


def _truncate(s: str, max_len: int = 60) -> str:
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s
