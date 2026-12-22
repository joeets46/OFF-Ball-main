"""The endpoints. All GET, all read-only.

Nothing here returns a player: no names, ids or shirt numbers. The response
models are the guard, since FastAPI drops any field they do not declare.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .db import get_conn

app = FastAPI(title="OFF-Ball API", version="0.1.0")

Conn = Annotated[psycopg.Connection, Depends(get_conn)]


class Health(BaseModel):
    status: str
    database: str


class Match(BaseModel):
    match_id: int
    kickoff_at: datetime
    home_team_name: str
    away_team_name: str
    pitch_length_m: float
    pitch_width_m: float


class ActionType(BaseModel):
    type_code: str
    name: str
    phase: str


class Action(BaseModel):
    action_id: int
    type_code: str
    # Null when an analyst coded the action from video, with no frames behind it.
    period: int | None
    start_frame: int | None
    end_frame: int | None
    start_clock_ms: int | None
    detection_method: str
    # Null for analyst-coded actions.
    detection_confidence: float | None


class ActionPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[Action]


class ZoneCount(BaseModel):
    zone_code: str
    name: str
    action_count: int


# UndefinedTable: the database exists but was never seeded, or not completely.
@app.exception_handler(psycopg.errors.UndefinedTable)
@app.exception_handler(psycopg.OperationalError)
def database_unavailable(request: Request, exc: psycopg.Error) -> JSONResponse:
    # The driver's message names the host and user, so it stays out of the response.
    return JSONResponse(status_code=503, content={
        "status": "error", "database": "unavailable",
        "detail": "Database unavailable or not set up. On a fresh setup, run `make seed` first."})


def _require_match(conn: psycopg.Connection, match_id: int) -> None:
    if conn.execute("SELECT 1 FROM tracking.match WHERE match_id = %s",
                    [match_id]).fetchone() is None:
        raise HTTPException(status_code=404, detail=f"match {match_id} not found")


@app.get("/health")
def health(conn: Conn) -> Health:
    # Reads a real table, so a database without the tables is not "ok".
    conn.execute("SELECT 1 FROM tracking.match LIMIT 1")
    return Health(status="ok", database="ok")


@app.get("/matches")
def matches(conn: Conn) -> list[Match]:
    return conn.execute("""
        SELECT match_id, kickoff_at, home_team_name, away_team_name,
               pitch_length_m, pitch_width_m
        FROM tracking.match
        ORDER BY kickoff_at, match_id""").fetchall()


@app.get("/matches/{match_id}/off-ball-actions")
def off_ball_actions(
    match_id: int,
    conn: Conn,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> ActionPage:
    _require_match(conn, match_id)
    total = conn.execute("SELECT count(*) AS n FROM tracking.off_ball_action "
                         "WHERE match_id = %s", [match_id]).fetchone()["n"]
    items = conn.execute("""
        SELECT a.off_ball_action_id AS action_id, t.type_code,
               s.period, s.frame_number AS start_frame, e.frame_number AS end_frame,
               s.period_clock_ms AS start_clock_ms,
               a.detection_method, a.detection_confidence
        FROM tracking.off_ball_action a
        JOIN tracking.off_ball_action_type t USING (off_ball_action_type_id)
        LEFT JOIN tracking.frame s ON s.frame_id = a.start_frame_id
        LEFT JOIN tracking.frame e ON e.frame_id = a.end_frame_id
        WHERE a.match_id = %s
        ORDER BY s.frame_number NULLS LAST, a.off_ball_action_id
        LIMIT %s OFFSET %s""", [match_id, limit, offset]).fetchall()
    return ActionPage(total=total, limit=limit, offset=offset, items=items)


@app.get("/matches/{match_id}/zone-summary")
def zone_summary(match_id: int, conn: Conn) -> list[ZoneCount]:
    """Actions that passed through each zone, zones with none included.

    Zones overlap and an action can cross several, so the counts add up to
    more than the number of actions.
    """
    _require_match(conn, match_id)
    return conn.execute("""
        SELECT z.zone_code, z.name, count(a.off_ball_action_id) AS action_count
        FROM tracking.pitch_zone z
        LEFT JOIN (tracking.off_ball_action_zone az
                   JOIN tracking.off_ball_action a
                     ON a.off_ball_action_id = az.off_ball_action_id AND a.match_id = %s)
               ON az.pitch_zone_id = z.pitch_zone_id
        GROUP BY z.pitch_zone_id, z.zone_code, z.name
        ORDER BY z.pitch_zone_id""", [match_id]).fetchall()


@app.get("/off-ball-action-types")
def off_ball_action_types(conn: Conn) -> list[ActionType]:
    return conn.execute("""
        SELECT type_code, name, phase
        FROM tracking.off_ball_action_type
        ORDER BY off_ball_action_type_id""").fetchall()
