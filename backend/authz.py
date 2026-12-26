"""
authz.py - Authentication & authorization layer.

The backend previously trusted any caller: login issued no token and no
endpoint checked identity, so anyone with the API URL could read personal
data, forge lap counts, or spam the email endpoints. This module adds:

  * server-side bearer sessions (issued on login, stored in the `sessions`
    table so they can be revoked on logout / password change),
  * a request-level identity loader (sets `g.user`),
  * a coarse gate that blocks anonymous access to everything except a small
    public allowlist (the live monitor's read endpoints + the public auth
    and FAQ endpoints),
  * fine-grained ownership helpers used inside handlers (organizer owns the
    competition; referee is assigned to it),
  * a rate limiter for the abuse-prone POST endpoints, stored in SQLite so the
    limits hold across all gunicorn workers.
"""

import ipaddress
import os
import re
import time
import secrets
import logging
from flask import g, request, jsonify

from database import get_db, hash_session_token

logger = logging.getLogger(__name__)

SESSION_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 days


# ── Session lifecycle ─────────────────────────────────────────────────────────

def create_session(user_id: str, role: str, verified_hash: str) -> str | None:
    """
    Issue and persist a new bearer token for a user.

    `verified_hash` is the stored password hash the caller has just checked.
    Hashing is slow, so the password may have been changed (and all sessions
    revoked) in the meantime; in that case no session is created and None is
    returned, or a login with the old password would survive the reset.
    """
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with get_db() as db:
        db.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        inserted = db.execute(
            """INSERT INTO sessions (token, user_id, role, created_at, expires_at)
               SELECT ?,?,?,?,? FROM users WHERE id = ? AND password = ? AND disabled = 0""",
            (hash_session_token(token), user_id, role, now, now + SESSION_TTL_SECONDS,
             user_id, verified_hash),
        ).rowcount
        db.commit()
    return token if inserted else None


def delete_session(token: str) -> None:
    if not token:
        return
    with get_db() as db:
        db.execute("DELETE FROM sessions WHERE token = ?", (hash_session_token(token),))
        db.commit()


def delete_sessions_for_user(user_id: str) -> None:
    """Revoke every session for a user."""
    if not user_id:
        return
    with get_db() as db:
        db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        db.commit()


def _bearer_token() -> str | None:
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header[7:].strip() or None
    return None


def load_identity() -> None:
    """before_request: resolve the bearer token into g.user (or None)."""
    g.user = None
    g.token = None
    token = _bearer_token()
    if not token:
        return
    with get_db() as db:
        row = db.execute(
            """SELECT s.user_id, u.role, s.expires_at, u.email, u.force_password_change
               FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token = ? AND u.disabled = 0""",
            (hash_session_token(token),),
        ).fetchone()
    if not row:
        return
    row = dict(row)
    if int(row["expires_at"]) < int(time.time()):
        delete_session(token)
        return
    g.user = {
        "id": row["user_id"], "role": row["role"], "email": row["email"],
        "must_change_password": bool(row["force_password_change"]) and row["role"] == "organizer",
    }
    g.token = token


def current_user() -> dict | None:
    return getattr(g, "user", None)


# ── Coarse anonymous gate ─────────────────────────────────────────────────────
# Public, unauthenticated surface: the live monitor reads competition metadata
# and the aggregate /stats endpoints; the auth + FAQ POSTs are public by design.
# The raw /teams, /swimmers and /lap-counts reads are members-only: the monitor
# uses the aggregates, and those tables describe individual (often underage)
# swimmers.
_PUBLIC_POST = {
    "/auth/login",
    "/auth/register",
    "/auth/forgot-password",
    "/faq/question",
}
_ALLOWED_BEFORE_PASSWORD_CHANGE = {
    "/auth/change-password",
    "/auth/logout",
    "/auth/users",
}
_PUBLIC_GET_RE = [
    re.compile(r) for r in (
        r"^/health$",
        r"^/api-docs$",
        r"^/competitions$",
        r"^/competitions/[^/]+$",
        r"^/competitions/[^/]+/(stats|team-stats|swimmer-stats)$",
    )
]


def is_public_request() -> bool:
    if request.method == "OPTIONS":
        return True
    # HEAD is a bodyless GET — used by the container healthcheck
    # (`wget --spider /health`) and by caches. Treat it like GET against the
    # public allowlist so the healthcheck isn't gated to a 401.
    if request.method in ("GET", "HEAD"):
        return any(rx.match(request.path) for rx in _PUBLIC_GET_RE)
    if request.method == "POST":
        return request.path in _PUBLIC_POST
    return False


def require_login_gate():
    """before_request: block anonymous callers outside the public allowlist."""
    if is_public_request():
        return None
    user = current_user()
    if user is None:
        return jsonify({"error": "Authentication required"}), 401
    # A temporary password only entitles its holder to choose a real one. The
    # frontend redirects to that page; enforce it here so it can't be skipped.
    if user["must_change_password"] and request.path not in _ALLOWED_BEFORE_PASSWORD_CHANGE:
        return jsonify({"error": "Password change required"}), 403
    return None


# ── Ownership / membership helpers (called inside handlers) ────────────────────

def _competition_owner(cid: str) -> str | None:
    with get_db() as db:
        row = db.execute("SELECT organizer_id FROM competitions WHERE id = ?", (cid,)).fetchone()
    return dict(row)["organizer_id"] if row else None


def is_owner(cid: str) -> bool:
    u = current_user()
    return bool(u and u["role"] == "organizer" and _competition_owner(cid) == u["id"])


def referee_record(cid: str) -> dict | None:
    """The referee row linking the current user to this competition, if any."""
    u = current_user()
    if not u or u["role"] != "referee":
        return None
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM referees WHERE competition_id = ? AND user_id = ?",
            (cid, u["id"]),
        ).fetchone()
    return dict(row) if row else None


def is_member(cid: str) -> bool:
    """Organizer who owns the competition, or a referee assigned to it."""
    return is_owner(cid) or referee_record(cid) is not None


def require_owner(cid: str):
    """Return a 401/403 response, or None when the caller owns the competition."""
    if current_user() is None:
        return jsonify({"error": "Authentication required"}), 401
    if not is_owner(cid):
        return jsonify({"error": "Forbidden"}), 403
    return None


def require_member(cid: str):
    if current_user() is None:
        return jsonify({"error": "Authentication required"}), 401
    if not is_member(cid):
        return jsonify({"error": "Forbidden"}), 403
    return None


# ── Rate limiting ─────────────────────────────────────────────────────────────

# path -> (max_calls, window_seconds), counted per client address
_RATE_LIMITS = {
    "/auth/login":           (30, 300),
    "/auth/register":        (5, 3600),
    "/auth/forgot-password": (5, 3600),
    "/auth/change-password": (10, 900),
    "/faq/question":         (5, 3600),
}

# Failed password attempts. The first rule stops guessing from one address. The
# second caps distributed guessing against a single account; it is set well
# above the first so that one client cannot lock somebody else's account.
_FAILED_LOGIN_PER_CLIENT = (10, 900)
_FAILED_LOGIN_PER_ACCOUNT = (100, 3600)

# Reset emails per mailbox, so the form can't be used to flood somebody.
_RESET_PER_ACCOUNT = (3, 3600)


def _trusted_proxy_count() -> int:
    """Number of reverse proxies we run in front of the app (nginx = 1)."""
    try:
        return max(0, int(os.environ.get("TRUSTED_PROXY_COUNT", "1")))
    except ValueError:
        return 1


def _client_ip() -> str:
    """
    Client address used for rate limiting.

    Each proxy APPENDS the peer it saw to X-Forwarded-For, so only the last
    TRUSTED_PROXY_COUNT entries were written by us; everything to their left is
    whatever the client sent. Taking the first entry let anyone reset their
    limit by inventing a new address per request.
    """
    addr = request.remote_addr or "unknown"
    proxies = _trusted_proxy_count()
    if proxies:
        hops = [h.strip() for h in ",".join(request.headers.getlist("X-Forwarded-For")).split(",") if h.strip()]
        if hops:
            addr = hops[-min(proxies, len(hops))]
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return request.remote_addr or "unknown"
    # One IPv6 customer controls a whole /64, so limit the network instead.
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


def _is_limited(db, key: str, max_calls: int, now: float) -> bool:
    return db.execute(
        "SELECT COUNT(*) FROM rate_limit_events WHERE key = ? AND expires_at > ?", (key, now),
    ).fetchone()[0] >= max_calls


def _record(db, key: str, window: float, now: float) -> int:
    db.execute("DELETE FROM rate_limit_events WHERE expires_at <= ?", (now,))
    return db.execute("INSERT INTO rate_limit_events (key, expires_at) VALUES (?, ?)", (key, now + window)).lastrowid


def _allow(key: str, max_calls: int, window: float) -> bool:
    now = time.time()
    with get_db() as db:
        # Plain read first: a client that is already blocked must not be able to
        # occupy the database write lock that lap counting needs.
        if _is_limited(db, key, max_calls, now):
            return False
        db.execute("BEGIN IMMEDIATE")
        if _is_limited(db, key, max_calls, now):
            return False
        _record(db, key, window, now)
    return True


def rate_limit_guard():
    """before_request: throttle abuse-prone POST endpoints per client IP."""
    if request.method != "POST":
        return None
    limit = _RATE_LIMITS.get(request.path)
    if not limit:
        return None
    if not _allow(f"{request.path}:{_client_ip()}", *limit):
        logger.warning("Rate limit hit: %s from %s", request.path, _client_ip())
        return too_many_attempts()
    return None


def too_many_attempts():
    return jsonify({"success": False, "error": "Too many requests. Please try again later."}), 429


def _client_key(account: str) -> str:
    # The address comes first: it cannot contain "|", so no login name can be
    # crafted to produce somebody else's key.
    return f"login-fail-client:{_client_ip()}|{account.lower()}"


def _account_key(account: str) -> str:
    return f"login-fail-account:{account.lower()}"


def allow_new_competition(user_id: str) -> bool:
    """Generous for real use; stops scripted mass creation."""
    return _allow(f"new-competition:{user_id}", 30, 3600)


def reserve_login_attempt(account: str) -> int | None:
    """
    Count a login attempt as failed BEFORE the (slow) password check, so that
    parallel requests can't all slip through while none has been recorded yet.

    Returns None when the caller has to be refused, otherwise a reservation to
    hand to login_succeeded().
    """
    now = time.time()
    rules = ((_client_key(account), _FAILED_LOGIN_PER_CLIENT), (_account_key(account), _FAILED_LOGIN_PER_ACCOUNT))

    def limited(db):
        return any(_is_limited(db, key, limit[0], now) for key, limit in rules)

    with get_db() as db:
        if limited(db):  # plain read first, see _allow()
            return None
        db.execute("BEGIN IMMEDIATE")
        if limited(db):
            return None
        for key, (_, window) in rules:
            reservation = _record(db, key, window, now)
    return reservation


def login_succeeded(account: str, reservation: int | None) -> None:
    """Undo the reservation and forgive this client's earlier typos."""
    with get_db() as db:
        db.execute("DELETE FROM rate_limit_events WHERE key = ? OR rowid = ?", (_client_key(account), reservation))


def allow_temp_password_attempt(account: str) -> bool:
    """
    Attempts with an emailed password while the normal limit is reached. Counted
    per client only: somebody who guesses wrong passwords for an account from
    many addresses must not be able to stop its owner from recovering it.
    """
    return _allow(f"login-temp:{_client_ip()}|{account.lower()}", 5, 900)


def forget_failed_logins(account: str) -> None:
    """For a password reset by the organizer: the new one must work right away."""
    account = account.lower()
    with get_db() as db:
        db.execute(
            """DELETE FROM rate_limit_events
               WHERE key = ? OR (key LIKE 'login-fail-client:%' AND substr(key, instr(key, '|') + 1) = ?)""",
            (_account_key(account), account),
        )


def allow_password_change(user_id: str) -> bool:
    """Guesses at the current password by whoever holds a session."""
    return _allow(f"change-password:{user_id}", 10, 900)


def allow_reset_email(account: str) -> bool:
    return _allow(f"reset-email:{account.lower()}", *_RESET_PER_ACCOUNT)
