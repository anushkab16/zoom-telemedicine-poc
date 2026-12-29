"""The pool: holds all the connections and decides whose turn it is."""
from datetime import datetime, timedelta, timezone

from zoom import ConnectionDown


class AllBusy(Exception):
    pass


class AllDown(Exception):
    pass


class Pool:
    def __init__(self, connections):
        self.connections = connections
        self.turn = 0       # position in the list of whoever goes next
        self.bookings = []  # every call we have given out and that is not over yet

    def is_free(self, connection, start, end):
        """Free = no booking on this connection overlaps the time we want."""
        return not any(
            b["connection"] == connection.name and b["start"] < end and start < b["end"]
            for b in self.bookings)

    async def book(self, topic, start, minutes):
        end = start + timedelta(minutes=minutes)
        now = datetime.now(timezone.utc)
        self.bookings = [b for b in self.bookings if b["end"] > now]  # forget finished calls

        count = len(self.connections)
        first = self.turn
        problems = []
        for step in range(count):
            position = (first + step) % count  # % makes it wrap: 0, 1, 0, 1, ...
            connection = self.connections[position]
            if not self.is_free(connection, start, end):
                continue  # busy, so try the next one

            # Reserve it BEFORE talking to Zoom, so nobody else can grab it while we wait.
            booking = {"connection": connection.name, "start": start, "end": end}
            self.bookings.append(booking)
            self.turn = (position + 1) % count
            try:
                booking.update(await connection.create_meeting(topic, start, minutes))
                return booking
            except ConnectionDown as e:
                self._remove(booking)
                problems.append(str(e))  # this one is broken, so try the next one
            except BaseException:
                self._remove(booking)
                raise

        if problems:
            raise AllDown("; ".join(problems))
        raise AllBusy()

    def extend(self, booking, minutes):
        """Give a call more time. False if someone else has booked this connection next."""
        new_end = booking["end"] + timedelta(minutes=minutes)
        clash = any(
            b is not booking and b["connection"] == booking["connection"]
            and b["start"] < new_end and booking["start"] < b["end"]
            for b in self.bookings)
        if not clash:
            booking["end"] = new_end
        return not clash

    def finish(self, meeting_id):
        """The call is over: free its connection. False if we don't know that meeting."""
        for booking in self.bookings:
            if booking.get("meeting_id") == meeting_id:
                self._remove(booking)
                return True
        return False

    def _remove(self, booking):
        self.bookings = [b for b in self.bookings if b is not booking]
