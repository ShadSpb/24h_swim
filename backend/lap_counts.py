"""
lap_counts.py - Lap counting endpoints
GET  /lap-counts
POST /lap-counts   — session check first, then double-count (429), then insert
"""

import logging
from datetime import datetime, timezone
from flask import Blueprint, request
from database import get_db
from utils import (
    new_uuid, ok, created, error, too_many_requests, serialize_lap_count,
    json_body, str_field, int_field, parse_utc,
)
import authz

lap_counts_bp = Blueprint("lap_counts", __name__)
logger        = logging.getLogger(__name__)


@lap_counts_bp.route("/lap-counts", methods=["GET"])
def list_lap_counts():
    competition_id = request.args.get("competitionId")
    team_id        = request.args.get("teamId")
    swimmer_id     = request.args.get("swimmerId")

    # Allow scoping by swimmer or team without an explicit competitionId — the
    # referee double-count check queries by swimmerId only. Derive the
    # competition from the filter so membership is still enforced (and a
    # cross-competition swimmer/team id can't leak another event's laps).
    if not competition_id:
        with get_db() as db:
            if swimmer_id:
                row = db.execute("SELECT competition_id FROM swimmers WHERE id = ?", (swimmer_id,)).fetchone()
                competition_id = dict(row)["competition_id"] if row else None
            elif team_id:
                row = db.execute("SELECT competition_id FROM teams WHERE id = ?", (team_id,)).fetchone()
                competition_id = dict(row)["competition_id"] if row else None

    # Members only; the public scoreboard uses the aggregated /stats endpoints.
    if not competition_id:
        return error("competitionId, teamId or swimmerId is required")
    guard = authz.require_member(competition_id)
    if guard:
        return guard

    query  = "SELECT * FROM lap_counts WHERE competition_id = ?"
    params = [competition_id]
    if team_id:
        query += " AND team_id = ?";        params.append(team_id)
    if swimmer_id:
        query += " AND swimmer_id = ?";     params.append(swimmer_id)
    query += " ORDER BY timestamp ASC"

    with get_db() as db:
        rows = db.execute(query, params).fetchall()
    return ok([serialize_lap_count(dict(r)) for r in rows])


@lap_counts_bp.route("/lap-counts", methods=["POST"])
def record_lap():
    """
    Record a lap. Validation order:
      1. Required fields present             → 400
      2. Competition exists & is active      → 404 / 422
      3. Active swim session exists          → 422  (BEFORE double-count)
      4. Double-count timeout per team       → 429 with Retry-After
      5. Insert + sync session lap_count
    """
    data = json_body()

    required = ["competitionId", "laneNumber", "teamId", "swimmerId", "refereeId"]
    missing  = [f for f in required if not data.get(f)]
    if missing:
        return error(f"Missing required fields: {', '.join(missing)}")

    competition_id = str_field(data, "competitionId", 64, required=True)
    lane_number    = int_field(data, "laneNumber", 1, 1000, 1)
    team_id        = str_field(data, "teamId", 64, required=True)
    swimmer_id     = str_field(data, "swimmerId", 64, required=True)
    referee_id     = str_field(data, "refereeId", 64, required=True)

    # Authorization: only a referee assigned to this competition (or its
    # organizer) may record laps. A referee's laps are always attributed to
    # their own referee id — never a client-supplied one — so a tampered
    # refereeId in the body cannot impersonate another official.
    guard = authz.require_member(competition_id)
    if guard:
        return guard
    ref = authz.referee_record(competition_id)
    if ref:
        referee_id = ref["id"]

    lap_id = new_uuid()
    with get_db() as db:
        # Everything below runs in one write transaction. With separate
        # connections, two simultaneous taps could both pass the double-count
        # check before either had inserted its lap.
        db.execute("BEGIN IMMEDIATE")

        # 1. Competition status
        comp = db.execute(
            "SELECT status, double_count_timeout FROM competitions WHERE id=?",
            (competition_id,)
        ).fetchone()
        if not comp:
            return error("Competition not found", 404)
        comp = dict(comp)
        if comp["status"] != "active":
            return error(f"Counting not allowed — competition is {comp['status']}", 422)

        # An organizer may count on behalf of a referee, but only one of theirs.
        if not ref and not db.execute(
            "SELECT id FROM referees WHERE id=? AND competition_id=?", (referee_id, competition_id)
        ).fetchone():
            return error("Referee does not belong to this competition")

        # 2. Active session must exist (check BEFORE double-count so we return 422, not 429)
        session = db.execute(
            """SELECT id FROM swim_sessions
               WHERE competition_id=? AND team_id=? AND swimmer_id=? AND lane_number=? AND is_active=1""",
            (competition_id, team_id, swimmer_id, lane_number)
        ).fetchone()
        if not session:
            return error("No active swim session found for this swimmer/team/lane", 422)

        # 3. Double-count protection
        now = datetime.now(timezone.utc)
        timeout_s = int(comp["double_count_timeout"])
        if timeout_s > 0:
            last = db.execute(
                "SELECT timestamp FROM lap_counts WHERE competition_id=? AND team_id=? ORDER BY timestamp DESC LIMIT 1",
                (competition_id, team_id)
            ).fetchone()
            last_ts = parse_utc(dict(last)["timestamp"]) if last else None
            if last_ts:
                elapsed = (now - last_ts).total_seconds()
                if elapsed < timeout_s:
                    retry_after = int(timeout_s - elapsed) + 1
                    logger.warning("Double count blocked: team=%s elapsed=%.1fs timeout=%ds",
                                   team_id, elapsed, timeout_s)
                    return too_many_requests("Double count detected", retry_after)

        # 4. The server numbers the laps; a client's lapNumber may be stale.
        lap_number = 1 + db.execute(
            "SELECT COUNT(*) FROM lap_counts WHERE competition_id=? AND team_id=?",
            (competition_id, team_id)
        ).fetchone()[0]

        # 5. Insert lap and sync session counter atomically
        db.execute(
            "INSERT INTO lap_counts (id, competition_id, lane_number, team_id, swimmer_id, referee_id, lap_number, timestamp) VALUES (?,?,?,?,?,?,?,?)",
            (lap_id, competition_id, lane_number, team_id, swimmer_id, referee_id, lap_number,
             now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        )
        db.execute(
            "UPDATE swim_sessions SET lap_count=lap_count+1 WHERE competition_id=? AND team_id=? AND is_active=1",
            (competition_id, team_id)
        )
        row = db.execute("SELECT * FROM lap_counts WHERE id=?", (lap_id,)).fetchone()

    logger.info("Lap %d: team=%s swimmer=%s lane=%d", lap_number, team_id, swimmer_id, lane_number)
    return created(serialize_lap_count(dict(row)))
