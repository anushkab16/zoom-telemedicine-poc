"""Video meeting pool. Run it with:  uvicorn main:app --reload --port 8001"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from pool import AllBusy, AllDown, Pool
from zoom import ConnectionDown, FakeZoomConnection, ZoomConnection

load_dotenv()
log = logging.getLogger("uvicorn.error")
INDIA = timezone(timedelta(hours=5, minutes=30))
CHECK_EVERY = 10  # seconds between asking Zoom "is this call still going?"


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


def connection_of(booking):
    return next(c for c in app.state.pool.connections if c.name == booking["connection"])


async def check_calls():
    """Ask Zoom about every current call. A call that was going and has stopped frees its connection."""
    pool = app.state.pool
    now = datetime.now(INDIA)
    for b in list(pool.bookings):
        if "meeting_id" not in b or b["start"] > now:
            continue
        try:
            live = await connection_of(b).is_live(b["meeting_id"])
        except Exception as e:
            if not b.get("warned"):  # say it once per call, not every 10 seconds
                log.warning("Could not check a call: %s", e)
                b["warned"] = True
            continue
        if live:
            b["was_live"] = True
            b["end"] = max(b["end"], now + timedelta(minutes=1))  # a long call keeps its line
        elif b.get("was_live"):
            pool.finish(b["meeting_id"])
            log.info("Call ended in Zoom, so %s is free again", b["connection"])


async def keep_checking():
    while True:
        await asyncio.sleep(CHECK_EVERY)
        await check_calls()


@asynccontextmanager
async def lifespan(app):
    """Runs once when the server starts (before yield) and once when it stops (after)."""
    app.state.pool = Pool(load_connections())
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


app = FastAPI(title="Video meeting pool", lifespan=lifespan)
# Browsers block a page from calling another address unless that address allows it.
# This allows the Angular portal.
app.add_middleware(
    CORSMiddleware, allow_origins=["http://localhost:4200"],
    allow_methods=["POST"], allow_headers=["Content-Type"])


class MeetingIn(BaseModel):
    topic: str = "Telemedicine consultation"  # Zoom sees this, so no patient names here
    start: datetime | None = None             # empty = right now
    minutes: int = Field(30, ge=1, le=240)
    appointment_id: str | None = None         # same appointment = same meeting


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
        for b in app.state.pool.bookings:
            if b.get("appointment_id") == body.appointment_id and b["end"] > now:
                return b  # this appointment already has a meeting, so give the same one
    try:
        booking = await app.state.pool.book(body.topic, start, body.minutes)
        booking["appointment_id"] = body.appointment_id
        return booking
    except AllBusy:
        raise HTTPException(503, "All video connections are busy at that time.")
    except AllDown as e:
        log.error("No connection worked: %s", e)
        raise HTTPException(502, "The video service is not working right now.")


@app.post("/meetings/{meeting_id}/finish")
async def finish_meeting(meeting_id: str):
    """The End call button uses this: hang up in Zoom, then free the connection."""
    pool = app.state.pool
    booking = next((b for b in pool.bookings if b.get("meeting_id") == meeting_id), None)
    if not booking:
        raise HTTPException(404, "No active meeting with that ID.")
    try:
        await connection_of(booking).end_meeting(meeting_id)
    except ConnectionDown as e:
        log.warning("Freed the line, but Zoom did not end the call (normal if it never started): %s", e)
    pool.finish(meeting_id)
    return {"meeting_id": meeting_id, "status": "finished"}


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
