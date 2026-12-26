"""The SQL of the star schema, on a small raw lake written by hand."""

from datetime import date, datetime, timezone
from decimal import Decimal

import pyarrow as pa
import pytest

from offlake import star_build
from offlake.star_build import BuildError, transform
from offlake.star_tables import STAR_TABLES, UNKNOWN_ZONE

from star_data import BOX, DEFENSIVE, FINAL, LEFT, MIDDLE, raw_tables, rows


@pytest.fixture(scope="module")
def star():
    return transform(raw_tables())


def by_key(star, name):
    key = next(t.key for t in STAR_TABLES if t.name == name)
    out = {tuple(r[k] for k in key): r for r in star[name].to_pylist()}
    assert len(out) == star[name].num_rows, "duplicate keys"
    return {k[0] if len(k) == 1 else k: r for k, r in out.items()}


def test_every_action_is_there_exactly_once(star):
    assert star["fact_off_ball_action"]["off_ball_action_id"].to_pylist() == list(range(1, 10))


@pytest.mark.parametrize("table", STAR_TABLES, ids=lambda t: t.name)
def test_columns_and_keys(star, table):
    assert star[table.name].schema.equals(table.arrow_schema)
    by_key(star, table.name)
    for column, target in table.references:
        assert set(star[table.name][column].to_pylist()) <= set(by_key(star, target)), column


@pytest.mark.parametrize("action, zone", [
    (1, MIDDLE),         # the first of two thirds
    (2, DEFENSIVE),
    (3, FINAL),          # an analyst's action with one third
    (4, UNKNOWN_ZONE),   # an analyst's action with two: no order
    (5, UNKNOWN_ZONE),   # no zone at all
    (6, UNKNOWN_ZONE),   # only a half-space
    (7, MIDDLE),         # both thirds in the same frame: the lower id
    (9, UNKNOWN_ZONE),   # a time for only one of two thirds
])
def test_primary_zone_is_the_starting_third(star, action, zone):
    assert by_key(star, "fact_off_ball_action")[action]["primary_zone_id"] == zone


def test_the_first_third_follows_the_frame_number_not_the_zone_id():
    data = rows()
    data["off_ball_action_zone"] = [(1, MIDDLE, 1130), (1, FINAL, 1110)]
    assert by_key(transform(raw_tables(data)), "fact_off_ball_action")[1]["primary_zone_id"] == FINAL


def test_the_bridge_keeps_every_zone_and_marks_the_primary_one(star):
    bridge = by_key(star, "bridge_action_zone")
    assert set(bridge) == {(a, z) for a, z, _ in rows()["off_ball_action_zone"]}
    fact = by_key(star, "fact_off_ball_action")
    primary = {a: z for (a, z), r in bridge.items() if r["is_primary"]}
    assert primary == {a: r["primary_zone_id"] for a, r in fact.items()
                       if r["primary_zone_id"] != UNKNOWN_ZONE}
    assert not bridge[1, LEFT]["is_primary"] and not bridge[1, BOX]["is_primary"]


def test_time_comes_from_the_frames(star):
    fact = by_key(star, "fact_off_ball_action")
    assert (fact[1]["period"], fact[1]["start_clock_ms"], fact[1]["duration_s"]) == (
        1, 400, Decimal("2.000"))                         # 50 frames at 25 a second
    assert fact[2]["duration_s"] == Decimal("0.040")
    assert fact[7]["duration_s"] == Decimal("0.300")      # 3 frames at 10 a second


def test_an_analysts_action_has_no_time_but_a_date(star):
    action = by_key(star, "fact_off_ball_action")[3]
    assert action["period"] is action["start_clock_ms"] is action["duration_s"] is None
    assert action["date_key"] == 20260207


def test_team_and_shirt_are_those_of_the_match(star):
    fact = by_key(star, "fact_off_ball_action")
    names = ("team_side", "team_name", "shirt_number", "is_starter", "is_goalkeeper")
    assert [fact[1][n] for n in names] == ["H", "Reds", 10, True, False]
    assert [fact[2][n] for n in names] == ["A", "Blues", 1, True, True]
    assert [fact[7][n] for n in names] == ["A", "Reds", 20, False, False]
    # Player 9 is missing from the squad: the action stays, without a team.
    assert [fact[8][n] for n in names] == [None] * 5


def test_detection_columns_are_unchanged(star):
    action = by_key(star, "fact_off_ball_action")[1]
    assert (action["detection_method"], action["detection_model_version"],
            action["detection_confidence"], action["led_to_hudl_instance_id"]) == (
        "model", "v1", Decimal("0.875"), "shot-1")


def test_dates_are_utc_and_cover_whole_years(star):
    days = by_key(star, "dim_date")
    assert len(days) == 365 and min(days) == 20260101 and max(days) == 20261231
    assert by_key(star, "fact_off_ball_action")[7]["date_key"] == 20261231
    assert days[20260207] == {
        "date_key": 20260207, "full_date": date(2026, 2, 7), "year": 2026, "quarter": 1,
        "month": 2, "month_name": "February", "day": 7, "weekday": 6,
        "weekday_name": "Saturday", "is_weekend": True}
    assert not days[20260206]["is_weekend"]


def test_kickoff_keeps_its_time(star):
    assert by_key(star, "dim_match")[2]["kickoff_at"] == datetime(
        2026, 12, 31, 23, 30, tzinfo=timezone.utc)


def test_the_unknown_zone_is_the_only_added_row(star):
    zones = by_key(star, "dim_pitch_zone")
    assert set(zones) == {UNKNOWN_ZONE, 1, 2, 3, 4, 5, 6}
    assert zones[UNKNOWN_ZONE]["name"] == "Unknown" and zones[UNKNOWN_ZONE]["x_min"] is None
    assert {k for k, z in zones.items() if z["is_third"]} == {DEFENSIVE, MIDDLE, FINAL}


@pytest.mark.parametrize("dimension, raw", [
    ("dim_match", "match"), ("dim_player", "player"), ("dim_action_type", "off_ball_action_type")])
def test_the_other_dimensions_equal_their_raw_table(star, dimension, raw):
    source = raw_tables()[raw]
    assert star[dimension].equals(source.select(star[dimension].column_names))


def test_a_lake_without_actions_gives_empty_tables():
    data = rows() | {"off_ball_action": [], "off_ball_action_zone": []}
    star = transform(raw_tables(data))
    assert star["fact_off_ball_action"].num_rows == star["bridge_action_zone"].num_rows == 0
    assert star["dim_match"].num_rows == 2


def test_a_query_with_other_columns_is_refused(monkeypatch):
    monkeypatch.setattr(star_build, "_run", lambda db, name: pa.table({"wrong": [1]}))
    with pytest.raises(BuildError, match="dim_date.sql returns the columns"):
        transform(raw_tables())


def test_a_query_cannot_read_a_python_variable_as_a_table():
    match = raw_tables()["match"]  # noqa: F841
    without = {k: v for k, v in raw_tables().items() if k != "match"}
    with pytest.raises(star_build.duckdb.CatalogException, match="match"):
        transform(without)
