"""
utils.py - Shared utilities: response helpers, password generation, validation, serialisation
"""

import uuid
import hmac
import random
import re
import secrets
import logging
import hashlib
from datetime import date, datetime, timezone
from flask import jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

logger = logging.getLogger(__name__)
PASSWORD_HASH_METHOD = "pbkdf2:sha256:600000"
SECURE_HASH_PREFIXES = ("pbkdf2:", "scrypt:", "argon2:")
SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}$", re.IGNORECASE)

# ── Human-friendly password word lists ────────────────────────────────────────
ADJECTIVES = [
    "Swift", "Bold", "Calm", "Bright", "Keen", "Wise", "Quick", "Sharp",
    "Clear", "Fair", "Deep", "Cool", "Pure", "Fine", "Agile", "Brave",
    "Crisp", "Firm", "Free", "Grand", "High", "Kind", "Loud", "Mild",
    "Nice", "Open", "Proud", "Real", "Safe", "True", "Vast", "Warm",
]
NOUNS = [
    "Dolphin", "Wave", "Tide", "Stream", "Current", "Reef", "Shore",
    "Splash", "Foam", "Ripple", "Surge", "Flow", "Drift", "Glide",
    "Diver", "Swimmer", "Coach", "Whistle", "Lane", "Pool", "Cap",
    "Sprint", "Stroke", "Kick", "Lap", "Turn", "Anchor", "Relay",
]


def generate_human_password() -> str:
    """
    Generate a human-friendly password like 'SwiftDolphin-BraveReef-4821'.

    Uses the OS CSPRNG (`secrets`), never `random`: Mersenne Twister output is
    predictable. Two word pairs plus four digits give ~7 billion combinations,
    which together with the login throttle makes online guessing impractical.
    """
    def pair() -> str:
        return secrets.choice(ADJECTIVES) + secrets.choice(NOUNS)
    return f"{pair()}-{pair()}-{secrets.randbelow(9000) + 1000}"


def generate_referee_user_id() -> str:
    """Generate a referee login ID like 'ref_73821'."""
    return f"ref_{secrets.randbelow(90000) + 10000}"


def new_uuid() -> str:
    return str(uuid.uuid4())


# Famous German surnames used as human-friendly competition slugs.
# Scientists, composers, writers, philosophers, artists, athletes — no
# politicians (per organizer preference). Stored lowercase ASCII.
FAMOUS_GERMAN_SURNAMES = (
    # Scientists & inventors
    "einstein", "planck", "heisenberg", "kepler", "hertz", "roentgen",
    "bunsen", "diesel", "benz", "daimler", "zeppelin", "liebig", "hahn",
    "helmholtz", "koch", "virchow", "ohm", "fahrenheit", "gauss", "riemann",
    "hilbert", "weierstrass", "born",
    # Composers
    "bach", "beethoven", "brahms", "wagner", "schumann", "mendelssohn",
    "handel", "hindemith", "orff", "weber", "telemann",
    # Writers
    "goethe", "schiller", "mann", "hesse", "brecht", "grimm", "heine",
    "fontane", "lessing", "boll", "grass", "kleist", "remarque",
    # Philosophers
    "kant", "hegel", "nietzsche", "schopenhauer", "leibniz", "husserl",
    "heidegger", "fichte", "frege",
    # Artists
    "durer", "holbein", "friedrich", "beuys", "richter", "kollwitz",
    "kirchner",
    # Athletes
    "beckenbauer", "becker", "schumacher", "witt", "graf", "klopp",
    "neuer", "mueller", "klinsmann",
)


def short_uuid_slug(comp_id: str | None = None) -> str:
    """
    Compact UUID-derived slug used as plan B (pool exhausted) and as the
    post-completion identifier once a name slug is released. Prefers the
    first 8 hex chars of the competition's own id when available, falling
    back to a fresh random 8-hex string."""
    if comp_id:
        compact = comp_id.replace("-", "")[:8]
        if compact:
            return compact
    return uuid.uuid4().hex[:8]


# How long a surname slug stays reserved after its event ended or was deleted.
SLUG_QUARANTINE_DAYS = 90


def generate_competition_slug(db, comp_id: str | None = None) -> str:
    """
    Pick an unused famous-German surname for a new competition.
    Plan B (whole pool already in use): short UUID slug — never a
    surname with a numeric suffix.
    """
    used = {
        row[0] for row in db.execute(
            "SELECT slug FROM competitions WHERE slug IS NOT NULL AND slug != ''"
        ).fetchall()
    }
    db.execute(
        "DELETE FROM released_slugs WHERE released_at < CAST(strftime('%s', 'now') AS INTEGER) - ?",
        (SLUG_QUARANTINE_DAYS * 86400,),
    )
    used |= {row[0] for row in db.execute("SELECT slug FROM released_slugs").fetchall()}
    available = [s for s in FAMOUS_GERMAN_SURNAMES if s not in used]
    if available:
        return random.choice(available)
    # Plan B — short UUID slug, retried until unique
    for _ in range(8):
        candidate = short_uuid_slug(comp_id)
        if candidate not in used:
            return candidate
        comp_id = None  # force a fresh random one on retry
    # Defensive last-resort full-UUID; effectively never reached
    return uuid.uuid4().hex[:12]


def sha256_hex(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def is_secure_password_hash(value: str) -> bool:
    if not isinstance(value, str):
        return False
    return value.startswith(SECURE_HASH_PREFIXES) and "$" in value


def hash_password(password: str) -> str:
    if not password:
        raise ValueError("password is required")
    return generate_password_hash(password, method=PASSWORD_HASH_METHOD)


def verify_password(password: str, stored_password: str) -> tuple[bool, bool]:
    """
    Verify a password and indicate whether stored credentials should be upgraded.

    Returns: (is_valid, needs_upgrade)
    """
    if not password or not stored_password:
        return False, False

    # Legacy accounts were migrated by hashing their stored SHA-256 digest
    # (see database._migrate_legacy_user_passwords). For those rows the digest
    # itself would verify as if it were the password, so anyone holding an old
    # DB dump could log in without cracking anything. Never accept a digest.
    if SHA256_HEX_RE.fullmatch(password):
        return False, False

    if is_secure_password_hash(stored_password):
        if check_password_hash(stored_password, password):
            return True, False
        # Compatibility for legacy SHA-256 credentials that may have been
        # re-hashed during migration.
        if check_password_hash(stored_password, sha256_hex(password)):
            return True, True
        return False, False

    if hmac.compare_digest(stored_password.encode(), password.encode()):
        return True, True

    if SHA256_HEX_RE.fullmatch(stored_password) and hmac.compare_digest(
        sha256_hex(password), stored_password.lower()
    ):
        return True, True

    return False, False


# ── HTTP response helpers ──────────────────────────────────────────────────────

def ok(data, status: int = 200):
    return jsonify({"data": data}), status


def created(data: dict):
    return jsonify({"data": data}), 201


def success(extra: dict | None = None):
    body = {"success": True}
    if extra:
        body.update(extra)
    return jsonify(body), 200


def error(message: str, status: int = 400):
    return jsonify({"error": message}), status


def not_found(resource: str = "Resource"):
    return jsonify({"error": f"{resource} not found"}), 404


def conflict(message: str):
    return jsonify({"error": message}), 409


def too_many_requests(message: str, retry_after: int):
    resp = jsonify({"error": message, "retryAfter": retry_after})
    resp.status_code = 429
    resp.headers["Retry-After"] = str(retry_after)
    return resp


# ── Validation ─────────────────────────────────────────────────────────────────

MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 200

_EMAIL_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
    r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
)


def is_valid_email(email: str) -> bool:
    """Exactly one plain address: no whitespace/CRLF, display name or list."""
    return isinstance(email, str) and len(email) <= 254 and bool(_EMAIL_RE.fullmatch(email))


def mask_email(email: str) -> str:
    """Shorten an address for logs ('al***@example.org') - logs are not a PII store."""
    local, _, domain = str(email or "").partition("@")
    return f"{local[:2]}***@{domain}" if domain else f"{local[:4]}***"


def password_problem(password: str) -> str | None:
    """Return why a user-chosen password is unacceptable, or None when it is fine."""
    if len(password) < MIN_PASSWORD_LEN:
        return f"Password must be at least {MIN_PASSWORD_LEN} characters"
    if len(password) > MAX_PASSWORD_LEN:
        return f"Password must be at most {MAX_PASSWORD_LEN} characters"
    if SHA256_HEX_RE.fullmatch(password):
        return "Password must not be a 64-character hex string"
    return None


# ── Request body parsing ──────────────────────────────────────────────────────
# Handlers used to feed raw JSON values straight into int() and SQLite, so a
# list, object or huge number produced a 500. These helpers turn any malformed
# value into a 400 and bound its size. Passing `current` (the stored value)
# keeps an unchanged legacy value valid, so old rows stay editable.

class ApiError(Exception):
    """Raised by the helpers below; app.py renders it as a JSON error."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
_LOGO_RE = re.compile(r"data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+")
_MISSING = object()


def json_body() -> dict:
    data = request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ApiError("Request body must be a JSON object")
    return data


def str_field(data: dict, key: str, max_len: int = 200, current=_MISSING, required: bool = False):
    """Read a trimmed string. Absent/null -> `current` if given, otherwise ''."""
    value = data.get(key)
    if value is None:
        value = "" if current is _MISSING else current
    elif current is not _MISSING and value == current:
        return current
    elif not isinstance(value, str):
        raise ApiError(f"{key} must be a string")
    else:
        value = value.strip()
        if len(value) > max_len:
            raise ApiError(f"{key} must be at most {max_len} characters")
        if _CONTROL_CHARS_RE.search(value):
            raise ApiError(f"{key} contains invalid characters")
    if required and not value:
        raise ApiError(f"{key} is required")
    return value


def int_field(data: dict, key: str, low: int, high: int, default: int, current=_MISSING) -> int:
    """Read a bounded integer. Absent/null/'' -> `current` if given, else `default`."""
    value = data.get(key)
    if value is None or value == "":
        return default if current is _MISSING else current
    if current is not _MISSING and value == current:
        return current
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ApiError(f"{key} must be a whole number") from None
    if not low <= number <= high:
        raise ApiError(f"{key} must be between {low} and {high}")
    return number


def bool_field(data: dict, key: str, default: bool) -> bool:
    value = data.get(key)
    if value is None:
        return default
    if value not in (True, False):  # also accepts 0 / 1
        raise ApiError(f"{key} must be true or false")
    return bool(value)


def timestamp_field(data: dict, key: str, current=None) -> str | None:
    """Read an ISO-8601 timestamp; the stored form always carries an offset."""
    if key not in data:
        return current
    value = data[key]
    if value is None or value == "" or value == current:
        return value or None
    if not isinstance(value, str) or parse_utc(value) is None:
        raise ApiError(f"{key} must be an ISO-8601 timestamp")
    if datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
        return value + "Z"
    return value


def color_field(data: dict, key: str, current=_MISSING) -> str:
    value = str_field(data, key, 9, current=current, required=True)
    if value != current and not _COLOR_RE.fullmatch(value):
        raise ApiError(f"{key} must be a hex colour such as #3b82f6")
    return value


def logo_field(data: dict, key: str, current=None) -> str | None:
    """Embedded raster images only: a remote URL would let a team logo track
    viewers, and SVG can carry script."""
    if key not in data:
        return current
    value = data[key]
    if value is None or value == "" or value == current:
        return value or None
    if not isinstance(value, str) or len(value) > 500_000 or not _LOGO_RE.fullmatch(value):
        raise ApiError(f"{key} must be a PNG, JPEG, GIF or WebP data URI")
    return value


def parse_utc(ts: str) -> datetime | None:
    """Parse a stored timestamp. Values without an offset are UTC (SQLite's
    datetime('now')); leaving them naive would crash aware/naive arithmetic."""
    if not ts:
        return None
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_valid_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, AttributeError):
        return False


# ── Serialisers: snake_case DB rows → camelCase JSON ──────────────────────────

def serialize_competition(row: dict, include_results_pdf: bool = False,
                          include_owner: bool = True) -> dict:
    # The results PDF is a large base64 blob (hundreds of KB). It is NOT included
    # by default so list/detail reads (which the live monitor polls) stay small;
    # fetch it explicitly via GET /competitions/<id>/results-pdf when needed.
    result = {
        "id":                 row["id"],
        "slug":               row.get("slug") or row["id"],
        "name":               row["name"],
        "description":        row.get("description", ""),
        "date":               row["date"],
        "startTime":          row["start_time"],
        "endTime":            row.get("end_time", ""),
        "location":           row["location"],
        "numberOfLanes":      row["number_of_lanes"],
        "laneLength":         row.get("lane_length", 25),
        "doubleCountTimeout": row["double_count_timeout"],
        "organizerId":        row["organizer_id"],
        "status":             row["status"],
        "autoStart":          bool(row.get("auto_start", 0)),
        "autoFinish":         bool(row.get("auto_finish", 0)),
        "earlyBirdHour":      int(row.get("early_bird_hour", 5) or 0),
        "lateBirdHour":       int(row.get("late_bird_hour", 0) or 0),
        "birdWindowMinutes":  int(row.get("bird_window_minutes", 60) or 60),
        "actualStartTime":    row.get("actual_start_time"),
        "actualEndTime":      row.get("actual_end_time"),
        "createdAt":          row["created_at"],
    }
    # The organizer's account id is internal; public callers don't get it.
    if not include_owner:
        del result["organizerId"]
    if include_results_pdf:
        result["resultsPdf"] = row.get("results_pdf")
    return result


def serialize_team(row: dict) -> dict:
    return {
        "id":            row["id"],
        "name":          row["name"],
        "color":         row["color"],
        "logo":          row.get("logo"),
        "competitionId": row["competition_id"],
        "assignedLane":  row["assigned_lane"],
        "createdAt":     row["created_at"],
    }


def is_under_12_from_dob(dob) -> bool:
    """Return True if the ISO `YYYY-MM-DD` DOB makes the swimmer under 12 today.
    NULL / unknown DOB is treated as not under 12 (rules only apply when DOB known)."""
    if not dob:
        return False
    try:
        born = date.fromisoformat(str(dob))
    except (ValueError, TypeError):
        return False
    today = date.today()
    years = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return years < 12


def serialize_swimmer(row: dict, include_pii: bool = True) -> dict:
    """Serialize a swimmer.

    With include_pii=False the date of birth and parent contact details are
    omitted — used for callers (e.g. referees) who need the roster but not the
    personal data of minors / their parents.
    """
    dob = row.get("date_of_birth")
    result = {
        "id":            row["id"],
        "name":          row["name"],
        "teamId":        row["team_id"],
        "competitionId": row["competition_id"],
        "isUnder12":     is_under_12_from_dob(dob),
        "createdAt":     row["created_at"],
    }
    if include_pii:
        result.update({
            "dateOfBirth":   dob,
            "parentName":    row.get("parent_name"),
            "parentContact": row.get("parent_contact"),
            "parentPresent": bool(row.get("parent_present", 0)),
        })
    return result


def serialize_referee(row: dict) -> dict:
    return {
        "id":            row["id"],
        "userId":        row["unique_id"],
        "uniqueId":      row["unique_id"],
        "competitionId": row["competition_id"],
        "email":         row.get("email") or row.get("user_email"),
        "createdAt":     row["created_at"],
    }


def serialize_session(row: dict) -> dict:
    return {
        "id":            row["id"],
        "competitionId": row["competition_id"],
        "swimmerId":     row["swimmer_id"],
        "teamId":        row["team_id"],
        "laneNumber":    row["lane_number"],
        "startTime":     row["start_time"],
        "endTime":       row.get("end_time"),
        "lapCount":      row["lap_count"],
        "isActive":      bool(row["is_active"]),
    }


def serialize_lap_count(row: dict) -> dict:
    return {
        "id":            row["id"],
        "competitionId": row["competition_id"],
        "laneNumber":    row["lane_number"],
        "teamId":        row["team_id"],
        "swimmerId":     row["swimmer_id"],
        "refereeId":     row["referee_id"],
        "lapNumber":     row["lap_number"],
        "timestamp":     row["timestamp"],
    }


def serialize_user(row: dict) -> dict:
    return {
        "id":        row["id"],
        "email":     row["email"],
        "name":      row["name"],
        "role":      row["role"],
        "forcePasswordChange": bool(row.get("force_password_change", 0)),
        "createdAt": row["created_at"],
    }
