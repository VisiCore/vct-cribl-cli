"""Property tests (hypothesis) for invariants the CLI relies on.

Each property states something that must hold for every input, not just the
examples in the other test files:

* hoist_global_options keeps the meaning of the command line;
* the health report's group counts add up;
* a group's source/destination counts add up;
* format_bytes labels and rounds consistently;
* a rate-limited request never waits longer than 10 seconds.
"""
from __future__ import annotations

import math
import re
from unittest.mock import MagicMock

import click
import httpx
import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from cribl_cli.api.client import _RETRY_AFTER_MAX, _retry_delay
from cribl_cli.cli import _option_names, _value_counts, cli, hoist_global_options
from cribl_cli.commands.catalog import iter_commands
from cribl_cli.commands.health import classify_groups
from cribl_cli.utils.io_health import check_groups
from cribl_cli.utils.units import format_bytes

# ---------------------------------------------------------------------------
# hoist_global_options
# ---------------------------------------------------------------------------

_ROOT_VALUES = _value_counts(cli)                      # {"-p": 1, "--fields": 1, ...}
_ROOT_FLAGS = sorted(_option_names(cli) - set(_ROOT_VALUES) - {"--version", "-h", "--help"})
_LEAVES = dict(iter_commands(cli))
# Tokens a value or a positional may equal: the names of global options, so
# the property covers `-H --dry-run` and `api POST /x -d --verbose`.
_TRICKY = sorted({*_ROOT_VALUES, *_ROOT_FLAGS})
_plain = st.text(alphabet="abcxyz0123456789/._:,{}\"", min_size=1, max_size=8)


@st.composite
def _global_option(draw, target_names: set[str]) -> list[str]:
    """One global option the target command does not define itself, in any written form."""
    flags = [f for f in _ROOT_FLAGS if f not in target_names]
    values = [o for o in _ROOT_VALUES if o not in target_names]
    if flags and (not values or draw(st.booleans())):
        return [draw(st.sampled_from(flags))]
    name = draw(st.sampled_from(values))
    value = draw(st.one_of(_plain, st.sampled_from(_TRICKY)))
    form = draw(st.sampled_from(["split", "equals", "attached"]))
    if form == "equals" and name.startswith("--"):
        return [f"{name}={value}"]
    if form == "attached" and len(name) == 2 and not value.startswith("-"):
        return [f"{name}{value}"]
    return [name, value]


@st.composite
def _command_line(draw):
    """``(argv, expected)``: a command line with global options written anywhere
    (but never between an option and its value), and what hoisting must turn
    it into: every global option first, in the order written, then the
    command path and the command's own tokens untouched."""
    path = draw(st.sampled_from(sorted(_LEAVES)))
    cmd = _LEAVES[path]
    target_names = _option_names(cmd)
    own_values = {o: n for o, n in _value_counts(cmd).items() if o.startswith("-")}

    own_tokens: list[list[str]] = []  # units that must stay together and in order
    for _ in range(draw(st.integers(0, 4))):
        choice = draw(st.sampled_from(["positional", "option"] if own_values else ["positional"]))
        if choice == "positional":
            own_tokens.append([draw(_plain)])
        else:
            opt = draw(st.sampled_from(sorted(own_values)))
            vals = [draw(st.one_of(_plain, st.sampled_from(_TRICKY))) for _ in range(own_values[opt])]
            own_tokens.append([opt, *vals])

    globals_: list[list[str]] = [draw(_global_option(target_names)) for _ in range(draw(st.integers(0, 4)))]
    words = path.split()
    # Slots: 0 = before the first command word; k = after the k-th unit of
    # [*command words, *own units]. Globals may go in any slot.
    units: list[list[str]] = [[w] for w in words] + own_tokens
    slots = [draw(st.integers(0, len(units))) for _ in globals_]
    argv: list[str] = []
    for i in range(len(units) + 1):
        for g, slot in zip(globals_, slots, strict=True):
            if slot == i:
                argv.extend(g)
        if i < len(units):
            argv.extend(units[i])

    tail: list[str] = []
    if draw(st.booleans()):
        tail = ["--", *draw(st.lists(st.sampled_from([*_TRICKY, "x", "--"]), max_size=4))]
    argv += tail

    # Globals before the command keep their place at the front; the others
    # follow them in the order they are written.
    placed = sorted(zip(slots, range(len(globals_)), globals_, strict=True), key=lambda t: (t[0], t[1]))
    front = [g for s, _i, g in placed if s == 0]
    later = [g for s, _i, g in placed if s > 0]
    expected = [t for g in front for t in g] + [t for g in later for t in g] + words
    expected += [t for u in own_tokens for t in u] + tail
    return argv, expected


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_command_line())
def test_hoisting_keeps_the_meaning_of_the_command_line(case):
    argv, expected = case
    assert hoist_global_options(cli, argv) == expected


@settings(max_examples=200, deadline=None)
@given(st.lists(st.sampled_from([*_TRICKY, "x", "--", "sources", "list"]), max_size=6))
def test_nothing_after_a_bare_double_dash_moves(tail):
    argv = ["sources", "list", "-g", "default", "--", *tail]
    out = hoist_global_options(cli, argv)
    assert out[out.index("--"):] == ["--", *tail]


@settings(max_examples=200, deadline=None)
@given(st.sampled_from(_TRICKY))
def test_a_value_equal_to_a_flag_name_stays_a_value(value):
    """`api POST /x -H --dry-run`: the header value is not the global --dry-run."""
    argv = ["api", "POST", "/x", "-H", value]
    assert hoist_global_options(cli, argv) == argv


# ---------------------------------------------------------------------------
# health report group counts
# ---------------------------------------------------------------------------

_ids = st.sampled_from(["default", "defaultHybrid", "fleet_a", "fleet_b", "search", "x10", ""])
_group = st.fixed_dictionaries({"id": _ids, "type": st.sampled_from(["stream", "edge", "search", "outpost"])})
_node = st.fixed_dictionaries({"group": _ids, "disconnected": st.booleans()})


@given(st.lists(_group, max_size=10), st.lists(_node, max_size=10))
def test_group_counts_always_add_up(groups, nodes):
    active, inactive, ignored = classify_groups(groups, nodes)
    assert len(active) + len(inactive) + len(ignored) == len(groups)
    # every group is in exactly one of the three
    placed = [id(g) for g in active + inactive + ignored]
    assert sorted(placed) == sorted(id(g) for g in groups)
    node_groups = {n["group"] for n in nodes}
    assert all(g["id"] in node_groups for g in active)
    assert all(g["type"] in ("search", "outpost") for g in ignored)


# ---------------------------------------------------------------------------
# source / destination counts
# ---------------------------------------------------------------------------

_item = st.fixed_dictionaries({
    "type": st.sampled_from(["syslog", "http", "splunk_lb", "default", "router"]),
    "disabled": st.booleans(),
    "level": st.one_of(st.none(), st.integers(0, 2)),  # the metric's value, or no row at all
})


def _fake_client(group: str, inputs: list[dict], outputs: list[dict]):
    """A leader with one group whose items have the generated metric levels."""
    listed = {"inputs": inputs, "outputs": outputs}

    def get(url, **kwargs):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if url.endswith("/system/inputs") and "/m/" in url:
            body = [{"id": i["id"], "type": i["type"], "disabled": i["disabled"]} for i in inputs]
        elif url.endswith("/system/outputs") and "/m/" in url:
            body = [{"id": i["id"], "type": i["type"], "disabled": i["disabled"]} for i in outputs]
        else:
            body = []  # packs, saved collectors, node status: nothing
        resp.json.return_value = {"items": body}
        return resp

    def post(url, json=None, **kwargs):
        dim = json["aggs"]["splitBys"][0]
        rows = listed["inputs" if dim == "input" else "outputs"]
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"results": [
            {"__worker_group": group, dim: f"{i['type']}:{i['id']}", "health": i["level"]}
            for i in rows if i["level"] is not None and not i["disabled"]
        ]}
        return resp

    client = MagicMock()
    client.get.side_effect = get
    client.post.side_effect = post
    return client


@settings(max_examples=150, deadline=None)
@given(st.lists(_item, max_size=8), st.lists(_item, max_size=8), st.booleans())
def test_green_yellow_red_no_metrics_and_disabled_add_up_to_total(inputs, outputs, connected):
    for kind, rows in (("in", inputs), ("out", outputs)):
        for n, row in enumerate(rows):
            row["id"] = f"{kind}{n}"
    client = _fake_client("g", inputs, outputs)
    nodes = [{"id": "n1", "hostname": "n1", "group": "g"}] if connected else []
    [res] = check_groups(client, [("g", nodes)], node_detail=False, collectors=False,
                         disconnected=None if connected else {"g": ["n1"]})
    for plural, rows in (("sources", inputs), ("destinations", outputs)):
        c = res["summary"][plural]
        assert c["healthy"] + c["warning"] + c["critical"] + c["no_metrics"] + c["disabled"] == c["total"]
        assert c["total"] == len(rows)
        assert c["disabled"] == sum(1 for r in rows if r["disabled"])
        if not connected:  # nothing runs: nothing may be called healthy, or unhealthy
            assert c["healthy"] == c["warning"] == c["critical"] == 0
    if not connected:
        assert res["healthy"] is None


# ---------------------------------------------------------------------------
# format_bytes
# ---------------------------------------------------------------------------

_UNIT_POWER = {"B": 0, "KiB": 1, "MiB": 2, "GiB": 3, "TiB": 4, "PiB": 5}
_SHAPE = re.compile(r"^(-?)(\d+(?:\.\d+)?) (B|KiB|MiB|GiB|TiB|PiB)$")


# Sizes anywhere, and sizes just below a unit boundary (1024**k minus a
# little), where rounding to the decimals shown can reach 1024 of the unit.
_sizes = st.one_of(
    st.integers(min_value=1, max_value=2**62),
    st.integers(1, 5).flatmap(lambda k: st.integers(1, max(1, 1024 ** k // 100)).map(lambda d: 1024 ** k - d)),
)


@given(_sizes, st.integers(min_value=0, max_value=4))
def test_format_bytes_round_trips_and_never_shows_1024_of_a_unit(n, decimals):
    text = format_bytes(n, decimals)
    m = _SHAPE.match(text)
    assert m, text
    number, unit = float(m.group(2)), m.group(3)
    power = _UNIT_POWER[unit]
    # The number shown is below 1024 of its unit (else the next unit is used)...
    assert number < 1024 or unit == "PiB", text
    # ...and is the value, rounded to the decimals shown.
    if power == 0:
        assert number == n
    else:
        assert abs(number * 1024**power - n) <= 0.5 * 10**-decimals * 1024**power + 1e-9 * n, text


@given(st.integers(min_value=1, max_value=2**62))
def test_format_bytes_sign(n):
    assert format_bytes(-n) == "-" + format_bytes(n)


def test_format_bytes_zero():
    assert format_bytes(0) == "0 B"


# ---------------------------------------------------------------------------
# the wait before a retry
# ---------------------------------------------------------------------------

_header = st.one_of(
    st.none(),
    st.floats(allow_nan=True, allow_infinity=True).map(repr),
    st.integers(-10**6, 10**9).map(str),
    st.text(max_size=12),
    st.just("Wed, 21 Oct 2026 07:28:00 GMT"),
)


def _response(status: int, retry_after: str | None) -> httpx.Response:
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    try:
        return httpx.Response(status, headers=headers)
    except (UnicodeEncodeError, ValueError):
        assume(False)


@given(st.sampled_from([429, 502, 503, 504]), _header, st.integers(0, 20), st.floats(0, 1, exclude_max=True))
def test_the_wait_before_a_retry_is_never_more_than_ten_seconds(status, retry_after, attempt, r):
    delay = _retry_delay(_response(status, retry_after), attempt, rand=lambda: r)
    assert _RETRY_AFTER_MAX == 10
    assert 0 < delay <= 10
    assert not math.isnan(delay)


@given(st.floats(0, 9, allow_nan=False), st.floats(0, 1, exclude_max=True))
def test_a_429_waits_at_least_what_it_asks_within_the_cap(asked, r):
    delay = _retry_delay(_response(429, repr(asked)), 0, rand=lambda: r)
    assert delay >= min(asked, 10)


@pytest.mark.parametrize("value", ["nan", "-5", "inf", "-inf", "", "soon"])
def test_unusable_retry_after_values(value):
    delay = _retry_delay(_response(429, value), 1, rand=lambda: 0.5)
    assert delay == (10 if value == "inf" else 2.0)


# A guard for the strategies themselves: every command line they draw must be
# one Click accepts once hoisted (a wrong expectation would otherwise go unseen).
def test_the_expected_form_is_accepted_by_click():
    from hypothesis import find
    argv, expected = find(_command_line(), lambda c: len(c[0]) > 6)
    ctx = cli.make_context("cribl", list(expected), resilient_parsing=True)
    assert isinstance(ctx.command, click.Group)
