"""One guest's data never reaches another guest, an unknown caller or an anonymous visitor. Offline."""

import asyncio
import json

import pytest

from app import arbio_data as a, auth
from app.live_agent import MAX_LOOKUPS, CallSession
from app.ticket_service import OpsEventHub, TicketSystem

S04 = "rsv-03585cf0370c"


@pytest.fixture
def ts(tmp_path):
    return TicketSystem(tmp_path / "t.db", OpsEventHub())


def a_guest(ts):
    """A guest with a two-word name and every second detail on file."""
    return next(b for b in ts.list_bookings() if b["guest_email"] and len(auth_digits(b["guest_phone"])) >= 9
                and len(b["guest_name"].split()) >= 2)


def auth_digits(phone):
    return "".join(c for c in phone if c.isdigit())


# ---------- access rules ----------

@pytest.mark.parametrize("path", ["/", "/analytics", "/api/bookings", "/api/tickets", "/api/recall/rsv-a", "/api/mcp", "/docs",
                                  "/openapi.json", "/api/guest/rsv-a", "/api/messages/rsv-a", "/api/guest-link/rsv-a",
                                  "/api/anything-new", "/api/guest/rsv-a/more"])
def test_anonymous_visitors_are_refused(path):
    assert not auth.may_access(path, staff=False, guest=None)
    assert auth.may_access(path, staff=True, guest=None)


def test_guest_reaches_only_their_own_booking():
    assert auth.may_access("/api/guest/rsv-a", staff=False, guest="rsv-a")
    assert auth.may_access("/api/messages/rsv-a", staff=False, guest="rsv-a")
    for path in ("/api/guest/rsv-b", "/api/messages/rsv-b", "/api/recall/rsv-a", "/api/bookings", "/"):
        assert not auth.may_access(path, staff=False, guest="rsv-a")


def test_websocket_rules():
    cookies = {auth.GUEST_COOKIE: auth.guest_token("rsv-a")}
    assert auth.may_use_booking(cookies, "rsv-a")
    assert not auth.may_use_booking(cookies, "rsv-b")
    assert not auth.may_use_booking(cookies, None) and not auth.may_use_booking({}, None)


def test_forged_and_expired_links_are_refused():
    token = auth.guest_token("rsv-a")
    assert auth.guest_code(token) == "rsv-a"
    assert auth.guest_code(token.replace("rsv-a", "rsv-b")) is None
    assert auth.guest_code(auth.guest_token("rsv-a", days=-1)) is None
    for bad in (None, "", "x", "a.b.c", "rsv-a.9999999999.", "ü.1.ü"):
        assert auth.guest_code(bad) is None


def test_login_and_lockout(monkeypatch):
    monkeypatch.setattr(auth, "_password", "right")
    token = auth.login("right", "c1")
    assert auth.is_staff({auth.STAFF_COOKIE: token})
    auth.logout(token)
    assert not auth.is_staff({auth.STAFF_COOKIE: token}) and not auth.is_staff({})
    for _ in range(auth.MAX_FAILURES):
        assert auth.login("wrong", "c2") is None
    assert auth.login("right", "c2") is None and auth.locked("c2")


def test_cross_site_requests():
    assert auth.same_origin({"origin": "http://localhost:8000", "host": "localhost:8000"})
    assert not auth.same_origin({"origin": "http://localhost:9999", "host": "localhost:8000"})


# ---------- caller verification ----------

def test_name_or_flat_alone_never_identifies(ts):
    b = a_guest(ts)
    assert ts.verify_caller(full_name=b["guest_name"]) is None
    assert ts.verify_caller(full_name="", phone=b["guest_phone"]) is None
    assert ts.verify_caller(full_name=b["flat_name"], phone=b["guest_phone"]) is None
    assert ts.verify_caller(full_name=b["guest_name"], phone=b["guest_phone"][-4:]) is None
    for part in ("a", "%", b["guest_name"], b["flat_name"], ""):
        assert ts.lookup_booking(part) is None


def test_name_plus_matching_detail_identifies(ts):
    b = a_guest(ts)
    for detail in ({"phone": b["guest_phone"]}, {"email": b["guest_email"].upper()}, {"reservation_id": b["booking_code"]}):
        assert ts.verify_caller(full_name=b["guest_name"], **detail)["guest_name"] == b["guest_name"]
    assert ts.verify_caller(full_name="Someone Else Entirely", email=b["guest_email"]) is None


def call(ts):
    class Ws:
        sent: list[str] = []

        async def send_text(self, text):
            self.sent.append(text)

    return CallSession(Ws(), None, ts, None, None)


def test_wrong_attempts_look_alike_and_run_out(ts):
    b = a_guest(ts)

    async def run():
        c = call(ts)
        answers = [await c.run_tool("lookup_booking", args) for args in (
            {"full_name": b["guest_name"]}, {"full_name": "No Body", "email": b["guest_email"]},
            {"full_name": b["guest_name"], "phone": "+49 000 0000000"})]
        assert len({x["error"] for x in answers}) == 1 and c.failed_lookups == MAX_LOOKUPS
        late = await c.run_tool("lookup_booking", {"full_name": b["guest_name"], "email": b["guest_email"]})
        assert not late["ok"] and c.booking is None

    asyncio.run(run())


def test_a_call_cannot_switch_to_another_booking(ts):
    first = a_guest(ts)
    other = next(b for b in ts.list_bookings() if b["guest_email"] and b["guest_email"] != first["guest_email"])

    async def run():
        c = call(ts)
        c.booking = ts.lookup_booking(first["booking_code"])
        out = await c.run_tool("lookup_booking", {"full_name": other["guest_name"], "email": other["guest_email"]})
        assert not out["ok"] and other["guest_name"] not in json.dumps(out)
        assert c.booking["booking_code"] == first["booking_code"]

    asyncio.run(run())


def test_unknown_callers_do_not_share_a_case(ts):
    async def run():
        one, two = call(ts), call(ts)
        assert await one.case("A") != await two.case("B")

    asyncio.run(run())


# ---------- other guests' data ----------

def test_neighbours_are_counted_not_quoted():
    w = a.wider_problem(S04, "no hot water, radiators cold")
    text = json.dumps(w, ensure_ascii=False)
    assert "recent_messages_from_other_guests_nearby" not in w
    assert isinstance(w["other_flats_reporting_the_same"]["flats_same_building"], int)
    own = a._reservation(S04)["guest"]["fullName"]
    for r in a._pack()["reservations"]:
        name = r["guest"].get("fullName") or ""
        if len(name.split()) >= 2 and name != own:
            assert name not in text


def test_redaction_keeps_the_own_guest():
    res = a._pack()["reservations"]
    own = a._reservation(S04)["guest"]["fullName"]
    other = next(r for r in res if r["guest"].get("email") and len(r["guest"]["fullName"].split()) >= 2
                 and r["guest"]["fullName"] != own)
    g = other["guest"]
    out = a.redact_other_guests({"x": [f"{own} and {g['fullName']} <{g['email']}> {other['resourceId']} {S04}"]}, S04)["x"][0]
    assert own in out and S04 in out
    assert g["fullName"] not in out and g["email"] not in out and other["resourceId"] not in out


def test_issue_topics_across_languages():
    assert a.issue_topics("Die Heizung ist kalt") == {"heating"}
    assert "internet" in a.issue_topics("the Wi-Fi is down")
    assert a.issue_topics("thank you") == set()
