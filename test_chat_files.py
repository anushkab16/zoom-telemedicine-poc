"""Run with:  python -m pytest -q     (never touches the real Zoom)"""
import asyncio

import httpx

import chat_files
from zoom import ZoomConnection


def test_files_are_listed_and_downloaded():
    token_seen_by = {}

    def pretend_zoom(r):
        token_seen_by[r.url.host] = "authorization" in r.headers
        path = r.url.path
        if path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "T", "expires_in": 3599})
        if path.endswith("/messages"):
            assert r.url.params["to_channel"] == "C"
            if r.url.params["next_page_token"]:
                return httpx.Response(200, json={"messages": [{"files": [{"file_id": "2"}]}]})
            return httpx.Response(200, json={"next_page_token": "more", "messages": [
                {"message": "hello"},
                {"files": [{"file_id": "1", "file_name": "a.png", "download_url": "https://zoom.us/file/1"}]}]})
        if path == "/v2/chat/files/2":
            return httpx.Response(200, json={"file_id": "2", "file_name": "b.pdf", "download_url": "https://zoom.us/file/2"})
        if r.url.host == "zoom.us":
            return httpx.Response(302, headers={"location": "https://storage.example.com" + path})
        return httpx.Response(200, content=b"data", headers={"content-type": "application/octet-stream"})

    async def go():
        z = ZoomConnection("zoom-1", "acc", "id", "secret", "a@example.com")
        z.http = httpx.AsyncClient(transport=httpx.MockTransport(pretend_zoom))
        files = await chat_files.list_files(z, "C")
        return [f["file_name"] for f in files], await chat_files.download(z, files[0]["download_url"])

    assert asyncio.run(go()) == (["a.png", "b.pdf"], b"data")
    assert token_seen_by["zoom.us"] and not token_seen_by["storage.example.com"]
