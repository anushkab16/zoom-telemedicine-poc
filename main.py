"""Video meeting pool + telemedicine host controls. Run it with:  uvicorn main:app --reload --port 8001"""
import asyncio
import html
import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, StringConstraints

from calls import Call
from pool import AllBusy, AllDown, Pool
from zoom import ConnectionDown, FakeZoomConnection, ZoomConnection

load_dotenv()
log = logging.getLogger("uvicorn.error")
INDIA = timezone(timedelta(hours=5, minutes=30))
CHECK_EVERY = 10  # seconds between asking Zoom "is this call still going?"
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8001")  # the address guests can reach us on
FILES_FOLDER = Path(__file__).parent / "shared_files"          # an AWS bucket later
ALLOWED_FILES = {".pdf", ".jpg", ".jpeg", ".png"}
MAX_FILE = 10 * 1024 * 1024  # 10 MB


def load_connections():
    """Fake connections unless .env says VIDEO_MODE=real."""
    if os.getenv("VIDEO_MODE", "fake") != "real":
        return [FakeZoomConnection("zoom-1"), FakeZoomConnection("zoom-2")]

    connections = []
    n = 1
    while os.getenv(f"ZOOM_{n}_ACCOUNT_ID"):  # add ZOOM_3_... to .env and it joins the pool
        keys = [f"ZOOM_{n}_{part}" for part in ("ACCOUNT_ID", "CLIENT_ID", "CLIENT_SECRET", "EMAIL")]
        missing = [k for k in keys if not os.getenv(k)]
        if missing:
            raise RuntimeError(f"Missing in .env: {', '.join(missing)}")
        connections.append(ZoomConnection(f"zoom-{n}", *[os.getenv(k) for k in keys]))
        n += 1
    if not connections:
        raise RuntimeError("VIDEO_MODE is real but ZOOM_1_ACCOUNT_ID is empty in .env")
    return connections


def connection_of(call):
    return next(c for c in app.state.pool.connections if c.name == call.booking["connection"])


# ---------- ending a call, and making sure nobody can come back ----------

async def close_call(call):
    """Hang up, free the line, and kill the link."""
    call.ended = True  # first, so our own links stop working even if Zoom is slow
    meeting_id = call.booking["meeting_id"]
    app.state.pool.finish(meeting_id)
    try:
        await connection_of(call).end_meeting(meeting_id)
    except ConnectionDown as e:
        log.info("Zoom did not end the call (normal if it never started or was already over): %s", e)
    await delete_from_zoom(call)


async def delete_from_zoom(call):
    try:
        await connection_of(call).delete_meeting(call.booking["meeting_id"])
        call.deleted = True
        log.info("Meeting deleted in Zoom, its link is dead")
    except ConnectionDown as e:
        if not call.warned:  # say it once, not every 10 seconds
            log.warning("Zoom has not deleted the meeting yet, will keep trying: %s", e)
            call.warned = True


async def check_calls():
    """Runs every 10 seconds. Three jobs, one per "if"."""
    now = datetime.now(INDIA)
    for call in list(app.state.calls.values()):
        if call.ended:
            if not call.deleted:
                await delete_from_zoom(call)  # 1. Zoom was not ready to delete it, so try again
            continue
        if call.booking["end"] <= now:
            log.info("Time is up and the host did not extend")
            await close_call(call)            # 2. time is up
            continue
        if call.booking["start"] > now:
            continue
        try:
            live = await connection_of(call).is_live(call.booking["meeting_id"])
        except ConnectionDown as e:
            log.warning("Could not check a call: %s", e)
            continue
        if live:
            call.was_live = True
        elif call.was_live:
            log.info("The host ended the call inside Zoom")
            await close_call(call)            # 3. it was going and has stopped


async def keep_checking():
    while True:
        await asyncio.sleep(CHECK_EVERY)
        try:
            await check_calls()
        except Exception:  # one bad round must not stop the checker, or calls would never be ended
            log.exception("Checking the calls failed, trying again in %s seconds", CHECK_EVERY)


@asynccontextmanager
async def lifespan(app):
    """Runs once when the server starts (before yield) and once when it stops (after)."""
    app.state.pool = Pool(load_connections())
    app.state.calls = {}  # meeting_id -> Call, kept after the call so its files can be fetched
    for c in app.state.pool.connections:
        try:
            await c.connect()
            log.info("%s is ready (%s)", c.name, type(c).__name__)
        except ConnectionDown as e:
            log.warning("NOT READY: %s", e)
    checker = asyncio.create_task(keep_checking())  # runs in the background
    yield
    checker.cancel()
    for c in app.state.pool.connections:
        await c.close()


app = FastAPI(title="Telemedicine calls on Zoom", lifespan=lifespan)
# Browsers block a page from calling another address unless that address allows it.
# This allows the Angular portal.
app.add_middleware(
    CORSMiddleware, allow_origins=["http://localhost:4200"],
    allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-Host-Key"])


# ---------- creating a call ----------

class MeetingIn(BaseModel):
    topic: str = "Telemedicine consultation"  # Zoom sees this, so no patient names here
    start: datetime | None = None             # empty = right now
    minutes: int = Field(30, ge=1, le=240)
    appointment_id: str | None = None         # same appointment = same meeting
    # Doctor + at most 4 guests = 5 people. Use roles, not real names.
    guests: list[Annotated[str, StringConstraints(min_length=1, max_length=40)]] = Field(
        ["Patient"], min_length=1, max_length=4)


def for_host(call):
    """What the doctor's side gets. The plain Zoom link for patients is left out on purpose."""
    b = call.booking
    return {
        "meeting_id": b["meeting_id"], "connection": b["connection"], "start": b["start"], "end": b["end"],
        "doctor_url": b["doctor_url"], "host_key": call.host_key,
        "guests": [{"number": g["number"], "name": g["name"], "blocked": g["blocked"],
                    "join_link": f"{PUBLIC_URL}/join/{g['token']}"} for g in call.guests]}


@app.post("/meetings")
async def create_meeting(body: MeetingIn):
    """The one URL. Each call gets the next free connection."""
    now = datetime.now(INDIA)
    start = body.start or now
    if start.tzinfo is None:
        start = start.replace(tzinfo=INDIA)  # a time without a zone means India time
    if start < now - timedelta(minutes=1):
        raise HTTPException(422, "The start time is in the past.")
    if body.appointment_id:
        for call in app.state.calls.values():
            if call.booking["appointment_id"] == body.appointment_id and not call.ended:
                return for_host(call)  # this appointment already has a meeting, so give the same one
    try:
        booking = await app.state.pool.book(body.topic, start, body.minutes)
    except AllBusy:
        raise HTTPException(503, "All video connections are busy at that time.")
    except AllDown as e:
        log.error("No connection worked: %s", e)
        raise HTTPException(502, "The video service is not working right now.")
    booking["appointment_id"] = body.appointment_id
    call = app.state.calls[booking["meeting_id"]] = Call(booking, body.guests)
    return for_host(call)


# ---------- things only the host may do ----------

def find_call(meeting_id):
    call = app.state.calls.get(meeting_id)
    if not call:
        raise HTTPException(404, "No meeting with that ID.")
    return call


def host_only(meeting_id, key):
    """The guard at the door: no correct host key, no entry."""
    call = find_call(meeting_id)
    if not call.is_host(key):
        raise HTTPException(403, "Only the host can do this.")
    return call


def still_on(call):
    if call.ended:
        raise HTTPException(409, "This call is already over.")


class ExtendIn(BaseModel):
    minutes: int = Field(15, ge=1, le=60)


@app.post("/meetings/{meeting_id}/extend")
async def extend(meeting_id: str, body: ExtendIn, x_host_key: Annotated[str, Header()]):
    call = host_only(meeting_id, x_host_key)
    still_on(call)
    if not app.state.pool.extend(call.booking, body.minutes):
        raise HTTPException(409, "Cannot extend: this line is booked for another call after this one.")
    return {"meeting_id": meeting_id, "end": call.booking["end"]}


@app.post("/meetings/{meeting_id}/host")
async def change_host(meeting_id: str, x_host_key: Annotated[str, Header()]):
    """Our half of "make someone else host". The other half is the Make Host click inside Zoom."""
    call = host_only(meeting_id, x_host_key)
    still_on(call)
    return {"meeting_id": meeting_id, "new_host_key": call.hand_over()}


@app.post("/meetings/{meeting_id}/guests/{number}/block")
async def block(meeting_id: str, number: int, x_host_key: Annotated[str, Header()]):
    """Kill one guest's link. If they are already in the call, the host also clicks Remove in Zoom."""
    call = host_only(meeting_id, x_host_key)
    guest = next((g for g in call.guests if g["number"] == number), None)
    if not guest:
        raise HTTPException(404, "No guest with that number.")
    guest["blocked"] = True
    return {"guest": guest["name"], "blocked": True,
            "still_to_do": "If they are in the call now, click Remove next to their name in Zoom."}


@app.get("/meetings/{meeting_id}/files")
async def list_files(meeting_id: str, x_host_key: Annotated[str, Header()]):
    """Works during the call and after it."""
    call = host_only(meeting_id, x_host_key)
    return [{"number": n, "name": f["name"], "from": f["from"], "size": f["size"]}
            for n, f in enumerate(call.files, start=1)]


@app.get("/meetings/{meeting_id}/files/{number}")
async def download_file(meeting_id: str, number: int, x_host_key: Annotated[str, Header()]):
    call = host_only(meeting_id, x_host_key)
    if not 1 <= number <= len(call.files):
        raise HTTPException(404, "No file with that number.")
    f = call.files[number - 1]
    return FileResponse(f["path"], filename=f["name"], media_type="application/octet-stream")


@app.post("/meetings/{meeting_id}/finish")
async def finish_meeting(meeting_id: str):
    """The portal's End call button uses this. It does not ask for the host key yet (see the notes)."""
    call = find_call(meeting_id)
    if not call.ended:
        await close_call(call)
    return {"meeting_id": meeting_id, "status": "finished", "zoom_link_dead": call.deleted}


# ---------- the guest's side: their own link ----------

def page(title, body, status=200):
    return HTMLResponse(
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{title}</title><body style='font:18px sans-serif;max-width:480px;margin:40px auto;padding:0 16px'>"
        f"<h2>{title}</h2>{body}", status, headers={"Cache-Control": "no-store"})


def open_door(token):
    """Returns (call, guest, None) if this link may be used, or (None, None, a page saying why not)."""
    for call in app.state.calls.values():
        for guest in call.guests:
            if secrets.compare_digest(guest["token"].encode(), token.encode()):
                if guest["blocked"]:
                    return None, None, page("You cannot join this call", "<p>Please contact the hospital.</p>", 403)
                if call.ended or call.booking["end"] <= datetime.now(INDIA):
                    return None, None, page("This consultation has ended", "<p>This link no longer works.</p>", 410)
                return call, guest, None
    return None, None, page("Link not found", "<p>Please check the link you were sent.</p>", 404)


@app.get("/join/{token}")
async def join_page(token: str):
    call, guest, refused = open_door(token)
    if refused:
        return refused
    return page("Your consultation", f"""
        <p>You are joining as: {html.escape(guest['name'])}</p>
        <p><a href="/join/{token}/enter" target="_blank" rel="noreferrer">Join the call</a></p>
        <h3>Send a document to the doctor</h3>
        <form method="post" action="/join/{token}/files" enctype="multipart/form-data">
          <input type="file" name="file" accept="{','.join(sorted(ALLOWED_FILES))}" required>
          <button>Send</button>
        </form><p>PDF or photo, up to 10 MB.</p>""")


@app.get("/join/{token}/enter")
async def enter(token: str):
    call, guest, refused = open_door(token)
    return refused or RedirectResponse(call.booking["patient_url"], headers={"Cache-Control": "no-store"})


@app.post("/join/{token}/files")
async def send_file(token: str, file: UploadFile):
    call, guest, refused = open_door(token)
    if refused:
        return refused
    back = f'<p><a href="/join/{token}">Go back</a></p>'
    name = Path(file.filename or "").name
    ending = Path(name).suffix.lower()
    if ending not in ALLOWED_FILES:
        return page("Only PDF, JPG or PNG files", back, 415)
    data = await file.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        return page("That file is too big", "<p>The limit is 10 MB.</p>" + back, 413)
    FILES_FOLDER.mkdir(exist_ok=True)
    path = FILES_FOLDER / (secrets.token_hex(16) + ending)  # never save under a name a stranger chose
    path.write_bytes(data)
    call.files.append({"name": name, "from": guest["name"], "size": len(data), "path": path})
    return page("Sent to the doctor", back)


@app.get("/connections")
async def connections():
    """Who is busy right now, and whose turn is next."""
    pool = app.state.pool
    now = datetime.now(INDIA)
    return {
        "next_turn": pool.connections[pool.turn].name,
        "connections": [
            {"name": c.name, "busy_now": not pool.is_free(c, now, now + timedelta(seconds=1)),
             "bookings": sum(b["connection"] == c.name and b["end"] > now for b in pool.bookings)}
            for c in pool.connections],
    }
