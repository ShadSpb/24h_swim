"""
swim_sessions.py - Swim session endpoints
GET  /swim-sessions
POST /swim-sessions
PUT  /swim-sessions/<id>
"""

import logging
from datetime import datetime, timezone
from flask import Blueprint, request
from database import get_db
from utils import (
    new_uuid, ok, created, error, not_found, conflict,
    serialize_session, json_body, str_field, int_field, bool_field, timestamp_field,
)
import authz

sessions_bp = Blueprint("swim_sessions", __name__)
logger      = logging.getLogger(__name__)


@sessions_bp.route("/swim-sessions", methods=["GET"])
def list_sessions():
    competition_id = request.args.get("competitionId")
    team_id        = request.args.get("teamId")
    is_active_str  = request.args.get("isActive")

    if not competition_id:
        return error("competitionId is required")
    guard = authz.require_member(competition_id)
    if guard:
        return guard

    query  = "SELECT * FROM swim_sessions WHERE competition_id = ?"
    params = [competition_id]

    if team_id:
        query += " AND team_id = ?"
        params.append(team_id)
    if is_active_str is not None:
        query += " AND is_active = ?"
        params.append(1 if is_active_str.lower() in ("true", "1") else 0)

    query += " ORDER BY start_time DESC"

    with get_db() as db:
        rows = db.execute(query, params).fetchall()

    return ok([serialize_session(dict(r)) for r in rows])


@sessions_bp.route("/swim-sessions", methods=["POST"])
def create_session():
    """
    Start a new swim session.
    RULES: only one swimmer per team can be in the water at a time.
    """
    data = json_body()

    required = ["competitionId", "swimmerId", "teamId", "laneNumber"]
    missing  = [f for f in required if not data.get(f)]
    if missing:
        return error(f"Missing required fields: {', '.join(missing)}")

    competition_id = str_field(data, "competitionId", 64, required=True)
    swimmer_id     = str_field(data, "swimmerId", 64, required=True)
    team_id        = str_field(data, "teamId", 64, required=True)
    lane_number    = int_field(data, "laneNumber", 1, 1000, 1)

    guard = authz.require_member(competition_id)
    if guard:
        return guard

    # Validate competition allows check-in.
    # Swimmers may check in before the competition starts ("upcoming"), so the
    # first swimmer per team is ready in the water the moment counting opens.
    # Lap counting itself stays blocked until "active" (see lap_counts.py).
    CHECK_IN_STATUSES = ("upcoming", "active")
    sess_id = new_uuid()
    with get_db() as db:
        # One write transaction around checks + insert, so two referees tapping
        # at the same moment can't both pass the "one swimmer per team" check.
        db.execute("BEGIN IMMEDIATE")

        comp = db.execute(
            "SELECT status FROM competitions WHERE id = ?", (competition_id,)
        ).fetchone()
        if not comp:
            return error("Competition not found", 404)
        status = dict(comp)["status"]
        if status not in CHECK_IN_STATUSES:
            return error(f"Check-in is not allowed (status: {status})")

        # Validate swimmer exists and belongs to this team AND competition —
        # membership was only checked for the competition in the request.
        if not db.execute(
            "SELECT id FROM swimmers WHERE id = ? AND team_id = ? AND competition_id = ?",
            (swimmer_id, team_id, competition_id),
        ).fetchone():
            return error("Swimmer not found or does not belong to this team", 404)

        # RULES: one swimmer per team in water at a time
        if db.execute(
            """SELECT id FROM swim_sessions
               WHERE competition_id = ? AND team_id = ? AND is_active = 1""",
            (competition_id, team_id),
        ).fetchone():
            return conflict("Team already has an active swimmer")

        db.execute(
            """INSERT INTO swim_sessions
               (id, competition_id, swimmer_id, team_id, lane_number, lap_count, is_active)
               VALUES (?,?,?,?,?,0,1)""",
            (sess_id, competition_id, swimmer_id, team_id, lane_number),
        )
        row = db.execute("SELECT * FROM swim_sessions WHERE id = ?", (sess_id,)).fetchone()

    logger.info("Session started: swimmer %s team %s lane %d", swimmer_id, team_id, lane_number)
    return created(serialize_session(dict(row)))


@sessions_bp.route("/swim-sessions/<sess_id>", methods=["PUT"])
def update_session(sess_id):
    """
    End a swim session — the only change clients may make.

    `lapCount` in the body is ignored: it is maintained by POST /lap-counts, and
    clients send back a possibly stale copy. Re-opening is refused because it
    would bypass the check-in rules; start a new session instead. Ending a
    session that already ended is a no-op, so retries are safe.
    """
    with get_db() as db:
        existing = db.execute(
            "SELECT * FROM swim_sessions WHERE id = ?", (sess_id,)
        ).fetchone()
    if not existing:
        return not_found("Swim session")

    ex   = dict(existing)
    guard = authz.require_member(ex["competition_id"])
    if guard:
        return guard

    data = json_body()
    is_active = bool_field(data, "isActive", bool(ex["is_active"]))
    end_time  = timestamp_field(data, "endTime")

    if is_active and not ex["is_active"]:
        return conflict("An ended swim session cannot be re-opened")

    with get_db() as db:
        if not is_active and ex["is_active"]:
            db.execute(
                "UPDATE swim_sessions SET end_time = ?, is_active = 0 WHERE id = ? AND is_active = 1",
                (end_time or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), sess_id),
            )
            db.commit()
        row = db.execute("SELECT * FROM swim_sessions WHERE id = ?", (sess_id,)).fetchone()

    logger.info("Session updated: %s active=%s", sess_id, is_active)
    return ok(serialize_session(dict(row)))
