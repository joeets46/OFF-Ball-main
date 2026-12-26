"""The command's exit codes and messages."""

import pytest

from offlake import cli
from offlake.hdfs import HdfsError
from offlake.star_build import BuildError


@pytest.fixture(autouse=True)
def no_settings(monkeypatch):
    for name in ("LAKE_ROOT", "HIVE_DATABASE", "STAR_ROOT", "STAR_HIVE_DATABASE",
                 "ETL_BATCH_ROWS", "HDFS_DATA_PROXY"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("problems, code", [([], 0), (["match: row 1"], 1)])
@pytest.mark.parametrize("command, function", [("verify", "run_verify"),
                                               ("star-verify", "run_star_verify")])
def test_verify_fails_when_there_are_differences(monkeypatch, command, function, problems, code):
    monkeypatch.setattr(cli, function, lambda config: problems)
    assert cli.main([command]) == code


def test_load_succeeds_quietly(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "run_load", seen.append)
    assert cli.main(["load"]) == 0
    assert seen[0].source_database


def test_star_build_succeeds(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "run_star_build", seen.append)
    assert cli.main(["star-build"]) == 0
    assert seen[0].star_database


def test_a_failed_star_build_is_one_line(monkeypatch, capsys):
    def fail(config):
        raise BuildError("nothing was published")
    monkeypatch.setattr(cli, "run_star_build", fail)
    assert cli.main(["star-build"]) == 1
    assert capsys.readouterr().err == "offlake star-build: nothing was published\n"


def test_an_expected_error_is_one_line_without_a_traceback(monkeypatch, capsys):
    def down(config):
        raise HdfsError("cannot reach HDFS")
    monkeypatch.setattr(cli, "run_load", down)
    assert cli.main(["load"]) == 1
    assert capsys.readouterr().err == "offlake load: cannot reach HDFS\n"


def test_a_bad_setting_is_reported_the_same_way(monkeypatch, capsys):
    monkeypatch.setenv("LAKE_ROOT", "/")
    assert cli.main(["load"]) == 1
    assert "LAKE_ROOT" in capsys.readouterr().err


def test_an_unexpected_error_is_not_hidden(monkeypatch):
    def broken(config):
        raise KeyError("bug")
    monkeypatch.setattr(cli, "run_load", broken)
    with pytest.raises(KeyError):
        cli.main(["load"])
