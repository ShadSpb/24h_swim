"""
test_security.py - Regression tests for access control and abuse protection.
Run:  python -m pytest test_security.py
"""

import hashlib
import re
import sqlite3
import threading
import time
import unicodedata

import pytest

import auth
import authz
import database
import email_service
import response_cache
import utils
from app import create_app

PW = "correct-horse-1"


class Api:
    """Test client bound to one identity and one client address."""

    def __init__(self, app, token=None, ip="203.0.113.1"):
        self.client, self.token, self.ip = app.test_client(), token, ip

    def __call__(self, method, path, json=None, **kw):
        headers = {"X-Forwarded-For": self.ip, **kw.pop("headers", {})}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return self.client.open(path, method=method, json=json, headers=headers, **kw)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SWIMTRACK_DB", str(tmp_path / "t.db"))
    # Keep the suite fast: the KDF cost is not what is being tested.
    monkeypatch.setattr(utils, "PASSWORD_HASH_METHOD", "pbkdf2:sha256:1000")
    monkeypatch.setattr(auth, "_DUMMY_HASH", utils.hash_password("x"))
    monkeypatch.setattr(auth, "_run_in_background", lambda func, *a: func(*a))
    response_cache.clear()
    return create_app()


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(email_service, "is_configured", lambda: True)
    monkeypatch.setattr(
        email_service, "send_email",
        lambda to, subject, text, html=None, reply_to=None: (sent.append((to, text, html)), (True, None))[1],
    )
    return sent


def register(app, email, ip="203.0.113.1", **kw):
    r = Api(app, ip=ip)("POST", "/auth/register", {"email": email, "password": PW, "name": "Org", **kw})
    assert r.status_code == 201, r.json
    return Api(app, r.json["sessionToken"], ip), r.json["user"]["id"]


def login(app, email, password, ip="203.0.113.1"):
    return Api(app, ip=ip)("POST", "/auth/login", {"email": email, "password": password})


@pytest.fixture
def world(app):
    """Two organizers, each with an active competition, team, child and referee."""
    w = {"app": app, "anon": Api(app)}
    for n, who in enumerate(("a", "b")):
        org, org_id = register(app, f"{who}@example.org", ip=f"203.0.113.{n + 10}")
        comp = org("POST", "/competitions", {
            "name": f"Comp {who}", "date": "2030-07-01", "startTime": "10:00", "location": "Pool",
            "numberOfLanes": 3, "doubleCountTimeout": 0}).json["data"]["id"]
        team = org("POST", "/teams", {
            "name": "T", "color": "#3b82f6", "competitionId": comp, "assignedLane": 1}).json["data"]["id"]
        kid = org("POST", "/swimmers", {
            "name": f"Kid {who}", "teamId": team, "competitionId": comp,
            "dateOfBirth": f"{time.gmtime().tm_year - 8}-01-01",
            "parentName": "Parent", "parentContact": "+49 123"}).json["data"]["id"]
        ref = org("POST", "/referees", {"competitionId": comp}).json["data"]
        token = login(app, ref["userId"], ref["password"], ip=f"203.0.113.{n + 20}").json["sessionToken"]
        org("PUT", f"/competitions/{comp}", {"status": "active"})
        w[who] = {"org": org, "org_id": org_id, "comp": comp, "team": team, "kid": kid,
                  "ref": Api(app, token), "ref_id": ref["id"], "ref_login": ref["userId"]}
    return w


def start_session(w, who="a"):
    x = w[who]
    r = x["ref"]("POST", "/swim-sessions", {
        "competitionId": x["comp"], "swimmerId": x["kid"], "teamId": x["team"], "laneNumber": 1})
    assert r.status_code == 201, r.json
    return r.json["data"]["id"]


def lap(w, api, who="a", **over):
    x = w[who]
    return api("POST", "/lap-counts", {
        "competitionId": x["comp"], "laneNumber": 1, "teamId": x["team"],
        "swimmerId": x["kid"], "refereeId": x["ref_id"], **over})


# ── Who may call what ─────────────────────────────────────────────────────────

# (method, path, body, anonymous, other organizer, other referee, own referee, owner)
MATRIX = [
    ("GET", "/competitions/{comp}", None, 200, 200, 200, 200, 200),
    ("GET", "/competitions/{comp}/stats", None, 200, 200, 200, 200, 200),
    ("GET", "/competitions/{comp}/results-pdf", None, 401, 403, 403, 403, 200),
    ("GET", "/teams?competitionId={comp}", None, 401, 403, 403, 200, 200),
    ("GET", "/swimmers?competitionId={comp}", None, 401, 403, 403, 200, 200),
    ("GET", "/lap-counts?competitionId={comp}", None, 401, 403, 403, 200, 200),
    ("GET", "/lap-counts?swimmerId={kid}", None, 401, 403, 403, 200, 200),
    ("GET", "/swim-sessions?competitionId={comp}", None, 401, 403, 403, 200, 200),
    ("GET", "/referees?competitionId={comp}", None, 401, 403, 403, 200, 200),
    ("PUT", "/competitions/{comp}", {"name": "x"}, 401, 403, 403, 403, 200),
    ("PUT", "/teams/{team}", {"name": "x"}, 401, 403, 403, 403, 200),
    ("PUT", "/swimmers/{kid}", {"name": "x"}, 401, 403, 403, 403, 200),
    ("POST", "/referees", {"competitionId": "{comp}"}, 401, 403, 403, 403, 201),
    ("POST", "/referees/{ref_id}/reset-password", {}, 401, 403, 403, 403, 200),
    ("POST", "/competitions/{comp}/anonymize", {}, 401, 403, 403, 403, 400),  # 400: still active
    ("DELETE", "/swimmers/{kid}", None, 401, 403, 403, 403, 200),
    ("DELETE", "/teams/{team}", None, 401, 403, 403, 403, 200),
    ("DELETE", "/referees/{ref_id}", None, 401, 403, 403, 403, 200),
    ("DELETE", "/competitions/{comp}", None, 401, 403, 403, 403, 200),
]


@pytest.mark.parametrize("case", MATRIX, ids=lambda c: f"{c[0]} {c[1]}")
def test_access_matrix(world, case):
    method, path, body, *expected = case
    a = world["a"]
    ids = {k: a[k] for k in ("comp", "team", "kid", "ref_id")}
    if body:
        body = {k: v.format(**ids) for k, v in body.items()}
    callers = (world["anon"], world["b"]["org"], world["b"]["ref"], a["ref"], a["org"])
    got = [c(method, path.format(**ids), body).status_code for c in callers]
    assert got == expected


def test_public_responses_carry_no_personal_or_internal_data(world):
    a = world["a"]
    for caller in (world["anon"], world["b"]["org"]):
        for path in ("/competitions", f"/competitions/{a['comp']}", f"/competitions/{a['comp']}/stats",
                     f"/competitions/{a['comp']}/swimmer-stats"):
            body = caller("GET", path).get_data(as_text=True)
            for secret in (a["org_id"], "isUnder12", "dateOfBirth", "parentContact", "+49 123"):
                assert secret not in body, (path, secret)
    assert a["org"]("GET", f"/competitions/{a['comp']}").json["data"]["organizerId"] == a["org_id"]


def test_referee_sees_no_parent_data(world):
    a = world["a"]
    body = a["ref"]("GET", f"/swimmers?competitionId={a['comp']}").get_data(as_text=True)
    assert "isUnder12" in body and "parentContact" not in body and "dateOfBirth" not in body


def test_member_response_is_never_served_to_the_public(world):
    a, path = world["a"], f"/competitions/{world['a']['comp']}/swimmer-stats"
    assert "isUnder12" in a["org"]("GET", path).get_data(as_text=True)
    first, second = world["anon"]("GET", path), world["anon"]("GET", path + "?bust=1")
    assert "isUnder12" not in first.get_data(as_text=True)
    assert second.headers["X-Cache"] == "HIT"


def test_public_cannot_see_who_is_in_the_water(world):
    a, path = world["a"], f"/competitions/{world['a']['comp']}/team-stats"
    start_session(world)
    assert world["anon"]("GET", path).json["data"][0]["activeSwimmer"] is None
    assert world["b"]["org"]("GET", path).json["data"][0]["activeSwimmer"] is None
    assert a["org"]("GET", path).json["data"][0]["activeSwimmer"]["name"] == "Kid a"


def test_head_requests_use_the_cache(world):
    path = f"/competitions/{world['a']['comp']}/stats"
    assert world["anon"]("HEAD", path).headers["X-Cache"] == "MISS"
    assert world["anon"]("HEAD", path).headers["X-Cache"] == "HIT"
    assert world["anon"]("GET", path).json["data"]["totalLaps"] == 0


def test_no_query_string_gets_past_the_cache(world):
    path = f"/competitions/{world['a']['comp']}/stats"
    world["anon"]("GET", path)
    for q in ("?x=1", "?organizerId=1"):
        assert world["anon"]("GET", path + q).headers.get("X-Cache") == "HIT"
    assert world["anon"]("GET", "/competitions?organizerId=1").status_code in (401, 403)


def test_cache_memory_is_bounded(monkeypatch):
    response_cache.clear()
    monkeypatch.setattr(response_cache, "_MAX_TOTAL_BYTES", 1000)
    for i in range(20):
        response_cache.set(str(i), 200, "x", b"x" * 300, 60)
    assert len(response_cache._store) == 3 and response_cache.get("19")
    response_cache.clear()


PDF = "data:application/pdf;filename=generated.pdf;base64,QUJD"


@pytest.mark.parametrize("erase", ["anonymize", "swimmer", "team"])
def test_erasing_people_erases_the_stored_pdf(world, erase):
    a = world["a"]
    comp = f"/competitions/{a['comp']}"
    stored = lambda: a["org"]("GET", comp + "/results-pdf").json["data"]["resultsPdf"]
    a["org"]("PUT", comp, {"status": "completed", "resultsPdf": PDF})
    a["org"]("PUT", comp, {"location": "Elsewhere"})
    assert stored() == PDF  # an unrelated update keeps it
    r = {"anonymize": lambda: a["org"]("POST", comp + "/anonymize"),
         "swimmer": lambda: a["org"]("DELETE", f"/swimmers/{a['kid']}"),
         "team": lambda: a["org"]("DELETE", f"/teams/{a['team']}")}[erase]()
    assert r.status_code == 200 and stored() is None


def test_pdfs_left_by_earlier_anonymization_are_removed(world):
    a, b = world["a"], world["b"]
    with database.get_db() as db:
        db.execute("UPDATE competitions SET results_pdf = ?", (PDF,))
        db.execute("UPDATE swimmers SET name = 'Swimmer 1' WHERE id = ?", (a["kid"],))
    database.init_db()
    pdf = lambda x: x["org"]("GET", f"/competitions/{x['comp']}/results-pdf").json["data"]["resultsPdf"]
    assert pdf(a) is None and pdf(b) == PDF


@pytest.mark.parametrize("end", ["finish", "delete"])
def test_shared_monitor_link_cannot_be_taken_over(world, monkeypatch, end):
    a, b = world["a"], world["b"]
    comp = f"/competitions/{a['comp']}"
    slug = world["anon"]("GET", comp).json["data"]["slug"]
    # Only this one name exists, so any reuse would have to pick it.
    monkeypatch.setattr(utils, "FAMOUS_GERMAN_SURNAMES", (slug,))
    a["org"]("PUT", comp, {"status": "completed"}) if end == "finish" else a["org"]("DELETE", comp)
    new = {"name": "C", "date": "2030-01-01", "startTime": "10:00", "location": "L", "numberOfLanes": 1}
    assert b["org"]("POST", "/competitions", new).json["data"]["slug"] != slug
    r = world["anon"]("GET", f"/competitions/{slug}")
    assert r.json["data"]["id"] == a["comp"] if end == "finish" else r.status_code == 404
    # The name returns to the pool once the quarantine is over.
    with database.get_db() as db:
        db.execute("UPDATE released_slugs SET released_at = 0")
    assert b["org"]("POST", "/competitions", new).json["data"]["slug"] == slug


def test_unused_events_give_their_name_back(world):
    new = {"name": "C", "date": "2030-01-01", "startTime": "10:00", "location": "L", "numberOfLanes": 1}
    for _ in range(3):
        cid = world["b"]["org"]("POST", "/competitions", new).json["data"]["id"]
        world["b"]["org"]("DELETE", f"/competitions/{cid}")
    with database.get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM released_slugs").fetchone()[0] == 0


def test_mass_creation_of_competitions_is_throttled(world):
    codes = {world["a"]["org"]("POST", "/competitions", {
        "name": "C", "date": "2030-01-01", "startTime": "10:00", "location": "L", "numberOfLanes": 1,
    }).status_code for _ in range(32)}
    assert codes == {201, 429}


def test_organizer_filter_is_limited_to_self(world):
    path = f"/competitions?organizerId={world['a']['org_id']}"
    assert world["anon"]("GET", path).status_code == 401
    assert world["b"]["org"]("GET", path).status_code == 403
    assert len(world["a"]["org"]("GET", path).json["data"]) == 1


def test_referee_lookup_stays_inside_own_data(world):
    a, b = world["a"], world["b"]
    path = f"/referees?userId={a['ref_login']}"
    assert b["org"]("GET", path).json["data"] == []
    assert b["ref"]("GET", path).status_code == 403
    assert len(a["org"]("GET", path).json["data"]) == 1
    assert len(a["ref"]("GET", path).json["data"]) == 1


# ── Integrity of the count ────────────────────────────────────────────────────

def test_session_cannot_mix_competitions(world):
    a, b = world["a"], world["b"]
    r = b["ref"]("POST", "/swim-sessions", {
        "competitionId": b["comp"], "swimmerId": a["kid"], "teamId": a["team"], "laneNumber": 1})
    assert r.status_code == 404


def test_lap_count_is_server_side_only(world):
    a, sid = world["a"], start_session(world)
    r = a["ref"]("PUT", f"/swim-sessions/{sid}", {"lapCount": 9999, "isActive": True})
    assert r.json["data"]["lapCount"] == 0
    assert lap(world, a["ref"], lapNumber=500).json["data"]["lapNumber"] == 1


def test_ended_session_cannot_be_reopened_but_retry_is_fine(world):
    a, sid = world["a"], start_session(world)
    end = {"isActive": False, "endTime": "2030-07-01T11:00:00Z"}
    assert a["ref"]("PUT", f"/swim-sessions/{sid}", end).status_code == 200
    again = a["ref"]("PUT", f"/swim-sessions/{sid}", {**end, "endTime": "2031-01-01T00:00:00Z"})
    assert again.status_code == 200 and again.json["data"]["endTime"] == end["endTime"]
    assert a["ref"]("PUT", f"/swim-sessions/{sid}", {"isActive": True}).status_code == 409


def test_laps_are_attributed_to_a_referee_of_this_competition(world):
    a, b = world["a"], world["b"]
    start_session(world)
    assert lap(world, a["org"], refereeId=b["ref_id"]).status_code == 400
    assert lap(world, a["ref"], refereeId=b["ref_id"]).json["data"]["refereeId"] == a["ref_id"]


def _in_parallel(n, func):
    barrier, out = threading.Barrier(n), []

    def run():
        barrier.wait()
        out.append(func().status_code)
    threads = [threading.Thread(target=run) for _ in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return sorted(out)


def test_simultaneous_taps_count_once(world):
    a = world["a"]
    a["org"]("PUT", f"/competitions/{a['comp']}", {"doubleCountTimeout": 60})
    session = {"competitionId": a["comp"], "swimmerId": a["kid"], "teamId": a["team"], "laneNumber": 1}
    fresh = lambda: Api(world["app"], a["ref"].token)
    assert _in_parallel(6, lambda: fresh()("POST", "/swim-sessions", session)) == [201] + [409] * 5
    assert _in_parallel(6, lambda: lap(world, fresh())) == [201] + [429] * 5


# ── Passwords, sessions, throttling ───────────────────────────────────────────

def test_generated_passwords_are_strong_enough():
    assert re.fullmatch(r"([A-Z][a-z]+){2}-([A-Z][a-z]+){2}-\d{4}", utils.generate_human_password())
    assert (len(set(utils.ADJECTIVES)) * len(set(utils.NOUNS))) ** 2 * 9000 > 2 ** 32


def test_spoofed_forwarded_for_does_not_reset_the_limit(app):
    codes = [
        Api(app)("POST", "/auth/register", {}, headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.1"}).status_code
        for i in range(7)
    ]
    assert codes == [400] * 5 + [429] * 2


def test_guessing_is_throttled_without_locking_out_the_owner(app):
    register(app, "a@example.org")
    codes = [login(app, "A@example.org", f"wrong-{i}", ip="198.51.100.7").status_code for i in range(12)]
    assert codes == [401] * 10 + [429] * 2
    assert login(app, "a@example.org", PW, ip="198.51.100.7").status_code == 429
    assert login(app, "a@example.org", PW, ip="203.0.113.99").status_code == 200


def _temp_password(app, mails, email="a@example.org"):
    mails.clear()
    Api(app)("POST", "/auth/forgot-password", {"email": email})
    return re.search(r"^    (\S+)$", mails[0][1], re.M).group(1)


def test_parallel_guesses_do_not_exceed_the_limit(app):
    register(app, "a@example.org")
    codes = _in_parallel(25, lambda: login(app, "a@example.org", "wrong", ip="198.51.100.7"))
    assert codes.count(401) == 10 and codes.count(429) == 15


def test_crafted_login_name_cannot_block_another_client(app):
    register(app, "a@example.org")
    for name in ("a@example.org:203.0.113.50", "203.0.113.50|a@example.org", "a@example.org|203.0.113.50"):
        for i in range(10):
            login(app, name, "wrong", ip=f"198.51.100.{i // 5}")
    assert login(app, "a@example.org", PW, ip="203.0.113.50").status_code == 200


def test_emailed_password_works_while_the_account_is_throttled(app, mails):
    register(app, "a@example.org")
    with database.get_db() as db:  # guessed at from many addresses
        db.executemany("INSERT INTO rate_limit_events (key, expires_at) VALUES (?, ?)",
                       [("login-fail-account:a@example.org", time.time() + 3000)] * 100)
    temp = _temp_password(app, mails)
    assert login(app, "a@example.org", PW).status_code == 429
    r = login(app, "a@example.org", temp)
    assert r.status_code == 200
    assert Api(app, r.json["sessionToken"])("POST", "/auth/change-password", {
        "currentPassword": temp, "newPassword": "brand-new-pass"}).status_code == 200


def test_guesses_at_the_emailed_password_are_limited(app, mails):
    register(app, "a@example.org")
    temp = _temp_password(app, mails)
    for i in range(15):
        login(app, "a@example.org", f"wrong-{i}", ip="198.51.100.7")
    assert login(app, "a@example.org", temp, ip="198.51.100.7").status_code == 429
    assert login(app, "a@example.org", temp, ip="203.0.113.9").status_code == 200


def test_referee_reset_by_the_organizer_works_right_away(world):
    a, app = world["a"], world["app"]
    name = a["ref_login"]
    for i in range(11):
        code = login(app, name, f"wrong-{i}").status_code
    assert code == 429
    new = a["org"]("POST", f"/referees/{a['ref_id']}/reset-password", {}).json
    assert login(app, name, (new.get("data") or new)["newPassword"]).status_code == 200


def test_rate_limit_events_are_purged(app, monkeypatch):
    login(app, "x@example.org", "wrong")
    real = time.time
    monkeypatch.setattr(authz.time, "time", lambda: real() + 7200)
    login(app, "y@example.org", "wrong")
    with database.get_db() as db:
        keys = [r[0] for r in db.execute("SELECT key FROM rate_limit_events")]
    assert keys and not any("x@example.org" in k for k in keys)


def test_change_password_only_for_self_and_ends_other_sessions(world):
    a, b = world["a"], world["b"]
    body = {"userId": a["org_id"], "currentPassword": PW, "newPassword": "another-pass-2"}
    assert world["anon"]("POST", "/auth/change-password", body).status_code == 401
    assert b["org"]("POST", "/auth/change-password", body).status_code == 403
    other = Api(world["app"], login(world["app"], "a@example.org", PW).json["sessionToken"])
    assert a["org"]("POST", "/auth/change-password", body).status_code == 200
    assert a["org"]("GET", "/auth/users").status_code == 200
    assert other("GET", "/auth/users").status_code == 401


def test_self_reset_without_current_password_is_gone(world):
    r = world["a"]["org"]("POST", "/auth/reset-password", {"userId": world["a"]["org_id"]})
    assert r.status_code == 404


def test_logout_and_disabling_revoke_access(world):
    a, b = world["a"], world["b"]
    a["org"]("POST", "/auth/logout", {})
    assert a["org"]("GET", "/auth/users").status_code == 401
    with database.get_db() as db:
        db.execute("UPDATE users SET disabled = 1 WHERE id = ?", (b["org_id"],))
    assert b["org"]("GET", "/auth/users").status_code == 401


def test_forgot_password_cannot_lock_out_the_owner(app, mails):
    org, _ = register(app, "a@example.org")
    mails.clear()
    assert Api(app)("POST", "/auth/forgot-password", {"email": "A@example.org"}).status_code == 200
    temp = re.search(r"^    (\S+)$", mails[0][1], re.M).group(1)

    # The request alone changes nothing for the owner.
    assert org("GET", "/auth/users").status_code == 200
    assert login(app, "a@example.org", PW).status_code == 200

    # Using it proves mailbox control: old password and sessions are dropped...
    r = login(app, "a@example.org", temp)
    assert r.status_code == 200 and r.json["user"]["forcePasswordChange"] is True
    assert org("GET", "/auth/users").status_code == 401
    assert login(app, "a@example.org", PW).status_code == 401

    # ...and it is good for nothing but choosing a new password.
    limited = Api(app, r.json["sessionToken"])
    new = {"name": "C", "date": "2030-01-01", "startTime": "10:00", "location": "L", "numberOfLanes": 1}
    assert limited("POST", "/competitions", new).status_code == 403
    assert limited("POST", "/auth/change-password",
                   {"currentPassword": temp, "newPassword": "brand-new-pass"}).status_code == 200
    assert limited("POST", "/competitions", new).status_code == 201


@pytest.mark.parametrize("reset", ["change", "temp"])
def test_login_in_progress_does_not_survive_a_password_change(app, mails, monkeypatch, reset):
    """The password is replaced while a login with the old one is being hashed."""
    org, _ = register(app, "a@example.org")
    mails.clear()
    Api(app)("POST", "/auth/forgot-password", {"email": "a@example.org"})
    temp = re.search(r"^    (\S+)$", mails[0][1], re.M).group(1)
    real = auth.verify_password

    def slow_verify(*args):
        monkeypatch.setattr(auth, "verify_password", real)
        result = real(*args)
        if reset == "temp":
            assert login(app, "a@example.org", temp).status_code == 200
        else:
            assert org("POST", "/auth/change-password",
                       {"currentPassword": PW, "newPassword": "brand-new-pass"}).status_code == 200
        return result
    monkeypatch.setattr(auth, "verify_password", slow_verify)
    assert login(app, "a@example.org", PW).status_code == 401


def test_bad_language_does_not_leave_an_account_behind(app):
    body = {"email": "a@example.org", "password": PW, "name": "A"}
    assert Api(app)("POST", "/auth/register", {**body, "language": 1}).status_code == 400
    assert Api(app)("POST", "/auth/register", body).status_code == 201


def test_temporary_password_expires(app, mails):
    register(app, "a@example.org")
    mails.clear()
    Api(app)("POST", "/auth/forgot-password", {"email": "a@example.org"})
    temp = re.search(r"^    (\S+)$", mails[0][1], re.M).group(1)
    with database.get_db() as db:
        db.execute("UPDATE users SET temp_password_expires_at = ?", (int(time.time()) - 1,))
    assert login(app, "a@example.org", temp).status_code == 401


def test_emailed_password_expires_even_after_it_was_used(app, mails):
    register(app, "a@example.org")
    temp = _temp_password(app, mails)
    assert login(app, "a@example.org", temp).status_code == 200
    with database.get_db() as db:
        db.execute("UPDATE users SET password_expires_at = ?", (int(time.time()) - 1,))
    assert login(app, "a@example.org", temp).status_code == 401
    newer = _temp_password(app, mails)  # asking for another mail must not revive the old one
    assert login(app, "a@example.org", temp).status_code == 401
    r = login(app, "a@example.org", newer)
    assert Api(app, r.json["sessionToken"])("POST", "/auth/change-password", {
        "currentPassword": newer, "newPassword": "brand-new-pass"}).status_code == 200
    with database.get_db() as db:
        assert db.execute("SELECT password_expires_at FROM users").fetchone()[0] is None


def test_password_change_in_progress_does_not_undo_a_recovery(app, mails, monkeypatch):
    """Somebody who knows the old password changes it while the owner recovers the account."""
    intruder, _ = register(app, "a@example.org")
    temp = _temp_password(app, mails)
    real = auth.verify_password

    def slow_verify(*args):
        monkeypatch.setattr(auth, "verify_password", real)
        result = real(*args)
        owner = Api(app, login(app, "a@example.org", temp).json["sessionToken"])
        assert owner("POST", "/auth/change-password", {
            "currentPassword": temp, "newPassword": "owner-new-pass"}).status_code == 200
        return result
    monkeypatch.setattr(auth, "verify_password", slow_verify)
    assert intruder("POST", "/auth/change-password", {
        "currentPassword": PW, "newPassword": "intruder-pass"}).status_code == 401
    assert login(app, "a@example.org", "intruder-pass").status_code == 401
    assert login(app, "a@example.org", "owner-new-pass").status_code == 200


def test_reset_mail_flood_is_capped_per_mailbox(app, mails):
    register(app, "a@example.org")
    mails.clear()
    for i in range(6):
        assert Api(app, ip=f"198.51.100.{i}")(
            "POST", "/auth/forgot-password", {"email": "a@example.org"}).status_code == 200
    assert len(mails) == 3


@pytest.mark.parametrize("name", [
    '<a href="https://evil.example">Click</a>', "Visit evil.example now", "https://evil.example", "Win 1000",
    "Hotline ⓪⑧⓪⓪①②③", "Ring ⁰⁸⁰⁰¹²³", "Ihr Konto wird gesperrt bitte sofort zahlen",
])
def test_mail_to_strangers_carries_no_attacker_text(app, mails, name):
    register(app, "victim@example.org", name=name)
    Api(app)("POST", "/auth/forgot-password", {"email": "victim@example.org"})
    assert len(mails) == 2
    for _, text, html in mails:
        assert name not in text and name not in html and "evil.example" not in text + html


def test_ordinary_names_are_still_greeted():
    for name in ("Jörg Müller-Lüdenscheidt", "Dr. Anna O'Neill", "Jo\u0308rg"):
        assert unicodedata.normalize("NFC", name) in email_service.render_welcome_email("x@y.de", name)[1]


@pytest.mark.parametrize("email", [
    "a@b.de\r\nBcc: x@y.de", "a@b.de, c@d.de", "<a@b.de>", "a b@c.de", "a@b", "a" * 65 + "@b.de"])
def test_bad_addresses_are_rejected(email):
    assert not utils.is_valid_email(email)


def test_weak_password_is_rejected_by_the_server(app):
    r = Api(app)("POST", "/auth/register", {"email": "a@example.org", "password": "short", "name": "A"})
    assert r.status_code == 400


# ── Stored credentials ────────────────────────────────────────────────────────

def test_old_database_is_upgraded_without_accepting_its_digests(app):
    digest = hashlib.sha256(b"old-password").hexdigest()
    with database.get_db() as db:
        db.execute("INSERT INTO users (id, email, name, password, role) VALUES ('u', 'Old@example.org', 'O', ?, 'organizer')", (digest,))
        db.execute("INSERT INTO sessions VALUES ('legacy-raw-token', 'u', 'organizer', 0, ?)", (int(time.time()) + 999,))
    database.init_db()
    assert Api(app, "legacy-raw-token")("GET", "/auth/users").status_code == 200  # still logged in
    assert login(app, "old@example.org", digest).status_code == 401
    assert login(app, "old@example.org", "old-password").status_code == 200


def test_upgrade_from_the_first_released_schema(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
            password TEXT NOT NULL, role TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, created_at TEXT);
        INSERT INTO users VALUES ('u', 'o@example.org', 'O', 'plain-old-pw', 'organizer', 0, 'x');
    """)
    db.close()
    monkeypatch.setenv("SWIMTRACK_DB", str(path))
    assert login(create_app(), "o@example.org", "plain-old-pw").status_code == 200


def test_date_of_birth_migration_keeps_sessions_and_laps(world):
    start_session(world)
    lap(world, world["a"]["ref"])
    with database.get_db() as db:
        db.execute("ALTER TABLE swimmers ADD COLUMN is_under_12 INTEGER NOT NULL DEFAULT 0")
    database.init_db()
    with database.get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM swim_sessions").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM lap_counts WHERE swimmer_id IS NOT NULL").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_database_holds_no_usable_token(world):
    with database.get_db() as db:
        dump = "\n".join(db.iterdump())
    assert world["a"]["org"].token not in dump


# ── Malformed input, CORS, headers ────────────────────────────────────────────

@pytest.mark.parametrize("junk", [[], {}, {"a": 1}, "x" * 6000, 10 ** 30, -1, 1.5e300, True, "\x00"])
def test_malformed_values_never_cause_a_500(world, junk):
    a = world["a"]
    sid = start_session(world)
    fields = {
        ("POST", "/auth/login"): ("email", "password"),
        ("POST", "/auth/register"): ("email", "password", "name", "role", "language"),
        ("POST", "/auth/forgot-password"): ("email",),
        ("POST", "/auth/change-password"): ("userId", "currentPassword", "newPassword"),
        ("POST", "/faq/question"): ("question", "email"),
        ("POST", "/competitions"): ("name", "date", "startTime", "location", "numberOfLanes", "laneLength", "earlyBirdHour"),
        ("PUT", f"/competitions/{a['comp']}"): ("name", "status", "autoStart", "actualStartTime", "resultsPdf", "birdWindowMinutes"),
        ("POST", "/teams"): ("name", "color", "competitionId", "assignedLane", "logo"),
        ("PUT", f"/teams/{a['team']}"): ("name", "color", "assignedLane", "logo"),
        ("POST", "/swimmers"): ("name", "teamId", "competitionId", "dateOfBirth", "parentName", "parentPresent"),
        ("PUT", f"/swimmers/{a['kid']}"): ("name", "dateOfBirth", "parentContact", "parentPresent"),
        ("POST", "/referees"): ("competitionId",),
        ("POST", "/swim-sessions"): ("competitionId", "swimmerId", "teamId", "laneNumber"),
        ("PUT", f"/swim-sessions/{sid}"): ("endTime", "isActive", "lapCount"),
        ("POST", "/lap-counts"): ("competitionId", "laneNumber", "teamId", "swimmerId", "refereeId"),
    }
    valid = {
        "email": "z@example.org", "password": PW, "currentPassword": PW, "newPassword": "x" * 9, "name": "N",
        "question": "Q", "date": "2030-01-01", "startTime": "10:00", "location": "L", "numberOfLanes": 1,
        "color": "#ffffff", "competitionId": a["comp"], "assignedLane": 2, "teamId": a["team"],
        "swimmerId": a["kid"], "laneNumber": 1, "refereeId": a["ref_id"],
    }
    for (method, path), keys in fields.items():
        assert a["org"](method, path, junk).status_code < 500, (path, "whole body")
        for key in keys:
            code = a["org"](method, path, {**valid, key: junk}).status_code
            assert code < 500 or (path == "/faq/question" and code == 503), (path, key)
    # Whatever was accepted above must not break the public scoreboard.
    assert world["anon"]("GET", f"/competitions/{a['comp']}/stats").status_code == 200


def test_timestamp_without_offset_does_not_break_the_scoreboard(world):
    a, sid = world["a"], start_session(world)
    a["org"]("PUT", f"/competitions/{a['comp']}", {"actualStartTime": "2030-07-01T10:00:00"})
    a["ref"]("PUT", f"/swim-sessions/{sid}", {"isActive": False, "endTime": "2030-07-01T11:00:00"})
    assert world["anon"]("GET", f"/competitions/{a['comp']}/stats").status_code == 200


def test_only_safe_images_colours_and_pdfs_are_stored(world):
    a = world["a"]
    put = lambda path, body: a["org"]("PUT", path, body).status_code
    team, comp = f"/teams/{a['team']}", f"/competitions/{a['comp']}"
    assert put(team, {"color": "red;background:url(//evil)"}) == 400
    assert put(team, {"logo": "https://evil.example/pixel.png"}) == 400
    assert put(team, {"logo": "data:image/svg+xml;base64,AAAA"}) == 400
    assert put(team, {"logo": "data:image/png;base64,AAAA"}) == 200
    assert put(comp, {"resultsPdf": "data:text/html,<script>1</script>"}) == 400
    pdf = "data:application/pdf;filename=generated.pdf;base64," + "A" * 3_000_000
    assert put(comp, {"resultsPdf": pdf}) == 200


def test_unchanged_legacy_values_do_not_block_an_update(world):
    a = world["a"]
    with database.get_db() as db:
        db.execute("UPDATE competitions SET double_count_timeout = 99999, date = '1.7.2030' WHERE id = ?", (a["comp"],))
        db.execute("UPDATE teams SET color = 'red' WHERE id = ?", (a["team"],))
    comp = a["org"]("GET", f"/competitions/{a['comp']}").json["data"]
    assert a["org"]("PUT", f"/competitions/{a['comp']}", {**comp, "status": "paused"}).status_code == 200
    assert a["org"]("PUT", f"/teams/{a['team']}", {"color": "red", "name": "New"}).status_code == 200


def test_oversized_body_is_refused(world):
    r = world["a"]["org"]("POST", "/teams", {"name": "x" * 1_100_000})
    assert r.status_code == 413


def test_cors_only_answers_listed_origins(world):
    get = lambda origin: world["anon"]("GET", "/competitions", headers={"Origin": origin})
    good, bad = get("https://24swim.de"), get("https://evil.example")
    assert good.headers["Access-Control-Allow-Origin"] == "https://24swim.de"
    assert "Access-Control-Allow-Origin" not in bad.headers
    for r in (good, bad):
        assert "Origin" in r.headers["Vary"] and "Access-Control-Allow-Credentials" not in r.headers


def test_private_responses_are_not_cacheable(world):
    r = world["a"]["org"]("GET", f"/swimmers?competitionId={world['a']['comp']}")
    assert r.headers["Cache-Control"] == "no-store"


def test_contact_form_accepts_umlaut_domains(app, monkeypatch):
    sent = []
    monkeypatch.setattr(email_service, "is_configured", lambda: True)
    monkeypatch.setattr(email_service, "send_email", lambda *a, **kw: sent.append(kw["reply_to"]) or (True, None))
    def ask(email):
        return Api(app)("POST", "/faq/question", {"email": email, "question": "?"}).status_code
    assert ask("info@tsv-köln.de") == 200 and sent == ["info@xn--tsv-kln-e1a.de"]
    assert ask("info@kö..ln.de") == 400 and ask("info@straße.de") == 400 and ask("x\r\nBcc: y@köln.de") == 400


def test_logs_contain_no_personal_data(world, caplog):
    with caplog.at_level("INFO"):
        login(world["app"], "a@example.org", PW)
        login(world["app"], "someone@example.org", "wrong")
        a = world["a"]
        a["org"]("POST", "/swimmers", {"name": "Secret Kid", "teamId": a["team"], "competitionId": a["comp"]})
    assert "a@example.org" not in caplog.text and "someone@" not in caplog.text
    assert "Secret Kid" not in caplog.text
