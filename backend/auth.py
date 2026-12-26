"""
auth.py - Authentication endpoints
POST /auth/login
POST /auth/register
POST /auth/logout
POST /auth/forgot-password   (public: email -> reset + Mailgun delivery)
POST /auth/change-password   (authenticated self-service for organizers)
GET  /auth/users
"""

import logging
import threading
import time
from flask import Blueprint, jsonify, g
from werkzeug.security import check_password_hash
from database import get_db, hash_session_token
from utils import (
    new_uuid, is_valid_email, mask_email, serialize_user,
    json_body, str_field, password_problem, MAX_PASSWORD_LEN,
    generate_human_password, hash_password, verify_password,
)
import email_service
import authz

auth_bp = Blueprint("auth", __name__)
logger  = logging.getLogger(__name__)

TEMP_PASSWORD_TTL_SECONDS = 60 * 60

# Verified against when the account does not exist, so that the response time
# doesn't reveal which logins are real.
_DUMMY_HASH = hash_password(generate_human_password())

# Case-insensitive, preferring an exact match for old accounts that differ only
# in case.
_USER_BY_EMAIL = """SELECT * FROM users WHERE email = ? COLLATE NOCASE AND disabled = 0
                    ORDER BY email = ? DESC LIMIT 1"""


def _password_field(data: dict, key: str) -> str:
    # The frontend and the original API both trim passwords; keep doing so or
    # existing credentials would stop matching.
    return str_field(data, key, max(MAX_PASSWORD_LEN, 1024))


@auth_bp.route("/auth/login", methods=["POST"])
def login():
    """Authenticate a user and transparently upgrade legacy password storage."""
    data = json_body()

    email    = str_field(data, "email", 254)
    password = _password_field(data, "password")

    if not email or not password:
        return jsonify({"success": False, "error": "Email and password are required"}), 400

    reservation = authz.reserve_login_attempt(email)
    throttled = reservation is None
    if throttled and not authz.allow_temp_password_attempt(email):
        logger.warning("Login throttled for %s", mask_email(email))
        return authz.too_many_attempts()

    with get_db() as db:
        row = db.execute(_USER_BY_EMAIL, (email, email)).fetchone()

    user = dict(row) if row else None
    is_valid = needs_upgrade = False
    if not throttled:
        is_valid, needs_upgrade = verify_password(password, user["password"] if user else _DUMMY_HASH)
        if user and _is_expired(user):
            is_valid = False
    used_temp = bool(user) and not is_valid and _matches_temp_password(user, password)

    if not user or not (is_valid or used_temp):
        if throttled:
            return authz.too_many_attempts()
        return jsonify({"success": False, "error": "Invalid credentials"}), 401

    # Every write below is conditional on the hash that was just verified, so a
    # password change that happened meanwhile always wins (see create_session).
    verified_hash = user["password"]
    if used_temp:
        verified_hash = user["temp_password"]
        _promote_temp_password(user["id"], verified_hash)
        user["force_password_change"] = 1
    elif needs_upgrade:
        verified_hash = hash_password(password)
        with get_db() as db:
            db.execute("UPDATE users SET password = ? WHERE id = ? AND password = ?",
                       (verified_hash, user["id"], user["password"]))
            db.commit()

    session_token = authz.create_session(user["id"], user["role"], verified_hash)
    if session_token is None:
        return jsonify({"success": False, "error": "Invalid credentials"}), 401
    authz.login_succeeded(email, reservation)

    logger.info("User %s logged in", user["id"])
    return jsonify({
        "success":      True,
        "user":         serialize_user(user),
        "role":         user["role"],
        "sessionToken": session_token,
    }), 200


def _is_expired(user: dict) -> bool:
    """An emailed password that was used but never replaced stops working too."""
    expires_at = user.get("password_expires_at")
    return bool(expires_at) and expires_at <= time.time()


def _matches_temp_password(user: dict, password: str) -> bool:
    return bool(
        user.get("temp_password")
        and (user.get("temp_password_expires_at") or 0) > time.time()
        and check_password_hash(user["temp_password"], password)
    )


def _promote_temp_password(user_id: str, temp_hash: str) -> None:
    """The emailed password was used, which proves control of the mailbox: only
    now replace the old password and end the sessions opened with it."""
    with get_db() as db:
        promoted = db.execute(
            """UPDATE users SET password = temp_password, temp_password = NULL,
                                password_expires_at = temp_password_expires_at,
                                temp_password_expires_at = NULL, force_password_change = 1
               WHERE id = ? AND temp_password = ?""",
            (user_id, temp_hash),
        ).rowcount
        if promoted:
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        db.commit()
    logger.info("Temporary password used by user %s", user_id)


@auth_bp.route("/auth/register", methods=["POST"])
def register():
    """Register a new organizer account."""
    data = json_body()

    email    = str_field(data, "email", 254).lower()
    password = _password_field(data, "password")
    name     = str_field(data, "name", 100)
    role     = data.get("role", "organizer")
    lang     = str_field(data, "language", 10).lower()

    if not email or not password or not name:
        return jsonify({"success": False, "error": "email, password and name are required"}), 400

    if not is_valid_email(email):
        return jsonify({"success": False, "error": "Invalid email address"}), 400

    if role not in ("organizer",):
        # Only organizers self-register; referees are created by organizers
        return jsonify({"success": False, "error": "Self-registration is only available for organizers"}), 400

    problem = password_problem(password)
    if problem:
        return jsonify({"success": False, "error": problem}), 400

    # New addresses are stored lowercase (UNIQUE covers those); this also
    # catches older mixed-case rows.
    with get_db() as db:
        if db.execute("SELECT 1 FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone():
            return jsonify({"success": False, "error": "Email already exists"}), 400

    user_id = new_uuid()
    password_hash = hash_password(password)
    try:
        with get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, name, password, role) VALUES (?,?,?,?,?)",
                (user_id, email, name, password_hash, role),
            )
            db.commit()
    except Exception as e:
        if "UNIQUE" in str(e):
            return jsonify({"success": False, "error": "Email already exists"}), 400
        logger.exception("Registration error")
        return jsonify({"success": False, "error": "Internal server error"}), 500

    with get_db() as db:
        user = dict(db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())

    session_token = authz.create_session(user["id"], user["role"], password_hash)

    logger.info("New organizer registered: %s", user["id"])

    # Best-effort welcome email. Registration must never fail because of
    # delivery problems — log the issue and continue.
    if email_service.is_configured():
        try:
            subject, text, html = email_service.render_welcome_email(
                user["email"], user.get("name"), lang=lang or "de",
            )
            ok, err = email_service.send_email(user["email"], subject, text, html)
            if not ok:
                logger.warning("Welcome email not delivered to user %s: %s", user["id"], err)
        except Exception:
            logger.exception("Welcome email failed for user %s", user["id"])

    return jsonify({"success": True, "user": serialize_user(user), "sessionToken": session_token}), 201


@auth_bp.route("/auth/logout", methods=["POST"])
def logout():
    """Revoke the caller's current session token."""
    authz.delete_session(getattr(g, "token", None))
    return jsonify({"success": True}), 200


@auth_bp.route("/auth/users", methods=["GET"])
def list_users():
    """
    Return the authenticated caller's own user record only.

    This used to return every user (emails included) with no auth, which
    leaked the full account list. Email-existence checks for the public
    forgot-password flow are handled server-side by /auth/forgot-password,
    so no caller needs the full list.
    """
    user = authz.current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    with get_db() as db:
        row = db.execute(
            "SELECT id, email, name, role, created_at, force_password_change FROM users WHERE id = ? AND disabled = 0",
            (user["id"],),
        ).fetchone()
    return jsonify([serialize_user(dict(row))] if row else []), 200


# ── Self-service flows ────────────────────────────────────────────────────────

def _run_in_background(func, *args) -> None:
    """Run `func` after responding (replaced by a direct call in tests)."""
    threading.Thread(target=func, args=args, daemon=True).start()


@auth_bp.route("/auth/forgot-password", methods=["POST"])
def forgot_password():
    """
    Public password-reset request.

    Body: { "email": "..." }

    Always returns the same 200 response, and does the slow work afterwards, so
    neither the body nor the timing reveals which addresses have accounts.

    Anyone can request a reset for any address, so this must not change
    anything for the account owner: the emailed password is stored NEXT TO the
    current one and expires after an hour. The current password and all sessions
    stay valid until the emailed password is actually used to log in.

    Referees never receive reset emails — they are managed by the
    organizer and have no contact address on file.
    """
    email = str_field(json_body(), "email", 254)
    if is_valid_email(email) and authz.allow_reset_email(email):
        _run_in_background(_send_temp_password, email)
    return jsonify({"success": True}), 200


def _send_temp_password(email: str) -> None:
    try:
        with get_db() as db:
            row = db.execute(_USER_BY_EMAIL, (email, email)).fetchone()
        user = dict(row) if row else None
        if not user or user["role"] != "organizer":
            logger.info("Forgot-password for unknown/non-organizer address")
            return

        if not email_service.is_configured():
            logger.error("Forgot-password requested but Mailgun is not configured; ignoring")
            return

        new_pw = generate_human_password()
        new_pw_hash = hash_password(new_pw)
        subject, text, html = email_service.render_password_reset(user["email"], new_pw, user.get("name"))
        ok, err = email_service.send_email(user["email"], subject, text, html)
        if not ok:
            logger.error("Failed to send reset email to user %s: %s", user["id"], err)
            return

        # Only persist once the email is on its way.
        with get_db() as db:
            db.execute(
                "UPDATE users SET temp_password = ?, temp_password_expires_at = ? WHERE id = ?",
                (new_pw_hash, int(time.time()) + TEMP_PASSWORD_TTL_SECONDS, user["id"]),
            )
            db.commit()
        logger.info("Temporary password emailed to user %s", user["id"])
    except Exception:
        logger.exception("Forgot-password processing failed")


@auth_bp.route("/auth/change-password", methods=["POST"])
def change_password():
    """
    Self-service password change for organizers.

    Body: { "userId": "...", "currentPassword": "...", "newPassword": "..." }

    Only ever changes the caller's own account; a different `userId` is
    refused. Every other session of the account is ended. Referees are
    explicitly rejected: their credentials are organizer-managed and rotated
    via the referee panel.
    """
    caller  = authz.current_user()
    data    = json_body()
    user_id = str_field(data, "userId", 64)
    current = _password_field(data, "currentPassword")
    new_pw  = _password_field(data, "newPassword")

    if user_id and user_id != caller["id"]:
        return jsonify({"success": False, "error": "Forbidden"}), 403

    if not current or not new_pw:
        return jsonify({"success": False, "error": "currentPassword and newPassword are required"}), 400

    if caller["role"] != "organizer":
        return jsonify({"success": False, "error": "Password change is only available for organizer accounts"}), 403

    problem = password_problem(new_pw)
    if problem:
        return jsonify({"success": False, "error": problem}), 400

    if new_pw == current:
        return jsonify({"success": False, "error": "New password must be different from the current one"}), 400

    if not authz.allow_password_change(caller["id"]):
        return authz.too_many_attempts()

    with get_db() as db:
        user = dict(db.execute("SELECT * FROM users WHERE id = ?", (caller["id"],)).fetchone())

    is_valid, _ = verify_password(current, user["password"])
    if not is_valid:
        return jsonify({"success": False, "error": "Invalid credentials"}), 401

    new_hash = hash_password(new_pw)
    with get_db() as db:
        # Conditional on the hash that was checked: if the password was replaced
        # in the meantime, that change wins.
        changed = db.execute(
            """UPDATE users SET password = ?, force_password_change = 0, password_expires_at = NULL,
                                temp_password = NULL, temp_password_expires_at = NULL
               WHERE id = ? AND password = ?""",
            (new_hash, user["id"], user["password"]),
        ).rowcount
        if not changed:
            return jsonify({"success": False, "error": "Invalid credentials"}), 401
        db.execute("DELETE FROM sessions WHERE user_id = ? AND token != ?",
                   (user["id"], hash_session_token(g.token)))
        db.commit()
        refreshed = dict(db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone())

    logger.info("User %s changed password", user["id"])
    return jsonify({"success": True, "user": serialize_user(refreshed)}), 200
