"""Google Drive upload without Google client libraries.

Authorisation uses Google's "limited-input device" OAuth flow, which is ideal for a headless Pi:
  1. the user enters Client ID + Client Secret (OAuth client of type "TVs and Limited Input devices"),
  2. the panel shows a short code + google.com/device link,
  3. the user approves on any phone / PC, the panel stores the refresh token.
Only the narrow `drive.file` scope is used (the app can only see files / folders it created itself).
"""
import os
import threading
import time

import requests

from ..util import mask
from .transfer import FileSlice

SCOPE = "https://www.googleapis.com/auth/drive.file"
DEVICE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
CHUNK = 4 * 1024 * 1024          # multiple of 256 KiB, as required by Drive


class DriveError(Exception):
    def __init__(self, msg, fatal=False):
        super().__init__(msg)
        self.fatal = fatal


# ------------------------------------------------------------------ device authorisation
class DeviceAuth:
    """Holds one in-progress device authorisation (in memory only)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.state = {"status": "idle"}

    def start(self, client_id, client_secret, on_token):
        if not client_id or not client_secret:
            raise DriveError("Client ID and Client Secret are required", fatal=True)
        try:
            r = requests.post(DEVICE_URL, data={"client_id": client_id, "scope": SCOPE}, timeout=20)
            j = r.json()
        except (requests.RequestException, ValueError) as e:
            raise DriveError(mask(e))
        if "device_code" not in j:
            raise DriveError(j.get("error_description") or j.get("error") or "Google refused the request",
                             fatal=True)
        with self._lock:
            self.state = {
                "status": "waiting",
                "user_code": j["user_code"],
                "verification_url": j.get("verification_url") or j.get("verification_uri"),
                "expires_at": time.time() + int(j.get("expires_in", 1800)),
            }
        t = threading.Thread(target=self._poll, daemon=True,
                             args=(client_id, client_secret, j["device_code"], int(j.get("interval", 5)), on_token))
        t.start()
        return self.status()

    def _set(self, **kw):
        with self._lock:
            self.state.update(kw)

    def _poll(self, client_id, client_secret, device_code, interval, on_token):
        while True:
            with self._lock:
                if self.state.get("status") != "waiting":
                    return
                if time.time() > self.state["expires_at"]:
                    self.state = {"status": "error", "message": "The code expired. Start again."}
                    return
            time.sleep(interval)
            try:
                r = requests.post(TOKEN_URL, data={
                    "client_id": client_id, "client_secret": client_secret, "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}, timeout=20)
                j = r.json()
            except (requests.RequestException, ValueError):
                continue
            err = j.get("error")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            if err:
                self._set(status="error", message=j.get("error_description") or err)
                return
            if j.get("refresh_token"):
                try:
                    on_token(j["refresh_token"], j.get("access_token"), int(j.get("expires_in", 3000)))
                except Exception as e:  # noqa: BLE001
                    self._set(status="error", message=str(e))
                    return
                self._set(status="connected")
                return
            self._set(status="error", message="Google did not return a refresh token. Remove the app from "
                                              "your Google account permissions and try again.")
            return

    def status(self):
        with self._lock:
            return dict(self.state)

    def reset(self):
        with self._lock:
            self.state = {"status": "idle"}


device_auth = DeviceAuth()


# ------------------------------------------------------------------ access tokens
class _TokenCache:
    def __init__(self):
        self.token = None
        self.expires = 0
        self.key = None

    def get(self, gd):
        key = (gd.get("client_id"), gd.get("refresh_token"))
        if self.token and self.key == key and time.time() < self.expires - 60:
            return self.token
        if not gd.get("refresh_token"):
            raise DriveError("Google Drive is not authorised yet", fatal=True)
        try:
            r = requests.post(TOKEN_URL, data={
                "client_id": gd["client_id"], "client_secret": gd["client_secret"],
                "refresh_token": gd["refresh_token"], "grant_type": "refresh_token"}, timeout=20)
            j = r.json()
        except (requests.RequestException, ValueError) as e:
            raise DriveError(mask(e))
        if "access_token" not in j:
            raise DriveError(j.get("error_description") or j.get("error") or "token refresh failed",
                             fatal=j.get("error") in ("invalid_grant", "invalid_client"))
        self.token, self.key = j["access_token"], key
        self.expires = time.time() + int(j.get("expires_in", 3000))
        return self.token

    def set(self, gd, token, expires_in):
        self.token, self.key = token, (gd.get("client_id"), gd.get("refresh_token"))
        self.expires = time.time() + expires_in

    def clear(self):
        self.token = None


tokens = _TokenCache()


def _headers(gd):
    return {"Authorization": f"Bearer {tokens.get(gd)}"}


def _req(method, url, gd, **kw):
    kw.setdefault("timeout", 30)
    try:
        r = requests.request(method, url, headers={**_headers(gd), **kw.pop("headers", {})}, **kw)
    except requests.RequestException as e:
        raise DriveError(mask(e))
    if r.status_code == 401:
        tokens.clear()
    return r


# ------------------------------------------------------------------ API helpers
def check(gd):
    """Raise DriveError if Drive cannot be used. Returns the account e-mail when known."""
    r = _req("GET", f"{DRIVE}/files", gd, params={"pageSize": 1, "fields": "files(id)"})
    if r.status_code != 200:
        raise DriveError(_err(r), fatal=r.status_code in (400, 401, 403))
    return True


def _err(r):
    try:
        j = r.json()
        e = j.get("error")
        if isinstance(e, dict):
            return e.get("message") or f"HTTP {r.status_code}"
        return j.get("error_description") or str(e)
    except ValueError:
        return f"HTTP {r.status_code}"


def ensure_folder(gd, name, parent=None):
    """Find (or create) a folder created by this app. Returns the folder id."""
    q = f"mimeType='application/vnd.google-apps.folder' and trashed=false and name='{name.replace(chr(39), '')}'"
    q += f" and '{parent}' in parents" if parent else " and 'root' in parents"
    r = _req("GET", f"{DRIVE}/files", gd, params={"q": q, "fields": "files(id,name)", "pageSize": 1})
    if r.status_code != 200:
        raise DriveError(_err(r), fatal=r.status_code in (401, 403))
    files = r.json().get("files", [])
    if files:
        return files[0]["id"]
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent:
        meta["parents"] = [parent]
    r = _req("POST", f"{DRIVE}/files", gd, json=meta, params={"fields": "id"})
    if r.status_code not in (200, 201):
        raise DriveError(_err(r), fatal=r.status_code in (401, 403))
    return r.json()["id"]


def upload_file(gd, path, name, folder_id, transfer, mime="video/x-matroska"):
    """Resumable chunked upload. Raises Cancelled (from transfer) when cancelled."""
    size = os.path.getsize(path)
    transfer.total = size
    meta = {"name": name, "parents": [folder_id]}
    r = _req("POST", UPLOAD, gd, params={"uploadType": "resumable"}, json=meta,
             headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)})
    if r.status_code != 200 or "Location" not in r.headers:
        raise DriveError(_err(r), fatal=r.status_code in (400, 401, 403, 404))
    session = r.headers["Location"]
    if size == 0:
        raise DriveError("file is empty", fatal=True)
    offset = 0
    failures = 0
    while offset < size:
        length = min(CHUNK, size - offset)
        base = transfer.sent
        body = FileSlice(path, offset, length, transfer)
        try:
            resp = requests.put(session, data=body, timeout=(15, 180), headers={
                "Content-Length": str(length),
                "Content-Range": f"bytes {offset}-{offset + length - 1}/{size}"})
        except requests.RequestException as e:
            transfer.check()
            failures += 1
            if failures > 4:
                raise DriveError(mask(e))
            time.sleep(min(30, 3 * failures))
            offset = _query_offset(session, size)
            transfer.sent = offset                   # resume from what Google really has
            continue
        finally:
            body.close()
        if resp.status_code in (200, 201):
            transfer.sent = size
            return resp.json().get("id")
        if resp.status_code == 308:
            rng = resp.headers.get("Range")
            offset = int(rng.split("-")[1]) + 1 if rng else offset + length
            transfer.sent = offset
            failures = 0
            continue
        if resp.status_code in (500, 502, 503, 504):
            failures += 1
            if failures > 4:
                raise DriveError(f"HTTP {resp.status_code}")
            time.sleep(min(30, 3 * failures))
            offset = _query_offset(session, size)
            transfer.sent = offset
            continue
        raise DriveError(_err(resp), fatal=resp.status_code in (400, 401, 403, 404))
    raise DriveError("upload finished without confirmation")


def _query_offset(session, size):
    try:
        r = requests.put(session, headers={"Content-Length": "0", "Content-Range": f"bytes */{size}"}, timeout=30)
    except requests.RequestException:
        return 0
    if r.status_code == 308:
        rng = r.headers.get("Range")
        return int(rng.split("-")[1]) + 1 if rng else 0
    return size if r.status_code in (200, 201) else 0
