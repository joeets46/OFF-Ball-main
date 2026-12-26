"""star-verify accepts a correct star schema, and finds every kind of damage."""

import shutil
from datetime import date, datetime, timezone
from decimal import Decimal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from star_data import CONFIG, FINAL, MIDDLE, RAW_2, STAR, Lake, rows, without_action_9

from offlake import star_verify
from offlake.star_tables import STAR_TABLES
from offlake.star_verify import verify_star

FACT, BRIDGE = "fact_off_ball_action", "bridge_action_zone"


class Built(Lake):
    """A lake with a star schema, whose files a test can damage."""

    def __init__(self, base):
        super().__init__(base)
        self.build()
        self.log.clear()

    def verify(self):
        return verify_star(self.hdfs, self.raw, self.star, CONFIG, self.log.append)

    def file(self, table):
        [location] = self.star.locations(table)
        return self.hdfs.path(location.removeprefix(CONFIG.lake_fs)) / "part-00000.parquet"

    def damage(self, table, change):
        """Replace the rows in the file, and the row count, as a wrong build would."""
        changed = change(pq.read_table(self.file(table)))
        pq.write_table(changed, self.file(table))
        self.client.tables[table].parameters["offlake.row_count"] = str(changed.num_rows)

    def set(self, table, column, value, row=0):
        def change(t):
            values = t[column].to_pylist()
            values[row] = value
            i = t.schema.get_field_index(column)
            return t.set_column(i, t.schema.field(i), pa.array(values, t.schema.field(i).type))
        self.damage(table, change)


@pytest.fixture
def lake(tmp_path):
    return Built(tmp_path)


def about(problems, what):
    return [p.removeprefix(what + ": ") for p in problems if p.startswith(what + ": ")]


def test_a_correct_star_schema_has_no_differences(lake):
    lake.client.calls.clear()
    lake.raw_client.calls.clear()
    before = lake.files("/lake")
    assert lake.verify() == []
    assert lake.log[-1] == "the star schema equals the raw tables"
    assert sum(line.startswith("  ok") for line in lake.log) == 6 + len(STAR_TABLES)
    assert lake.files("/lake") == before and not lake.client.calls and not lake.raw_client.calls


def test_it_shares_no_code_with_the_build():
    for name, value in vars(star_verify).items():
        assert name != "duckdb" and getattr(value, "__module__", "") != "offlake.star_build", name


# -- your three requirements --------------------------------------------------

def test_a_lost_action_is_found(lake):
    lake.damage(FACT, lambda t: t.slice(1))
    problems = lake.verify()
    assert about(problems, "actions") == ["1 action(s) lost, such as 1"]
    assert len(about(problems, FACT)) == 1
    assert "actions with match_id 1: 8 in the raw tables, 7 in the star tables" in (
        about(problems, "totals"))
    assert lake.log[-1] == f"{len(problems)} difference(s)"


def test_a_duplicated_action_is_found(lake):
    lake.damage(FACT, lambda t: pa.concat_tables([t, t.slice(4, 1)]))
    assert about(lake.verify(), "actions") == [
        "1 action(s) more than once in the fact table, such as 5"]


def test_an_action_lost_and_another_duplicated_is_found(lake):
    """The number of rows is right, and only the ids are wrong."""
    lake.damage(FACT, lambda t: pa.concat_tables([t.slice(1), t.slice(4, 1)]))
    assert about(lake.verify(), "actions") == [
        "1 action(s) lost, such as 1", "1 action(s) more than once in the fact table, such as 5"]


def test_an_invented_action_is_found(lake):
    lake.set(FACT, "off_ball_action_id", 99, row=8)
    assert about(lake.verify(), "actions") == [
        "1 action(s) lost, such as 9", "1 action(s) not in the raw tables, such as 99"]


@pytest.mark.parametrize("value", [99, None], ids=["unknown", "empty"])
@pytest.mark.parametrize("table, column, target", [
    (t.name, column, target) for t in STAR_TABLES for column, target in t.references])
def test_a_broken_key_is_found(lake, table, column, target, value):
    lake.set(table, column, value)
    assert about(lake.verify(), "keys") == [
        f"{table}.{column}: 1 row(s) with a value that is not in {target}, such as {value}"]


def test_a_missing_dimension_row_is_found(lake):
    lake.damage("dim_player", lambda t: t.slice(1))
    problems = lake.verify()
    assert "7 row(s) with a value that is not in dim_player, such as 7" in (
        about(problems, "keys")[0])


@pytest.mark.parametrize("column, value, message", [
    ("match_id", 2, "actions with match_id 1: 8 in the raw tables, 7 in the star tables"),
    ("player_id", 8, "actions with player_id 7: 7 in the raw tables, 6 in the star tables"),
    ("off_ball_action_type_id", 4,
     "actions with off_ball_action_type_id 1: 8 in the raw tables, 7 in the star tables"),
    ("detection_method", "analyst",
     "actions with detection_method analyst: 3 in the raw tables, 4 in the star tables"),
    ("detection_confidence", Decimal("0.870"),
     "sum of detection_confidence: 5.375 in the raw tables, 5.370 in the star tables"),
    ("period", None, "actions with frames: 6 in the raw tables, 5 in the star tables"),
])
def test_a_wrong_total_is_found(lake, column, value, message):
    lake.set(FACT, column, value)
    assert about(lake.verify(), "totals") == [message]


# -- every value --------------------------------------------------------------

@pytest.mark.parametrize("table, column", [
    (t.name, column) for t in STAR_TABLES for column, _ in t.columns])
def test_a_wrong_value_in_any_column_is_found(lake, table, column):
    old = pq.read_table(lake.file(table))[column]
    new = {pa.bool_(): lambda: not old[0].as_py(), pa.string(): lambda: "wrong",
           pa.date32(): lambda: date(1999, 1, 1),
           pa.timestamp("us", "UTC"): lambda: datetime(1999, 1, 1, tzinfo=timezone.utc)}
    lake.set(table, column, new.get(old.type, lambda: 6)())
    assert about(lake.verify(), table)


@pytest.mark.parametrize("table", [t.name for t in STAR_TABLES])
def test_a_duplicated_row_in_any_table_is_found(lake, table):
    lake.damage(table, lambda t: pa.concat_tables([t, t.slice(0, 1)]))
    assert about(lake.verify(), table)


def test_the_order_of_the_rows_does_not_matter(lake):
    lake.damage(FACT, lambda t: t.take(list(reversed(range(t.num_rows)))))
    assert lake.verify() == []


def test_a_run_back_starts_in_the_third_entered_first(lake):
    """Not in the lowest zone id, which is the same thing for a run forward."""
    lake.load(rows() | {"off_ball_action_zone": [(1, MIDDLE, 1130), (1, FINAL, 1110)]}, RAW_2)
    lake.build()
    assert lake.verify() == []
    lake.set(FACT, "primary_zone_id", MIDDLE)
    assert about(lake.verify(), FACT) == [
        "row off_ball_action_id=1: primary_zone_id is 3 in the raw tables, 2 in the star tables"]


# -- versions and files -------------------------------------------------------

def test_a_newer_load_is_named_with_the_differences(lake):
    lake.load(without_action_9(), RAW_2)
    problems = lake.verify()
    assert about(problems, "actions") == ["1 action(s) not in the raw tables, such as 9"]
    assert RAW_2 in lake.log[-2] and "Run `make star-build`" in lake.log[-2]
    lake.build()
    assert lake.verify() == []


def test_a_newer_load_of_the_same_rows_is_only_a_note(lake):
    lake.load(run_id=RAW_2)
    assert lake.verify() == []
    assert "Run `make star-build`" in lake.log[-2]


@pytest.mark.parametrize("client, table, command", [
    ("raw_client", "player", "lake-load"), ("client", "dim_player", "star-build")])
def test_a_missing_table_is_named(lake, client, table, command):
    del getattr(lake, client).tables[table]
    [problem] = lake.verify()
    assert f"has no table {table}: run `make {command}` first" in problem


@pytest.mark.parametrize("client, table, command", [
    ("raw_client", "player", "lake-load"), ("client", FACT, "star-build")])
def test_tables_of_two_runs_are_found(lake, client, table, command):
    getattr(lake, client).tables[table].parameters["offlake.run_id"] = "run_other"
    [problem] = about(lake.verify(), "one version")
    assert "different runs" in problem and f"`make {command}`" in problem


@pytest.mark.parametrize("frame", [1010, 2005, 99999], ids=["old capture", "other match", "none"])
def test_an_action_on_the_wrong_frames_is_found(lake, frame):
    data = rows()
    first = data["off_ball_action"][0]
    data["off_ball_action"][0] = (*first[:4], frame, frame, *first[6:])
    lake.load(data)
    assert about(lake.verify(), "frames") == ["1 action(s) use other frames, such as action 1"]


def test_a_missing_file_is_found(lake):
    shutil.rmtree(lake.file(FACT).parent)
    problems = lake.verify()
    assert about(problems, "files") == [f"{FACT}: read 0 rows, but 9 were written"]
    assert about(problems, "actions") == ["9 action(s) lost, such as 1"]


def test_a_file_that_disappears_is_one_clear_problem(lake, monkeypatch):
    def gone(path):
        raise FileNotFoundError(path)
    monkeypatch.setattr(lake.hdfs, "open", gone)
    [problem] = lake.verify()
    assert "is a load or a build running?" in problem


def test_a_file_with_another_type_is_found(lake):
    lake.damage(FACT, lambda t: t.set_column(1, "match_id", t["match_id"].cast(pa.int32())))
    [problem] = lake.verify()
    assert "other columns or types" in problem


def test_a_wrong_hive_type_is_found(lake):
    lake.client.tables["dim_player"].sd.cols[0].type = "int"
    [problem] = lake.verify()
    assert "Hive columns" in problem and "('player_id', 'int')" in problem


def test_a_lake_without_actions(lake):
    lake.load(rows() | {"off_ball_action": [], "off_ball_action_zone": []}, RAW_2)
    lake.build()
    assert lake.verify() == []


def test_verify_looks_where_the_build_wrote(monkeypatch):
    seen = []

    class Recorder:
        def __init__(self, config):
            seen.append(config.lake_root)
            raise RuntimeError("far enough")
    monkeypatch.setattr(star_verify, "Hdfs", Recorder)
    with pytest.raises(RuntimeError):
        star_verify.run_star_verify(CONFIG)
    assert seen == [STAR.lake_root]
