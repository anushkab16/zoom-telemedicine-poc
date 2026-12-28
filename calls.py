"""Everything we remember about one consultation: who the host is, who the guests are, what files came in.

The host key is a long secret. Whoever holds it is "the host" for our server.
Each guest gets their own secret link, so one guest can be blocked without touching the others.
Kept in memory, so a restart forgets it (fine for a proof of concept).
"""
import secrets


class Call:
    def __init__(self, booking, guest_names):
        self.booking = booking  # the same record the pool holds: connection, start, end, meeting_id...
        self.host_key = secrets.token_urlsafe(24)
        self.guests = [
            {"number": n, "name": name, "token": secrets.token_urlsafe(24), "blocked": False}
            for n, name in enumerate(guest_names, start=1)]
        self.files = []
        self.was_live = False   # has Zoom ever told us this call is going on?
        self.ended = False      # over: nobody may enter through our links any more
        self.deleted = False    # Zoom has confirmed that its own link is dead too
        self.warned = False

    def is_host(self, key):
        return secrets.compare_digest(self.host_key.encode(), key.encode())

    def hand_over(self):
        """Make a new host key. The old one stops working at once."""
        self.host_key = secrets.token_urlsafe(24)
        return self.host_key
