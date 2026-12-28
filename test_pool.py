"""Run with:  python -m pytest -q     (never touches the real Zoom)"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from pool import AllBusy, AllDown, Pool
from zoom import ConnectionDown, FakeZoomConnection, ZoomConnection

NOW = datetime.now(timezone.utc)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("VIDEO_MODE", "fake")
    with TestClient(main.app) as c:
        yield c


def test_takes_turns_then_busy_then_free_again(client):
    first = client.post("/meetings", json={}).json()
    second = client.post("/meetings", json={}).json()
    assert [first["connection"], second["connection"]] == ["zoom-1", "zoom-2"]
    assert client.post("/meetings", json={}).status_code == 503
    # connection 2 finishes first; it is zoom-1's turn but zoom-1 is busy, so it is skipped
    assert client.post(f"/meetings/{second['meeting_id']}/finish").status_code == 200
    assert client.post("/meetings", json={}).json()["connection"] == "zoom-2"


def test_different_times_do_not_clash(client):
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    used = [client.post("/meetings", json={"start": f"{day}T{t}", "minutes": 15}).json()["connection"]
            for t in ("10:00", "10:00", "10:15", "10:15")]
    assert used == ["zoom-1", "zoom-2", "zoom-1", "zoom-2"]
    assert client.post("/meetings", json={"start": f"{day}T10:10"}).status_code == 503


def test_bad_input(client):
    assert client.post("/meetings", json={"start": "2020-01-01T10:00"}).status_code == 422
    assert client.post("/meetings", json={"minutes": 0}).status_code == 422
    assert client.post("/meetings/123/finish").status_code == 404


class Slow(FakeZoomConnection):
    async def create_meeting(self, *a):
        await asyncio.sleep(0.05)
        return await super().create_meeting(*a)


class Broken(FakeZoomConnection):
    async def create_meeting(self, *a):
        raise ConnectionDown("broken")


def test_ten_doctors_at_the_same_moment():
    async def go(size):
        pool = Pool([Slow(f"zoom-{i + 1}") for i in range(size)])
        got = await asyncio.gather(*[pool.book("t", NOW, 30) for _ in range(10)], return_exceptions=True)
        return [g["connection"] for g in got if isinstance(g, dict)], [g for g in got if isinstance(g, AllBusy)]

    ok, busy = asyncio.run(go(2))
    assert sorted(ok) == ["zoom-1", "zoom-2"] and len(busy) == 8
    ok, busy = asyncio.run(go(10))
    assert len(set(ok)) == 10 and not busy


def test_broken_connection_is_skipped():
    pool = Pool([Broken("zoom-1"), FakeZoomConnection("zoom-2")])
    assert asyncio.run(pool.book("t", NOW, 30))["connection"] == "zoom-2"
    assert pool.is_free(pool.connections[0], NOW, NOW + timedelta(minutes=30))
    with pytest.raises(AllDown):
        asyncio.run(Pool([Broken("a"), Broken("b")]).book("t", NOW, 30))


def test_real_zoom_class_sends_the_right_requests():
    """Real ZoomConnection code, with a pretend internet behind it."""
    seen = []

    def pretend_zoom(request):
        seen.append(request)
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "T", "expires_in": 3599})
        return httpx.Response(201, json={"id": 987, "join_url": "J", "start_url": "S"})

    async def go():
        c = ZoomConnection("zoom-1", "acc", "id", "secret", "a@example.com")
        c.http = httpx.AsyncClient(transport=httpx.MockTransport(pretend_zoom))
        await c.create_meeting("t", NOW, 15)
        return await c.create_meeting("t", NOW, 15)

    assert asyncio.run(go()) == {"meeting_id": "987", "patient_url": "J", "doctor_url": "S"}
    assert [r.url.path for r in seen] == ["/oauth/token"] + ["/v2/users/a@example.com/meetings"] * 2
    assert b"grant_type=account_credentials" in seen[0].content
    assert seen[1].headers["authorization"] == "Bearer T"
    assert json.loads(seen[1].content)["duration"] == 15


class Phone(FakeZoomConnection):
    """A pretend Zoom where the test decides whether the call is going on."""
    def __init__(self, name):
        super().__init__(name)
        self.live, self.ended, self.deleted, self.busy_deletes = False, 0, 0, 0

    async def is_live(self, meeting_id):
        if isinstance(self.live, Exception):
            raise self.live
        return self.live

    async def end_meeting(self, meeting_id):
        self.live = False
        self.ended += 1

    async def delete_meeting(self, meeting_id):
        if self.busy_deletes:  # real Zoom refuses for a short while after a call ends
            self.busy_deletes -= 1
            raise ConnectionDown('Zoom said 400 {"code":3002}')
        self.deleted += 1


@pytest.fixture
def desk(client):
    """One pretend Zoom line with one running call: the doctor, a patient and a relative."""
    client.line = Phone("zoom-1")
    client.pool = main.app.state.pool = Pool([client.line])
    client.made = client.post("/meetings", json={"appointment_id": "a1", "guests": ["Patient", "Relative"]}).json()
    client.url = f"/meetings/{client.made['meeting_id']}"
    client.host = {"X-Host-Key": client.made["host_key"]}
    client.doors = ["/join/" + g["join_link"].split("/join/")[1] for g in client.made["guests"]]
    client.check = lambda: client.portal.call(main.check_calls)
    client.enter = lambda n=0: client.get(client.doors[n] + "/enter", follow_redirects=False).status_code
    return client


def time_is_up(c):
    main.app.state.calls[c.made["meeting_id"]].booking["end"] = datetime.now(timezone.utc) - timedelta(seconds=1)


def test_call_ends_at_its_time_unless_extended(desk):
    desk.line.live = True
    desk.check()
    assert desk.line.ended == 0 and desk.enter() == 307
    time_is_up(desk)
    desk.check()
    assert desk.line.ended == 1 and desk.line.deleted == 1
    assert desk.post(desk.url + "/extend", json={}, headers=desk.host).status_code == 409


def test_only_the_host_can_extend(desk):
    before = datetime.fromisoformat(desk.made["end"])
    assert desk.post(desk.url + "/extend", json={"minutes": 15}).status_code == 422  # no key at all
    assert desk.post(desk.url + "/extend", json={"minutes": 15}, headers={"X-Host-Key": "guess"}).status_code == 403
    r = desk.post(desk.url + "/extend", json={"minutes": 15}, headers=desk.host)
    assert datetime.fromisoformat(r.json()["end"]) - before == timedelta(minutes=15)


def test_cannot_extend_into_the_next_booking(desk):
    after = datetime.fromisoformat(desk.made["end"]) + timedelta(minutes=5)
    assert desk.post("/meetings", json={"start": after.isoformat()}).status_code == 200
    assert desk.post(desk.url + "/extend", json={"minutes": 5}, headers=desk.host).status_code == 200
    assert desk.post(desk.url + "/extend", json={"minutes": 5}, headers=desk.host).status_code == 409


def test_new_host_replaces_old_host(desk):
    new = {"X-Host-Key": desk.post(desk.url + "/host", headers=desk.host).json()["new_host_key"]}
    assert desk.post(desk.url + "/extend", json={}, headers=desk.host).status_code == 403
    assert desk.post(desk.url + "/extend", json={}, headers=new).status_code == 200


def test_ended_call_cannot_be_entered(desk):
    assert desk.enter() == 307
    desk.line.busy_deletes = 1  # Zoom is not ready to delete straight away
    assert desk.post(desk.url + "/finish").json()["zoom_link_dead"] is False
    assert desk.enter() == 410 and desk.get(desk.doors[0]).status_code == 410
    desk.check()
    desk.check()
    assert desk.line.ended == 1 and desk.line.deleted == 1  # tried again, then stopped trying
    assert desk.post("/meetings", json={"appointment_id": "a1"}).json()["meeting_id"] != desk.made["meeting_id"]


def test_call_ended_inside_zoom_is_closed_here_too(desk):
    desk.check()
    assert desk.enter() == 307          # not started yet: keep it
    desk.line.live = True
    desk.check()
    desk.line.live = ConnectionDown("no internet")
    desk.check()
    assert desk.enter() == 307          # we could not ask, so do not guess
    desk.line.live = False
    desk.check()
    assert desk.enter() == 410 and desk.line.deleted == 1 and not desk.pool.bookings


def test_blocked_guest_is_out_and_the_other_is_not(desk):
    assert desk.post(desk.url + "/guests/2/block", headers={"X-Host-Key": "guess"}).status_code == 403
    assert desk.post(desk.url + "/guests/2/block", headers=desk.host).status_code == 200
    assert desk.enter(1) == 403 and desk.enter(0) == 307
    assert desk.post(desk.doors[1] + "/files", files={"file": ("a.pdf", b"x")}).status_code == 403
    assert desk.post(desk.url + "/guests/9/block", headers=desk.host).status_code == 404


def test_document_can_be_downloaded_after_the_call(desk, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "FILES_FOLDER", tmp_path / "shared")
    send = lambda name, data: desk.post(desk.doors[0] + "/files", files={"file": (name, data)}).status_code
    assert send("../../report.pdf", b"blood test") == 200
    assert send("virus.exe", b"x") == 415
    assert send("big.pdf", b"x" * (main.MAX_FILE + 1)) == 413
    desk.post(desk.url + "/finish")
    assert send("late.pdf", b"x") == 410
    assert desk.get(desk.url + "/files", headers=desk.host).json() == [
        {"number": 1, "name": "report.pdf", "from": "Patient", "size": 10}]
    got = desk.get(desk.url + "/files/1", headers=desk.host)
    assert got.content == b"blood test" and "report.pdf" in got.headers["content-disposition"]
    assert desk.get(desk.url + "/files/1", headers={"X-Host-Key": "guess"}).status_code == 403
    assert desk.get(desk.url + "/files/2", headers=desk.host).status_code == 404


def test_at_most_five_people(client):
    assert client.post("/meetings", json={"guests": ["a", "b", "c", "d"]}).status_code == 200
    assert client.post("/meetings", json={"guests": ["a", "b", "c", "d", "e"]}).status_code == 422


def test_real_zoom_class_checks_ends_and_deletes():
    seen = []
    deletes = iter([httpx.Response(400, json={"code": 3002, "message": "in progress"}), httpx.Response(204),
                    httpx.Response(404, json={"code": 3001, "message": "does not exist"})])

    def pretend_zoom(request):
        seen.append((request.method, request.url.path, request.content))
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "T", "expires_in": 3599})
        if request.method == "PUT":
            return httpx.Response(204)
        if request.method == "DELETE":
            return next(deletes)
        return httpx.Response(200, json={"id": 987, "status": "started"})

    async def go():
        c = ZoomConnection("zoom-1", "acc", "id", "secret", "a@example.com")
        c.http = httpx.AsyncClient(transport=httpx.MockTransport(pretend_zoom))
        assert await c.is_live("987") is True
        await c.end_meeting("987")
        with pytest.raises(ConnectionDown):  # still in progress, so the caller must try again
            await c.delete_meeting("987")
        await c.delete_meeting("987")        # done
        await c.delete_meeting("987")        # already gone, also fine

    asyncio.run(go())
    assert seen[1][:2] == ("GET", "/v2/meetings/987")
    assert seen[2][:2] == ("PUT", "/v2/meetings/987/status") and json.loads(seen[2][2]) == {"action": "end"}
    assert seen[3][:2] == ("DELETE", "/v2/meetings/987")
