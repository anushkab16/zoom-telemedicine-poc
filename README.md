# Telemedicine calls on Zoom (proof of concept)

A small FastAPI server that hands out Zoom meetings from a pool of accounts and gives the doctor host controls.
Tested against a pretend Zoom. The tests on real Zoom accounts are still to be done.

## Run it

    python3 -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
    cp env.example .env
    uvicorn main:app --reload --port 8001

Then open http://localhost:8001/docs. `VIDEO_MODE=fake` in `.env` uses a pretend Zoom, `real` uses the accounts you fill in.

Run the tests with `python -m pytest -q`.

## Files

| File | What it does |
| --- | --- |
| `main.py` | The endpoints: create, extend, change host, block, finish, documents |
| `calls.py` | What we remember about one call: host key, guests, files |
| `pool.py` | Picks the next free Zoom account (round robin) |
| `zoom.py` | Talks to Zoom |
| `chat_files.py` | Test script: download files from Zoom's meeting chat after a call |

## Limits

- No login yet, so run it on a test laptop only, with made-up files.
- Calls are kept in memory. A restart forgets them.
- Never commit `.env`. It holds the Zoom secrets.
