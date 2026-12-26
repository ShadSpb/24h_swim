"""
competitions.py - Competition CRUD endpoints
GET    /competitions
GET    /competitions/<id>
POST   /competitions
PUT    /competitions/<id>
DELETE /competitions/<id>
"""

import logging
import re
from flask import Blueprint, request
from database import get_db
from utils import (
    new_uuid, ok, created, success, error, not_found,
    serialize_competition, generate_competition_slug, short_uuid_slug,
    ApiError, json_body, str_field, int_field, bool_field, timestamp_field,
)
import authz

ENDED_STATUSES = ("completed", "stopped")

# Everything except results_pdf. That column holds megabytes per event, so a
# SELECT * on the publicly polled list would load every stored PDF each time.
_COLUMNS = """id, slug, name, description, date, start_time, end_time, location,
    number_of_lanes, lane_length, double_count_timeout, organizer_id, status,
    auto_start, auto_finish, early_bird_hour, late_bird_hour, bird_window_minutes,
    actual_start_time, actual_end_time, created_at"""


def _allocate_short_slug(db, comp_id: str) -> str:
    """Pick a short-UUID slug guaranteed unique against current rows."""
    used = {
        r[0] for r in db.execute(
            "SELECT slug FROM competitions WHERE slug IS NOT NULL AND slug != '' AND id != ?",
            (comp_id,),
        ).fetchall()
    }
    candidate = short_uuid_slug(comp_id)
    for _ in range(16):
        if candidate not in used:
            return candidate
        candidate = short_uuid_slug(None)
    # Defensive fallback
    return f"comp-{candidate}"


def _reserve_slug(db, slug: str | None, comp_id: str) -> None:
    if slug:
        db.execute(
            """INSERT OR REPLACE INTO released_slugs (slug, competition_id, released_at)
               VALUES (?, ?, CAST(strftime('%s', 'now') AS INTEGER))""",
            (slug, comp_id),
        )


competitions_bp = Blueprint("competitions", __name__)
logger = logging.getLogger(__name__)

VALID_STATUSES = ("upcoming", "active", "paused", "completed", "stopped")


def _validate_bird_config(data, current=None):
    """Pull and validate earlyBirdHour / lateBirdHour / birdWindowMinutes.
    Returns (early, late, window_min) or raises ApiError."""
    current = current or {}
    return (
        int_field(data, "earlyBirdHour", 0, 23, current.get("early_bird_hour", 5)),
        int_field(data, "lateBirdHour", 0, 23, current.get("late_bird_hour", 0)),
        int_field(data, "birdWindowMinutes", 15, 240, current.get("bird_window_minutes", 60)),
    )


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_RE = re.compile(r"\d{2}:\d{2}(:\d{2}(\.\d+)?)?")
_PDF_DATA_URI_RE = re.compile(r"data:application/pdf;(?:filename=[\w.%-]+;)?base64,[A-Za-z0-9+/=]*")


def _pattern_field(data, key, pattern, hint, current="", required=True):
    value = str_field(data, key, 20, current=current, required=required)
    if value and value != current and not pattern.fullmatch(value):
        raise ApiError(f"{key} must be in {hint} format")
    return value


def _results_pdf(data):
    """The stored PDF is later opened by the browser, so accept nothing else."""
    value = data.get("resultsPdf")
    if value is None:
        return None
    if not isinstance(value, str) or not _PDF_DATA_URI_RE.fullmatch(value):
        raise ApiError("resultsPdf must be a base64 PDF data URI")
    return value


@competitions_bp.route("/competitions", methods=["GET"])
def list_competitions():
    organizer_id = request.args.get("organizerId")
    caller = authz.current_user()
    if organizer_id:
        # Only used by the organizer dashboard for its own competitions.
        if caller is None:
            return error("Authentication required", 401)
        if organizer_id != caller["id"]:
            return error("Forbidden", 403)
    with get_db() as db:
        if organizer_id:
            rows = db.execute(
                f"SELECT {_COLUMNS} FROM competitions WHERE organizer_id = ? ORDER BY date DESC, created_at DESC",
                (organizer_id,),
            ).fetchall()
        else:
            rows = db.execute(
                f"SELECT {_COLUMNS} FROM competitions ORDER BY date DESC, created_at DESC"
            ).fetchall()
    return ok([
        serialize_competition(dict(r), include_owner=bool(caller and r["organizer_id"] == caller["id"]))
        for r in rows
    ])


@competitions_bp.route("/competitions/<cid>", methods=["GET"])
def get_competition(cid):
    with get_db() as db:
        row = db.execute(
            f"SELECT {_COLUMNS} FROM competitions WHERE id = ? OR slug = ?", (cid, cid),
        ).fetchone()
        if not row:
            # A link shared before the event ended keeps leading to that event.
            row = db.execute(
                f"""SELECT {_COLUMNS} FROM competitions
                    WHERE id = (SELECT competition_id FROM released_slugs WHERE slug = ?)""", (cid,),
            ).fetchone()
    if not row:
        return not_found("Competition")
    return ok(serialize_competition(dict(row), include_owner=authz.is_owner(row["id"])))


@competitions_bp.route("/competitions/<cid>/results-pdf", methods=["GET"])
def get_competition_results_pdf(cid):
    """Return the stored results PDF (base64 data URI) for a completed
    competition. Kept out of the competition list/detail payloads because it is
    large; the owner fetches it here on demand."""
    guard = authz.require_owner(cid)
    if guard:
        return guard
    with get_db() as db:
        row = db.execute(
            "SELECT results_pdf FROM competitions WHERE id = ? OR slug = ?", (cid, cid),
        ).fetchone()
    if not row:
        return not_found("Competition")
    return ok({"resultsPdf": dict(row)["results_pdf"]})


@competitions_bp.route("/competitions/<cid>/anonymize", methods=["POST"])
def anonymize_competition(cid):
    """
    Irreversibly anonymize participants of a FINISHED competition.

    - Swimmer names are replaced with neutral labels ("Swimmer 1..N") that
      cannot be reversed to the original names.
    - Parent name / contact (personal data that could re-identify a swimmer)
      are cleared.
    - The stored results PDF is deleted: it lists every swimmer by name and
      date of birth. The UI builds a fresh one from the anonymized data.
    - Date of birth, team names, and all results (lap_counts) are preserved.

    Owner-only. Allowed only once the competition has ended.
    """
    guard = authz.require_owner(cid)
    if guard:
        return guard

    with get_db() as db:
        comp = db.execute("SELECT status FROM competitions WHERE id=?", (cid,)).fetchone()
        if not comp:
            return not_found("Competition")
        if dict(comp)["status"] not in ENDED_STATUSES:
            return error("Anonymization is only allowed for finished competitions")

        # Deterministic order so the labels are stable, but the mapping to the
        # original names is not recoverable from the anonymized data.
        rows = db.execute(
            "SELECT id FROM swimmers WHERE competition_id=? ORDER BY created_at, id",
            (cid,),
        ).fetchall()
        for idx, r in enumerate(rows, start=1):
            db.execute(
                "UPDATE swimmers SET name=?, parent_name=NULL, parent_contact=NULL WHERE id=?",
                (f"Swimmer {idx}", dict(r)["id"]),
            )
        db.execute("UPDATE competitions SET results_pdf=NULL WHERE id=?", (cid,))
        db.commit()

    logger.info("Anonymized %d swimmers for competition %s", len(rows), cid)
    return ok({"anonymized": len(rows)})


@competitions_bp.route("/competitions", methods=["POST"])
def create_competition():
    data = json_body()

    required = ["name", "date", "location", "startTime", "numberOfLanes"]
    missing  = [f for f in required if not data.get(f)]
    if missing:
        return error(f"Missing required fields: {', '.join(missing)}")

    # The owner is the authenticated organizer — never trust a client-supplied
    # organizerId (that would let one organizer create competitions as another).
    caller = authz.current_user()
    if not caller or caller["role"] != "organizer":
        return error("Only organizers can create competitions", 403)
    organizer_id = caller["id"]

    if not authz.allow_new_competition(organizer_id):
        return error("Too many competitions created. Please try again later.", 429)

    early_h, late_h, window_m = _validate_bird_config(data)
    values = (
        str_field(data, "name", 200, required=True),
        str_field(data, "description", 5000),
        _pattern_field(data, "date", _DATE_RE, "YYYY-MM-DD"),
        _pattern_field(data, "startTime", _TIME_RE, "HH:MM"),
        _pattern_field(data, "endTime", _TIME_RE, "HH:MM", required=False),
        str_field(data, "location", 300, required=True),
        int_field(data, "numberOfLanes", 1, 100, 1),
        int_field(data, "laneLength", 1, 10_000, 25),
        int_field(data, "doubleCountTimeout", 0, 3600, 15),
    )

    cid = new_uuid()
    with get_db() as db:
        # Take the write lock before picking a slug, or two simultaneous
        # requests could pick the same one.
        db.execute("BEGIN IMMEDIATE")
        slug = generate_competition_slug(db, comp_id=cid)
        db.execute(
            """INSERT INTO competitions
               (id, slug, name, description, date, start_time, end_time, location,
                number_of_lanes, lane_length, double_count_timeout,
                organizer_id, status,
                early_bird_hour, late_bird_hour, bird_window_minutes)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                slug,
                *values,
                organizer_id,
                "upcoming",
                early_h,
                late_h,
                window_m,
            ),
        )
        db.commit()
        row = db.execute(f"SELECT {_COLUMNS} FROM competitions WHERE id = ?", (cid,)).fetchone()

    logger.info("Competition created: %s", cid)
    return created(serialize_competition(dict(row)))


@competitions_bp.route("/competitions/<cid>", methods=["PUT"])
def update_competition(cid):
    with get_db() as db:
        existing = db.execute(
            f"SELECT {_COLUMNS} FROM competitions WHERE id = ?", (cid,)
        ).fetchone()
    if not existing:
        return not_found("Competition")

    guard = authz.require_owner(cid)
    if guard:
        return guard

    data = json_body()
    ex   = dict(existing)

    # Status transition validation
    new_status = data.get("status", ex["status"])
    if new_status not in VALID_STATUSES:
        return error(f"Invalid status. Must be one of: {', '.join(VALID_STATUSES)}")

    early_h, late_h, window_m = _validate_bird_config(data, current=ex)
    # Validate everything before the first write below.
    details = (
        str_field(data, "description", 5000, current=ex.get("description", "")),
        _pattern_field(data, "date", _DATE_RE, "YYYY-MM-DD", current=ex["date"]),
        _pattern_field(data, "startTime", _TIME_RE, "HH:MM", current=ex["start_time"]),
        _pattern_field(data, "endTime", _TIME_RE, "HH:MM", current=ex.get("end_time", ""), required=False),
        str_field(data, "location", 300, current=ex["location"], required=True),
        int_field(data, "numberOfLanes", 1, 100, 1, current=ex["number_of_lanes"]),
        int_field(data, "laneLength", 1, 10_000, 25, current=ex.get("lane_length", 25)),
        int_field(data, "doubleCountTimeout", 0, 3600, 15, current=ex["double_count_timeout"]),
    )
    name = str_field(data, "name", 200, current=ex["name"], required=True)
    auto_start = bool_field(data, "autoStart", bool(ex.get("auto_start", 0)))
    auto_finish = bool_field(data, "autoFinish", bool(ex.get("auto_finish", 0)))
    actual_start = timestamp_field(data, "actualStartTime", ex.get("actual_start_time"))
    actual_end = timestamp_field(data, "actualEndTime", ex.get("actual_end_time"))
    results_pdf = _results_pdf(data)

    # Release the famous-surname slug when the competition ends so the name
    # is available for the next competition. The ended competition keeps a
    # stable, accessible link via a short UUID slug.
    prev_status = ex["status"]
    current_slug = ex.get("slug") or ""
    transitioning_to_ended = (
        new_status in ENDED_STATUSES and prev_status not in ENDED_STATUSES
    )
    if transitioning_to_ended:
        with get_db() as db:
            new_slug = _allocate_short_slug(db, cid)
        if current_slug != new_slug:
            logger.info("Releasing slug %s -> %s on status=%s", current_slug, new_slug, new_status)
            current_slug = new_slug

    with get_db() as db:
        db.execute(
            """UPDATE competitions SET
               name                = ?,
               slug                = ?,
               description         = ?,
               date                = ?,
               start_time          = ?,
               end_time            = ?,
               location            = ?,
               number_of_lanes     = ?,
               lane_length         = ?,
               double_count_timeout = ?,
               status              = ?,
               auto_start          = ?,
               auto_finish         = ?,
               early_bird_hour     = ?,
               late_bird_hour      = ?,
               bird_window_minutes = ?,
               actual_start_time   = ?,
               actual_end_time     = ?
               WHERE id = ?""",
            (
                name,
                current_slug,
                *details,
                new_status,
                int(auto_start),
                int(auto_finish),
                early_h,
                late_h,
                window_m,
                actual_start,
                actual_end,
                cid,
            ),
        )
        if "resultsPdf" in data:
            db.execute("UPDATE competitions SET results_pdf = ? WHERE id = ?", (results_pdf, cid))
        if current_slug != (ex.get("slug") or ""):
            _reserve_slug(db, ex.get("slug"), cid)
        db.commit()
        row = db.execute(f"SELECT {_COLUMNS} FROM competitions WHERE id = ?", (cid,)).fetchone()

    logger.info("Competition updated: %s status=%s", cid, new_status)
    return ok(serialize_competition(dict(row)))


@competitions_bp.route("/competitions/<cid>", methods=["DELETE"])
def delete_competition(cid):
    with get_db() as db:
        existing = db.execute(
            "SELECT id, slug, status, actual_start_time FROM competitions WHERE id = ?", (cid,)
        ).fetchone()
    if not existing:
        return not_found("Competition")

    guard = authz.require_owner(cid)
    if guard:
        return guard

    # Count before cascade delete (for response)
    with get_db() as db:
        teams_count    = db.execute("SELECT COUNT(*) FROM teams WHERE competition_id = ?", (cid,)).fetchone()[0]
        swimmers_count = db.execute("SELECT COUNT(*) FROM swimmers WHERE competition_id = ?", (cid,)).fetchone()[0]
        refs_count     = db.execute("SELECT COUNT(*) FROM referees WHERE competition_id = ?", (cid,)).fetchone()[0]
        laps_count     = db.execute("SELECT COUNT(*) FROM lap_counts WHERE competition_id = ?", (cid,)).fetchone()[0]
        sess_count     = db.execute("SELECT COUNT(*) FROM swim_sessions WHERE competition_id = ?", (cid,)).fetchone()[0]

        ref_user_ids = [
            r[0] for r in db.execute(
                "SELECT user_id FROM referees WHERE competition_id = ?", (cid,)
            ).fetchall()
        ]
        # Delete in FK dependency order
        db.execute("DELETE FROM lap_counts WHERE competition_id = ?", (cid,))
        db.execute("DELETE FROM swim_sessions WHERE competition_id = ?", (cid,))
        db.execute("DELETE FROM referees WHERE competition_id = ?", (cid,))
        for uid in ref_user_ids:
            db.execute("DELETE FROM users WHERE id = ? AND role = 'referee'", (uid,))
        db.execute("DELETE FROM swimmers WHERE competition_id = ?", (cid,))
        db.execute("DELETE FROM teams WHERE competition_id = ?", (cid,))
        db.execute("DELETE FROM competitions WHERE id = ?", (cid,))
        # Test events that never ran give their name back at once; otherwise
        # creating and deleting them would use up all names.
        if existing["status"] != "upcoming" or existing["actual_start_time"]:
            _reserve_slug(db, existing["slug"], cid)
        db.commit()
    logger.info("Competition deleted: %s", cid)
    return success({
        "deleted": {
            "teams":        teams_count,
            "swimmers":     swimmers_count,
            "referees":     refs_count,
            "lapCounts":    laps_count,
            "swimSessions": sess_count,
        }
    })
