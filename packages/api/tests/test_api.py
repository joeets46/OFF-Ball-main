"""The API against a real PostgreSQL 18, over a tiny offsim world.

Builds its own ``offball_sim_api_test`` database and drops it afterwards, so
``offball_sim`` is never touched. Skipped when the database is not running.
"""

from __future__ import annotations

import dataclasses

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict

from offball_api.db import connect
from offball_api.main import app
from offsim.backfill import backfill, reset_database
from offsim.config import PROFILES, database_url
from offsim.scenarios import DEFAULT_SCENARIOS
from offsim.sink import PostgresSink
from offsim.world import build_world

pytestmark = pytest.mark.database

TEST_DATABASE = "offball_sim_api_test"
EMPTY_DATABASE = "offball_sim_api_empty_test"


@pytest.fixture(scope="module")
def database():
    """A seeded test database, as a connection the tests can check answers with."""
    try:
        psycopg.connect(database_url("postgres"), connect_timeout=3).close()
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not reachable ({exc.__class__.__name__}); "
                    "start it with: make up")
    url = database_url(TEST_DATABASE)
    assert conninfo_to_dict(url)["dbname"] == TEST_DATABASE, "unset OFFSIM_DATABASE_URL"
    reset_database(url)
    tiny = dataclasses.replace(PROFILES["small"], name="tiny", period_minutes=0.2)
    with psycopg.connect(url, autocommit=True) as conn:
        backfill(build_world(tiny, 7, DEFAULT_SCENARIOS), PostgresSink(conn), log=lambda _: None)
        yield conn
    with psycopg.connect(database_url("postgres"), autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)')


@pytest.fixture
def client(database, monkeypatch):
    info = conninfo_to_dict(database_url(TEST_DATABASE))
    for key in ("host", "port", "user", "password"):
        monkeypatch.setenv(f"POSTGRES_{key.upper()}", str(info[key]))
    monkeypatch.setenv("API_DATABASE", TEST_DATABASE)
    return TestClient(app)


@pytest.fixture
def match_id(database):
    return database.execute("SELECT min(match_id) FROM tracking.match").fetchone()[0]


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_missing_database_is_503_without_connection_details(client, monkeypatch):
    monkeypatch.setenv("API_DATABASE", "offball_sim_does_not_exist")
    for path in ("/health", "/matches"):
        response = client.get(path)
        assert response.status_code == 503
        assert response.json()["database"] == "unavailable"
        assert "does_not_exist" not in response.text


@pytest.fixture
def empty_database(database):
    """A database with no tables, as an interrupted `make seed` can leave it."""
    with psycopg.connect(database_url("postgres"), autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{EMPTY_DATABASE}" WITH (FORCE)')
        admin.execute(f'CREATE DATABASE "{EMPTY_DATABASE}"')
        yield EMPTY_DATABASE
        admin.execute(f'DROP DATABASE IF EXISTS "{EMPTY_DATABASE}" WITH (FORCE)')


@pytest.mark.parametrize("path", [
    "/health", "/matches", "/matches/700001/off-ball-actions",
    "/matches/700001/zone-summary", "/off-ball-action-types"])
def test_database_without_tables_is_503(client, empty_database, monkeypatch, path):
    monkeypatch.setenv("API_DATABASE", empty_database)
    # Without this the test client re-raises the error instead of answering 500.
    response = TestClient(app, raise_server_exceptions=False).get(path)
    assert response.status_code == 503
    assert response.json()["database"] == "unavailable"
    assert "make seed" in response.json()["detail"]
    assert "tracking" not in response.text


def test_matches(client, database):
    body = client.get("/matches").json()
    assert len(body) == database.execute("SELECT count(*) FROM tracking.match").fetchone()[0]
    assert set(body[0]) == {"match_id", "kickoff_at", "home_team_name", "away_team_name",
                            "pitch_length_m", "pitch_width_m"}


def test_actions_page_through_every_action_once(client, database, match_id):
    path = f"/matches/{match_id}/off-ball-actions"
    expected = {r[0] for r in database.execute(
        "SELECT off_ball_action_id FROM tracking.off_ball_action WHERE match_id = %s", [match_id])}
    assert len(expected) > 1
    seen = []
    for offset in range(len(expected)):
        page = client.get(path, params={"limit": 1, "offset": offset}).json()
        assert page["total"] == len(expected)
        seen += [item["action_id"] for item in page["items"]]
    assert len(seen) == len(expected) and set(seen) == expected


def test_zone_summary_matches_the_table(client, database, match_id):
    body = client.get(f"/matches/{match_id}/zone-summary").json()
    expected = dict(database.execute("""
        SELECT z.zone_code, (SELECT count(*) FROM tracking.off_ball_action_zone az
                             JOIN tracking.off_ball_action a USING (off_ball_action_id)
                             WHERE az.pitch_zone_id = z.pitch_zone_id AND a.match_id = %s)
        FROM tracking.pitch_zone z""", [match_id]).fetchall())
    assert {z["zone_code"]: z["action_count"] for z in body} == expected
    assert sum(expected.values()) > 0


def test_action_types(client):
    body = client.get("/off-ball-action-types").json()
    assert len(body) == 7
    assert body[0] == {"type_code": "RUN_IN_BEHIND", "name": "Run in behind",
                       "phase": "in_possession"}


@pytest.mark.parametrize("resource", ["off-ball-actions", "zone-summary"])
def test_unknown_match_is_404(client, resource):
    assert client.get(f"/matches/1/{resource}").status_code == 404


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"offset": -1}])
def test_bad_paging_is_422(client, match_id, params):
    assert client.get(f"/matches/{match_id}/off-ball-actions", params=params).status_code == 422


def test_no_response_names_or_identifies_a_player(client, database, match_id):
    bodies = [client.get(path) for path in (
        "/matches", f"/matches/{match_id}/off-ball-actions?limit=200",
        f"/matches/{match_id}/zone-summary", "/off-ball-action-types")]
    assert all(r.status_code == 200 for r in bodies)
    text = " ".join(r.text for r in bodies)
    for name, player_id in database.execute("SELECT display_name, player_id FROM tracking.player"):
        assert name not in text
        assert str(player_id) not in text
    for word in ("player", "shirt", "email"):
        assert word not in text


def test_sessions_are_read_only(client):
    with connect() as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("DELETE FROM tracking.match")
