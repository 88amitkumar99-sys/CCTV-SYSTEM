"""Panel password, login sessions and "forgot password".

* The password is optional. It is offered on the very first Setup and can be changed later on /security.
* Only the pages that can change something or play recordings are protected (Setup, Download Recording,
  Security and the APIs behind them). Home and Live Logs stay open.
* A session ends after a period without activity (30 min / 1 h / 3 h / custom). While a protected page is open in a
  browser it keeps the session alive by itself, so nobody is logged out in the middle of work.
* Forgot password: a 6 digit code is sent to the Telegram bot of the alerts. Without Telegram the password is removed
  from the Pi with:  docker exec CCTV-SYSTEM python -m app.resetpw
"""
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time

from . import config
from .util import atomic_write_json, read_json

log = logging.getLogger("auth")

COOKIE = "cctv_session"
MIN_SESSION_MIN = 5
MAX_SESSION_MIN = 7 * 24 * 60
DEFAULT_SESSION_MIN = 60
MIN_PASSWORD_LEN = 4

RESET_CODE_TTL = 10 * 60
RESET_MAX_TRIES = 5
LOGIN_FAILS_BEFORE_LOCK = 5
LOCK_SECONDS = 60


def _hash(password, salt, kind="scrypt"):
    pw = password.encode("utf-8")
    if kind == "scrypt":
        return hashlib.scrypt(pw, salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()
    return hashlib.pbkdf2_hmac("sha256", pw, salt, 200_000, 32).hex()


def clamp_minutes(value):
    try:
        m = int(value)
    except (TypeError, ValueError):
        raise ValueError("Please enter the session time in minutes")
    if not MIN_SESSION_MIN <= m <= MAX_SESSION_MIN:
        raise ValueError(f"Session time must be between {MIN_SESSION_MIN} minutes and 7 days")
    return m


class Auth:
    def __init__(self, path=None):
        self.path = path or config.AUTH_PATH
        self._lock = threading.RLock()
        self._sessions = {}                 # token -> last activity (epoch seconds)
        self._mtime = None
        self._fails = {}                    # ip -> (count, locked_until)
        self._reset = None                  # {"hash", "expires", "tries"}
        self._data = {}
        self._mtime = None
        self.reload()

    # ------------------------------------------------------------- state
    def _refresh(self):
        """Pick up changes made from outside (python -m app.resetpw)."""
        try:
            m = os.path.getmtime(self.path)
        except OSError:
            m = None
        if m != self._mtime:
            self.reload()

    def enabled(self):
        self._refresh()
        return bool(self._data.get("hash"))

    def session_minutes(self):
        return int(self._data.get("session_minutes") or DEFAULT_SESSION_MIN)

    def _save(self):
        atomic_write_json(self.path, self._data)
        try:
            self._mtime = os.path.getmtime(self.path)
        except OSError:
            self._mtime = None

    def reload(self):
        with self._lock:
            self._data = read_json(self.path, {}) or {}
            try:
                self._mtime = os.path.getmtime(self.path)
            except OSError:
                self._mtime = None
            if not self._data.get("hash"):
                self._sessions.clear()

    # ------------------------------------------------------------- password
    @staticmethod
    def check_new_password(password):
        if len(password or "") < MIN_PASSWORD_LEN:
            raise ValueError(f"The password needs at least {MIN_PASSWORD_LEN} characters")

    def set_password(self, password, session_minutes=None):
        self.check_new_password(password)
        minutes = clamp_minutes(session_minutes) if session_minutes is not None else self.session_minutes()
        salt = secrets.token_bytes(16)
        kind = "scrypt"
        try:
            digest = _hash(password, salt, kind)
        except (AttributeError, ValueError):            # OpenSSL without scrypt
            kind = "pbkdf2"
            digest = _hash(password, salt, kind)
        with self._lock:
            self._data.update(hash=digest, salt=salt.hex(), kind=kind, session_minutes=minutes,
                              updated=time.time())
            self._save()
            self._sessions.clear()                      # everybody has to log in again

    def verify(self, password):
        with self._lock:
            d = dict(self._data)
        if not d.get("hash"):
            return False
        try:
            got = _hash(password or "", bytes.fromhex(d["salt"]), d.get("kind", "scrypt"))
        except (AttributeError, ValueError):
            return False
        return hmac.compare_digest(got, d["hash"])

    def set_session_minutes(self, minutes):
        minutes = clamp_minutes(minutes)
        with self._lock:
            self._data["session_minutes"] = minutes
            self._save()
        return minutes

    def disable(self):
        with self._lock:
            self._data = {"session_minutes": self.session_minutes()}
            self._save()
            self._sessions.clear()
            self._reset = None

    # ------------------------------------------------------------- login throttle
    def locked_for(self, ip):
        with self._lock:
            n, until = self._fails.get(ip, (0, 0))
            return max(0, int(until - time.time())) if until else 0

    def _fail(self, ip):
        n, until = self._fails.get(ip, (0, 0))
        n += 1
        until = time.time() + LOCK_SECONDS * (n - LOGIN_FAILS_BEFORE_LOCK + 1) if n >= LOGIN_FAILS_BEFORE_LOCK else 0
        self._fails[ip] = (n, min(until, time.time() + 15 * 60) if until else 0)

    # ------------------------------------------------------------- sessions
    def login(self, password, ip="?"):
        """Returns a session token, or raises PermissionError(message)."""
        wait = self.locked_for(ip)
        if wait:
            raise PermissionError(f"Too many wrong passwords. Try again in {wait} seconds.")
        if not self.verify(password):
            with self._lock:
                self._fail(ip)
            raise PermissionError("Wrong password")
        with self._lock:
            self._fails.pop(ip, None)
            return self._new_session()

    def _new_session(self):
        token = secrets.token_urlsafe(32)
        self._sessions[token] = time.time()
        self._purge()
        return token

    def _purge(self):
        limit = time.time() - self.session_minutes() * 60
        for t in [t for t, last in self._sessions.items() if last < limit]:
            del self._sessions[t]

    def valid(self, token, touch=True):
        """True when the token is a live session. A valid check renews it (sliding timeout)."""
        if not token:
            return False
        with self._lock:
            last = self._sessions.get(token)
            if last is None:
                return False
            if time.time() - last > self.session_minutes() * 60:
                del self._sessions[token]
                return False
            if touch:
                self._sessions[token] = time.time()
            return True

    def logout(self, token):
        with self._lock:
            self._sessions.pop(token, None)

    def new_session_after_change(self):
        with self._lock:
            return self._new_session()

    # ------------------------------------------------------------- forgot password
    def start_reset(self):
        """Create a code. The caller delivers it (Telegram). Returns the plain code."""
        code = f"{secrets.randbelow(1_000_000):06d}"
        with self._lock:
            self._reset = {"hash": hashlib.sha256(code.encode()).hexdigest(), "expires": time.time() + RESET_CODE_TTL,
                           "tries": 0}
        return code

    def finish_reset(self, code, new_password):
        self.check_new_password(new_password)
        with self._lock:
            r = self._reset
            if not r or time.time() > r["expires"]:
                self._reset = None
                raise PermissionError("The code has expired. Ask for a new code.")
            r["tries"] += 1
            if r["tries"] > RESET_MAX_TRIES:
                self._reset = None
                raise PermissionError("Too many wrong codes. Ask for a new code.")
            ok = hmac.compare_digest(hashlib.sha256((code or "").strip().encode()).hexdigest(), r["hash"])
            if not ok:
                raise PermissionError("Wrong code")
            self._reset = None
        self.set_password(new_password)
