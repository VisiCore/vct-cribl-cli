"""Tests for output formatting (JSON and table modes)."""

from __future__ import annotations

import json

from cribl_cli.output.formatter import _truncate, format_output, format_table


# ---------------------------------------------------------------------------
# JSON output (default)
# ---------------------------------------------------------------------------


def test_format_output_json_default():
    """Default output is pretty-printed JSON."""
    data = {"id": "src1", "type": "syslog"}

    result = format_output(data)

    parsed = json.loads(result)
    assert parsed == data
    # Verify it is indented (pretty-printed)
    assert "\n" in result


# ---------------------------------------------------------------------------
# Table output
# ---------------------------------------------------------------------------


def test_format_output_table_list():
    """Table mode renders a list of dicts as a grid table."""
    data = [
        {"id": "p1", "name": "Pipeline A"},
        {"id": "p2", "name": "Pipeline B"},
    ]

    result = format_output(data, table=True)

    assert "p1" in result
    assert "Pipeline A" in result
    assert "p2" in result
    assert "Pipeline B" in result
    # Grid table format has "+" characters
    assert "+" in result


def test_format_output_table_dict():
    """Table mode renders a single dict as key/value rows."""
    data = {"id": "src1", "type": "syslog", "port": 514}

    result = format_output(data, table=True)

    assert "Key" in result
    assert "Value" in result
    assert "id" in result
    assert "src1" in result
    assert "syslog" in result


def test_format_output_table_empty_list():
    """Table mode with empty list shows '(no results)'."""
    result = format_output([], table=True)

    assert "(no results)" in result


def test_format_output_table_unwraps_items():
    """Table mode unwraps {"items": [...]} wrappers."""
    data = {"items": [{"id": "a"}, {"id": "b"}]}

    result = format_output(data, table=True)

    assert "a" in result
    assert "b" in result


# ---------------------------------------------------------------------------
# Truncation
# ---------------------------------------------------------------------------


def test_truncate_long_values():
    """Values longer than max_len are truncated with '...'."""
    short = "hello"
    assert _truncate(short) == "hello"

    long_val = "x" * 100
    truncated = _truncate(long_val, max_len=60)
    assert len(truncated) == 60
    assert truncated.endswith("...")


def test_truncate_exact_boundary():
    """A string exactly at max_len is not truncated."""
    val = "a" * 60
    assert _truncate(val, max_len=60) == val


def test_fields_can_reach_into_nested_objects_and_lists():
    """--fields id,status.health keeps the nesting; a path through a list applies to each element."""
    from cribl_cli.output.formatter import _filter_fields, _lookup

    data = {"items": [
        {"id": "a", "type": "syslog", "status": {"health": "Red", "metrics": {"n": 1}},
         "nodes": [{"host": "n1", "ok": True}, {"host": "n2", "ok": False}]},
        {"id": "b", "type": "http"},
    ], "count": 2}

    out = _filter_fields(data, ["id", "status.health", "nodes.host"])

    assert out["items"] == [
        {"id": "a", "status": {"health": "Red"}, "nodes": [{"host": "n1"}, {"host": "n2"}]},
        {"id": "b"},
    ]
    assert _lookup(out["items"][0], "status.health") == "Red"
    assert _lookup(out["items"][1], "status.health") is None


def _fmt(fields: str, data, **kwargs) -> str:
    """format_output(data) as it runs under `cribl --fields FIELDS ...`."""
    import click

    ctx = click.Context(click.Command("cribl"))
    ctx.params["fields"] = fields
    with ctx:
        return format_output(data, **kwargs)


def test_a_field_that_matches_nothing_is_reported(capsys):
    """A mistyped --fields would otherwise return empty objects, which reads as "no data"."""
    data = {"items": [{"id": "a", "status": {"health": "Red"}}, {"id": "b"}]}

    _fmt("id,status.health", data)                               # both exist somewhere: quiet
    assert capsys.readouterr().err == ""

    _fmt("id,helth,status.nope", data)
    err = capsys.readouterr().err
    assert "helth, status.nope" in err and "Available: id, status." in err

    _fmt("anything", [])                                         # nothing to be missing from
    _fmt("anything", {"items": []})
    _fmt("unhealthy.id", {"group": "g", "unhealthy": []})        # an empty list: nothing to be missing from
    _fmt("status,status.health", {"status": {"health": "Red"}})  # the whole object and a part of it
    assert capsys.readouterr().err == ""


def test_the_warning_and_the_output_never_disagree(capsys):
    """What is reported as not found is not in the output, and what is in the output is not reported."""
    # A dotted path into a list of plain values: there is no such field, and the list is not kept.
    assert json.loads(_fmt("tags.x", {"id": 1, "tags": ["a", "b"]})) == {}
    assert "nothing in the output is named tags.x" in capsys.readouterr().err

    # A key that itself contains a dot is a prefix like any other.
    assert json.loads(_fmt("a.b.c", {"a.b": {"c": 1, "d": 2}})) == {"a.b": {"c": 1}}
    assert json.loads(_fmt("a.b", {"a.b": {"c": 1}, "x": 2})) == {"a.b": {"c": 1}}
    assert capsys.readouterr().err == ""


def test_a_nested_field_that_is_missing_leaves_no_empty_object(capsys):
    out = json.loads(_fmt("id,status.nope", [{"id": 1, "status": {"health": "Green"}}]))

    assert out == [{"id": 1}]  # not {"id": 1, "status": {}}
    assert "nothing in the output is named status.nope" in capsys.readouterr().err

    # A nested list keeps one entry per object, so the number of rows is still right...
    rows = {"unhealthy": [{"id": "a", "message": "m"}, {"id": "b"}], "empty": []}
    assert json.loads(_fmt("unhealthy.message,empty.id", rows)) == {
        "unhealthy": [{"message": "m"}, {}], "empty": [],
    }


def test_an_empty_list_in_one_row_does_not_excuse_a_field_no_row_has(capsys):
    """`unhealthy: []` says nothing about `unhealthy.TYPO`; a row whose objects lack it does."""
    rows = [{"id": "a", "unhealthy": []}, {"id": "b", "unhealthy": [{"id": "http"}]}]

    out = json.loads(_fmt("id,unhealthy.TYPO", rows))

    # No [{}] where nothing matched, and no `[]` left on the other row either:
    # a field that is nowhere keeps nothing, the same on every row.
    assert out == [{"id": "a"}, {"id": "b"}]
    assert "nothing in the output is named unhealthy.TYPO" in capsys.readouterr().err
    deep = [{"id": "r1", "a": [{"b": []}]}, {"id": "r2", "a": [{"b": [{"x": 1}]}]}]
    assert json.loads(_fmt("id,a.b.TYPO,a.b.x", deep)) == [{"id": "r1", "a": [{"b": []}]}, {"id": "r2", "a": [{"b": [{"x": 1}]}]}]
    assert json.loads(_fmt("id,a.b.TYPO", deep)) == [{"id": "r1"}, {"id": "r2"}]
    capsys.readouterr()

    # ...while rows that simply have no such list are no evidence against a real field.
    mixed = [{"group": "g", "unhealthy": []}, {"group": "x", "skipped": "no connected nodes"}]
    assert json.loads(_fmt("group,unhealthy.id", mixed)) == [{"group": "g", "unhealthy": []}, {"group": "x"}]
    assert capsys.readouterr().err == ""


def test_a_list_in_which_nothing_matches_is_left_out(capsys):
    data = {"id": "a", "unhealthy": [{"id": "http"}, {"id": "vd"}]}

    assert json.loads(_fmt("id,unhealthy.TYPO", data)) == {"id": "a"}  # not "unhealthy": [{}, {}]
    assert "nothing in the output is named unhealthy.TYPO" in capsys.readouterr().err


def test_an_object_with_an_items_key_that_is_not_a_list_is_an_ordinary_object(capsys):
    assert json.loads(_fmt("id", {"id": "a", "items": 5, "extra": "drop-me"})) == {"id": "a"}
    assert json.loads(_fmt("items", {"id": "a", "items": 5})) == {"items": 5}
    assert capsys.readouterr().err == ""
    # The table shows the object too, not just the 5.
    table = format_table({"id": "a", "items": 5})
    assert "id" in table and "items" in table


def test_a_stray_comma_in_fields_is_not_an_empty_field(capsys):
    assert json.loads(_fmt("id,", {"id": "a", "x": 1})) == {"id": "a"}
    assert json.loads(_fmt(" id , ,x ", {"id": "a", "x": 1, "y": 2})) == {"id": "a", "x": 1}
    assert json.loads(_fmt(",", {"id": "a"})) == {"id": "a"}  # no field named: nothing is filtered
    assert capsys.readouterr().err == ""


def test_fields_keep_the_rest_of_an_items_envelope():
    data = {"items": [{"id": 1, "x": 2}, "loose"], "count": 2, "total": 40, "next": "abc"}

    assert json.loads(_fmt("id", data)) == {"items": [{"id": 1}, "loose"], "count": 2, "total": 40, "next": "abc"}
    assert json.loads(_fmt("id", {"items": [{"id": 1, "x": 2}]})) == {"items": [{"id": 1}], "count": 1}


def test_fields_are_the_columns_of_a_table():
    """A command's own column list would show the fields that were not asked for as blank columns."""
    rows = [{"hostname": "h", "group": "g", "max_cpu": 3, "status": {"health": "Red"}}]

    table = _fmt("hostname,status.health", rows, table=True, columns=["hostname", "group", "max_cpu"])

    header = [cell.strip() for cell in table.splitlines()[1].strip("|").split("|")]
    assert header == ["hostname", "status.health"]
    assert "Red" in table and "group" not in table


def test_table_cells_follow_the_same_paths_as_fields():
    from cribl_cli.output.formatter import _lookup

    assert _lookup({"status": {"a.b": 1}}, "status.a.b") == 1            # a dotted key below the top
    assert _lookup({"a.b": {"c": 1}}, "a.b.c") == 1
    assert _lookup({"unhealthy": [{"id": 1}, {"id": 2}, "x"]}, "unhealthy.id") == [1, 2]  # through a list
    assert _lookup({"status": {"health": "Red"}}, "status.nope") is None
    assert _lookup({"status": "plain"}, "status.health") is None
