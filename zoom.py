"""One "connection" = one Zoom account that can host calls.

Two kinds live here, and the pool can't tell them apart:
  ZoomConnection      talks to the real Zoom
  FakeZoomConnection  pretends, so everything can be tested without Zoom accounts

To add Google Meet or Teams later, write another class with the same six
functions: connect, create_meeting, is_live, end_meeting, delete_meeting and close.
"""
import random
import time
from datetime import datetime, timezone

import httpx


class ConnectionDown(Exception):
    """This connection could not do its job. The pool will try another one."""


class ZoomConnection:
    def __init__(self, name, account_id, client_id, client_secret, email):
        self.name = name
        self.account_id = account_id
        self.login = (client_id, client_secret)
        self.email = email  # the Zoom user who hosts the meetings
        self.token = None
        self.token_ends = 0
        self.http = httpx.AsyncClient(timeout=10)  # opened once, reused for every call

    async def _send(self, method, url, **kwargs):
        try:
            reply = await self.http.request(method, url, **kwargs)
        except httpx.HTTPError as e:
            raise ConnectionDown(f"{self.name}: could not reach Zoom ({type(e).__name__})")
        if reply.is_error:
            if reply.status_code == 401:
                self.token = None  # ask for a fresh token next time
            raise ConnectionDown(f"{self.name}: Zoom said {reply.status_code} {reply.text[:200]}")
        return reply.json() if reply.content else {}  # some replies are empty, which is fine

    async def connect(self):
        """Get a token (a pass that lasts one hour). Does nothing if the pass is still good."""
        if self.token and time.time() < self.token_ends - 60:
            return
        data = await self._send(
            "POST", "https://zoom.us/oauth/token", auth=self.login,
            data={"grant_type": "account_credentials", "account_id": self.account_id})
        self.token = data["access_token"]
        self.token_ends = time.time() + data["expires_in"]

    async def create_meeting(self, topic, start, minutes):
        await self.connect()
        data = await self._send(
            "POST", f"https://api.zoom.us/v2/users/{self.email}/meetings",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "topic": topic,
                "type": 2,  # 2 = a meeting with a start time
                "start_time": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "duration": minutes,
                # The patient waits until the doctor lets them in.
                "settings": {"waiting_room": True, "join_before_host": False},
            })
        return {"meeting_id": str(data["id"]), "patient_url": data["join_url"],
                "doctor_url": data["start_url"]}

    async def is_live(self, meeting_id):
        """Is this call going on right now? Zoom says "started" during a call, else "waiting"."""
        await self.connect()
        data = await self._send(
            "GET", f"https://api.zoom.us/v2/meetings/{meeting_id}",
            headers={"Authorization": f"Bearer {self.token}"})
        return data["status"] == "started"

    async def end_meeting(self, meeting_id):
        """Hang up for everyone in the call."""
        await self.connect()
        await self._send(
            "PUT", f"https://api.zoom.us/v2/meetings/{meeting_id}/status",
            headers={"Authorization": f"Bearer {self.token}"}, json={"action": "end"})

    async def delete_meeting(self, meeting_id):
        """Remove the meeting from Zoom, so its link stops working for everyone.

        Ending is not enough: Zoom keeps an ended meeting's number usable for about 30 days.
        Zoom refuses (error 3002) for a short while after a call ends. The caller tries again.
        """
        await self.connect()
        try:
            await self._send(
                "DELETE", f"https://api.zoom.us/v2/meetings/{meeting_id}",
                headers={"Authorization": f"Bearer {self.token}"})
        except ConnectionDown as e:
            if '"code":3001' not in str(e).replace(" ", ""):  # 3001 = already gone, which is what we want
                raise

    async def close(self):
        await self.http.aclose()


class FakeZoomConnection:
    def __init__(self, name):
        self.name = name

    async def connect(self):
        pass

    async def create_meeting(self, topic, start: datetime, minutes):
        number = str(random.randrange(10**10, 10**11))
        return {"meeting_id": number, "patient_url": f"https://example.com/fake-zoom/join/{number}",
                "doctor_url": f"https://example.com/fake-zoom/start/{number}"}

    async def is_live(self, meeting_id):
        return False

    async def end_meeting(self, meeting_id):
        pass

    async def delete_meeting(self, meeting_id):
        pass

    async def close(self):
        pass
