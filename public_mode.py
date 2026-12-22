"""Settings and limits for running the app on the internet.

With MEDHELP_PUBLIC=1 the app only answers questions about the launch library. Visitors can look up
other products and get their official PDF, but not import or upload, and questions are limited per visitor. Without it
(the default, for your own computer) nothing is restricted.
"""
import collections
import hashlib
import os
import secrets
import threading
import time


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


ENABLED = _flag("MEDHELP_PUBLIC")
# Gemini's free tier may use what people type to improve Google's products, so it is off by default here.
PROVIDERS = [p.strip() for p in os.environ.get("MEDHELP_PUBLIC_PROVIDERS", "claude").split(",") if p.strip()]
QUESTIONS_PER_HOUR = int(os.environ.get("MEDHELP_QUESTIONS_PER_HOUR", "10"))
QUESTIONS_PER_DAY = int(os.environ.get("MEDHELP_QUESTIONS_PER_DAY", "30"))
# The header in which the host passes the visitor's address (Fly.io: 'Fly-Client-IP'). Only set it to
# one the host itself writes: visitors can put anything in other headers and would dodge the limit.
CLIENT_IP_HEADER = os.environ.get("MEDHELP_CLIENT_IP_HEADER", "").strip()

# Endpoints that change the library or start long jobs. In public mode they do not exist.
PRIVATE_ENDPOINTS = {"fetch_monograph", "upload_pdf", "job_status", "usage"}


class VisitorLimit:
    """Counts questions per visitor, in memory only. Addresses are kept as salted hashes, and the salt
    changes at every restart, so nothing here can identify a visitor later.

    Counts are per process: run the app with one worker process (threads are fine)."""

    def __init__(self, per_hour: int, per_day: int, clock=time.time):
        self.per_hour, self.per_day, self.clock = per_hour, per_day, clock
        self._salt = secrets.token_bytes(16)
        self._seen: dict[str, collections.deque] = {}
        self._lock = threading.Lock()

    def try_question(self, address: str) -> int:
        """Count one question. Returns 0 if allowed, else how many seconds until the next one is."""
        key = hashlib.sha256(self._salt + address.encode()).hexdigest()
        now = self.clock()
        with self._lock:
            if len(self._seen) > 5000:
                self._seen = {k: times for k, times in self._seen.items() if times and now - times[-1] < 86400}
            times = self._seen.setdefault(key, collections.deque())
            while times and now - times[0] >= 86400:
                times.popleft()
            if len(times) >= self.per_day:
                return int(86400 - (now - times[0])) + 1
            last_hour = [t for t in times if now - t < 3600]
            if len(last_hour) >= self.per_hour:
                return int(3600 - (now - last_hour[0])) + 1
            times.append(now)
            return 0


visitor_limit = VisitorLimit(QUESTIONS_PER_HOUR, QUESTIONS_PER_DAY)
# Searches cost nothing, but each one asks Health Canada's website, which shouldn't be flooded.
search_limit = VisitorLimit(60, 300)


def client_address(request) -> str:
    if CLIENT_IP_HEADER and request.headers.get(CLIENT_IP_HEADER):
        return request.headers[CLIENT_IP_HEADER].strip()
    return request.remote_addr or "unknown"
