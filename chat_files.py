"""One question: can we download files from Zoom's own meeting chat after the call, without a bot?

Zoom can keep a meeting's chat as a group chat ("continuous meeting chat"). Files sent in the call
should appear in that group chat, and Zoom's chat API can list and download them.

Before the call:   python chat_files.py new
After the call:    python chat_files.py get PASTE_THE_CHANNEL_ID

Uses the ZOOM_1_... account from .env. Extra scopes for that Zoom app:
    team_chat:read:list_user_messages:admin   and   team_chat:read:file:admin
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

from dotenv import load_dotenv

from zoom import ConnectionDown, ZoomConnection

API = "https://api.zoom.us/v2"
FOLDER = Path(__file__).parent / "shared_files"


async def ask(zoom, method, path, **kwargs):
    await zoom.connect()
    return await zoom._send(method, API + path, headers={"Authorization": f"Bearer {zoom.token}"}, **kwargs)


async def new_meeting(zoom):
    """A meeting that starts now, with its chat kept as a group chat."""
    data = await ask(zoom, "POST", f"/users/{zoom.email}/meetings", json={
        "topic": "Chat file test", "type": 2, "duration": 30,
        "start_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "settings": {"waiting_room": True, "continuous_meeting_chat": {"enable": True}}})
    chat = data.get("settings", {}).get("continuous_meeting_chat", {})
    return data["start_url"], data["join_url"], chat.get("channel_id")


async def list_files(zoom, channel_id):
    """Every file sent in that chat yesterday or today (Zoom counts days in UTC, not India time)."""
    found = {}
    today = datetime.now(timezone.utc).date()
    for day in (today - timedelta(days=1), today):
        page = ""
        while True:
            data = await ask(zoom, "GET", f"/chat/users/{zoom.email}/messages", params={
                "to_channel": channel_id, "date": day.isoformat(), "page_size": 50, "next_page_token": page})
            for message in data.get("messages", []):
                for f in message.get("files", []):
                    found[f["file_id"]] = f
            page = data.get("next_page_token")
            if not page:
                break
    for file_id, f in found.items():
        if not f.get("download_url"):  # sometimes Zoom gives only the ID, so ask for the rest
            found[file_id] = await ask(zoom, "GET", f"/chat/files/{file_id}")
    return list(found.values())


async def download(zoom, url):
    """Fetch one file. Our token is only ever shown to Zoom's own addresses."""
    for _ in range(5):
        host = urlparse(url).hostname or ""
        is_zoom = host.endswith((".zoom.us", ".zoom.com")) or host in ("zoom.us", "zoom.com")
        reply = await zoom.http.get(url, headers={"Authorization": f"Bearer {zoom.token}"} if is_zoom else {})
        if not reply.is_redirect:
            break
        url = urljoin(url, reply.headers["location"])
    if reply.status_code != 200 or "text/html" in reply.headers.get("content-type", ""):
        raise ConnectionDown(f"Zoom did not give the file (status {reply.status_code}, "
                             f"type {reply.headers.get('content-type')})")
    return reply.content


async def main(args):
    if args[:1] not in (["new"], ["get"]) or len(args) != (1 if args[0] == "new" else 2):
        sys.exit(__doc__)
    load_dotenv()
    keys = [os.getenv(f"ZOOM_1_{k}") for k in ("ACCOUNT_ID", "CLIENT_ID", "CLIENT_SECRET", "EMAIL")]
    if not all(keys):
        sys.exit("Fill in the four ZOOM_1_... lines in .env first.")
    zoom = ZoomConnection("zoom-1", *keys)
    try:
        if args[0] == "new":
            start, join, channel = await new_meeting(zoom)
            print(f"DOCTOR opens:\n{start}\n\nPATIENT opens:\n{join}\n\nChannel ID: {channel}")
            if not channel:
                print("No channel ID, so the account setting for chat before and after the meeting is probably off.")
            return
        files = await list_files(zoom, args[1])
        print(f"Files found: {len(files)}")
        FOLDER.mkdir(exist_ok=True)
        for n, f in enumerate(files, start=1):
            name = Path(f["file_name"]).name
            try:
                data = await download(zoom, f["download_url"])
            except ConnectionDown as e:
                print(f"  FAILED  {name}: {e}")
                continue
            path = FOLDER / f"{n}-{name}"
            path.write_bytes(data)
            print(f"  SAVED   {path} ({len(data)} bytes)")
    except ConnectionDown as e:
        sys.exit(f"Zoom refused: {e}")
    finally:
        await zoom.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
