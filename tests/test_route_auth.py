"""Every HTTP route and websocket of the app, enumerated from the app itself: anonymous callers and guests reach only
what is meant for them, and a guest link never opens another booking. A route added later is covered automatically.
Offline, runs with or without the data pack."""

from __future__ import annotations

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from app import main, security
from app.security import mint_guest_token

PUBLIC = {"/guest", "/login", "/logout", "/api/health", "/api/taxonomy", "/api/me", "/api/login", "/api/logout",
          "/api/guest-session"}
STAFF_PAGES = {"/", "/analytics", "/tech"}             # redirect to the login page instead of a 401
GUEST_OWN = {"/api/guest", "/api/guest/{booking_code}", "/api/messages/{booking_code}"}


def http_routes() -> list[tuple[str, str]]:
    return sorted((m, r.path) for r in main.app.routes if isinstance(r, APIRoute) for m in r.methods if m != "HEAD")


def concrete(path: str, booking: str) -> str:
    return re.sub(r"\{[^}]+\}", lambda m: booking if m[0] == "{booking_code}" else "x1", path)


@pytest.fixture
def client():
    for lim in (security.REST_LIMIT, security.GUEST_LINKS, security.GUEST_MSG_MIN, security.GUEST_MSG_HOUR):
        lim.reset()
    security._login_failures.clear()
    with TestClient(main.app, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def two_bookings():
    codes = [b["booking_code"] for b in main.tickets.list_bookings() if b["booking_code"] != "UNVERIFIED-CALLER"]
    return codes[0], codes[1]


def test_the_route_table_is_what_this_test_classifies():
    paths = {p for _, p in http_routes()}
    assert PUBLIC | STAFF_PAGES | GUEST_OWN <= paths
    assert len(paths) > len(PUBLIC | STAFF_PAGES | GUEST_OWN)   # the rest is staff-only, checked below


def test_anonymous_callers_get_nothing_but_the_public_routes(client, two_bookings):
    own, _ = two_bookings
    for method, path in http_routes():
        if path in PUBLIC:
            continue
        r = client.request(method, concrete(path, own), json={}, follow_redirects=False)
        if path in STAFF_PAGES:
            assert r.status_code == 303 and r.headers["location"].startswith("/login"), (method, path)
        else:
            assert r.status_code == 401, (method, path, r.status_code)


def test_a_guest_link_opens_its_own_booking_and_nothing_else(client, two_bookings):
    own, other = two_bookings
    as_guest = {"X-Guest-Token": mint_guest_token(own)}
    for method, path in http_routes():
        if path in PUBLIC:
            continue
        if path in GUEST_OWN and "{booking_code}" in path:
            r = client.request(method, concrete(path, other), json={"text": "hi"}, headers=as_guest)
            assert r.status_code == 403, (method, path, r.status_code)   # another booking's data: refused
            continue
        if path in GUEST_OWN:
            continue
        r = client.request(method, concrete(path, own), json={}, headers=as_guest, follow_redirects=False)
        expected = 303 if path in STAFF_PAGES else 401
        assert r.status_code == expected, (method, path, r.status_code)   # every staff route stays closed
    assert client.get(f"/api/guest/{own}", headers=as_guest).status_code == 200


def test_a_tampered_or_expired_guest_link_is_anonymous(client, two_bookings):
    own, _ = two_bookings
    tok = mint_guest_token(own)
    tampered = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
    expired = mint_guest_token(own, ttl_hours=-1)
    for t in (tampered, expired):
        assert client.get(f"/api/guest/{own}", headers={"X-Guest-Token": t}).status_code == 401


def test_every_read_route_answers_staff_without_a_server_error(client):
    staff = {"Authorization": f"Bearer {security.STAFF_TOKEN}"}
    for method, path in http_routes():
        if method == "GET" and "{" not in path and path not in ("/logout",):
            r = client.get(path, headers=staff, follow_redirects=False)
            assert r.status_code < 500, (path, r.status_code)
    for path in ("/api/tickets", "/api/calls", "/api/schedule", "/api/bookings", "/api/mcp", "/api/situations"):
        assert client.get(path, headers=staff).status_code == 200, path


def test_every_websocket_refuses_an_anonymous_client(client):
    sockets = sorted(r.path for r in main.app.routes if isinstance(r, WebSocketRoute))
    assert sockets == ["/ws/call", "/ws/guest", "/ws/ops"]
    for path in sockets:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(path) as ws:
                ws.receive_text()


def test_a_guest_cannot_open_the_staff_event_stream(client, two_bookings):
    own, _ = two_bookings
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/ws/ops?t={mint_guest_token(own)}") as ws:
            ws.receive_text()


def test_every_staff_route_checks_the_session_itself():
    """Not only the middleware: each API route that is neither public nor a guest's own carries require_staff."""
    for r in main.app.routes:
        if (isinstance(r, APIRoute) and r.endpoint.__module__ == "app.main"   # not routes other tests add
                and r.path.startswith("/api/") and r.path not in PUBLIC | GUEST_OWN):
            assert main.require_staff in {d.call for d in r.dependant.dependencies}, r.path


def test_list_sizes_are_bounded(client):
    h = {"Authorization": f"Bearer {security.STAFF_TOKEN}"}
    assert client.get("/api/decisions?limit=100000", headers=h).status_code == 422
    assert client.get("/api/decisions?limit=5", headers=h).status_code == 200
