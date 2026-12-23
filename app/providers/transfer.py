"""Upload progress tracking + streaming multipart body (no extra dependencies).
The body is handed to `requests` as a file-like object so we can see every byte that leaves
and cancel the upload at any moment."""
import os
import threading
import time
import uuid


class Cancelled(Exception):
    def __init__(self, reason="cancelled"):
        super().__init__(reason)
        self.reason = reason


class Transfer:
    """Progress + speed + cancel flag of one running upload."""

    def __init__(self, name="", total=0):
        self.name = name
        self.total = total
        self.sent = 0
        self.started = time.time()
        self.cancel_reason = None
        self._samples = [(self.started, 0)]
        self._lock = threading.Lock()

    # -- progress ----------------------------------------------------------
    def add(self, n):
        t = time.time()
        with self._lock:
            self.sent += n
            if t - self._samples[-1][0] >= 0.5:
                self._samples.append((t, self.sent))
            cutoff = t - 180
            while len(self._samples) > 2 and self._samples[1][0] < cutoff:
                self._samples.pop(0)

    def percent(self):
        return 100.0 * self.sent / self.total if self.total else 0.0

    def _sent_at(self, ts):
        last = 0
        for t, s in self._samples:
            if t <= ts:
                last = s
            else:
                break
        return last

    def speed(self, window=30.0):
        """Bytes/second over the last `window` seconds, or None while it is too early to tell."""
        t = time.time()
        with self._lock:
            if t - self.started < min(window, 20):
                return None
            w = min(window, t - self.started)
            return (self.sent - self._sent_at(t - w)) / w

    def average_speed(self):
        dt = max(0.001, time.time() - self.started)
        return self.sent / dt

    # -- cancel ------------------------------------------------------------
    def cancel(self, reason):
        if self.cancel_reason is None:
            self.cancel_reason = reason

    @property
    def cancelled(self):
        return self.cancel_reason is not None

    def check(self):
        if self.cancel_reason is not None:
            raise Cancelled(self.cancel_reason)


class MultipartBody:
    """multipart/form-data body, streamed. Has read() and __len__ so requests sends Content-Length."""

    def __init__(self, fields, files, transfer):
        """fields: {name: str}; files: [(field, filename, path, content_type)]"""
        self.transfer = transfer
        self.boundary = uuid.uuid4().hex
        self.content_type = f"multipart/form-data; boundary={self.boundary}"
        self._segments = []          # ("b", bytes) | ("f", path, size)
        b = self.boundary
        for k, v in fields.items():
            self._segments.append(("b", (f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                                         f"{v}\r\n").encode("utf-8")))
        for field, filename, path, ctype in files:
            self._segments.append(("b", (f'--{b}\r\nContent-Disposition: form-data; name="{field}"; '
                                         f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n').encode("utf-8")))
            self._segments.append(("f", path, os.path.getsize(path)))
            self._segments.append(("b", b"\r\n"))
        self._segments.append(("b", f"--{b}--\r\n".encode("utf-8")))
        self._length = sum(len(s[1]) if s[0] == "b" else s[2] for s in self._segments)
        self.transfer.total = self._length
        self._idx = 0
        self._pos = 0
        self._fh = None
        self._uncounted = 0

    def __len__(self):
        return self._length

    def read(self, n=-1):
        # bytes handed out by the previous call are on the wire now -> count them
        if self._uncounted:
            self.transfer.add(self._uncounted)
            self._uncounted = 0
        self.transfer.check()
        if n is None or n < 0:
            n = 1 << 20
        n = min(n, 64 * 1024)
        while self._idx < len(self._segments):
            seg = self._segments[self._idx]
            if seg[0] == "b":
                data = seg[1][self._pos:self._pos + n]
                self._pos += len(data)
                if self._pos >= len(seg[1]):
                    self._idx += 1
                    self._pos = 0
                if data:
                    self._uncounted = len(data)
                    return data
            else:
                if self._fh is None:
                    self._fh = open(seg[1], "rb")
                data = self._fh.read(n)
                if data:
                    self._uncounted = len(data)
                    return data
                self._fh.close()
                self._fh = None
                self._idx += 1
                self._pos = 0
        return b""

    def close(self):
        if self._fh:
            self._fh.close()
            self._fh = None


class FileSlice:
    """A byte range of a file, as a file-like object with progress + cancel (used for Drive chunks)."""

    def __init__(self, path, start, length, transfer):
        self.path, self.start, self.length, self.transfer = path, start, length, transfer
        self._fh = open(path, "rb")
        self._fh.seek(start)
        self._left = length
        self._uncounted = 0

    def __len__(self):
        return self.length

    def read(self, n=-1):
        if self._uncounted:
            self.transfer.add(self._uncounted)
            self._uncounted = 0
        self.transfer.check()
        if n is None or n < 0:
            n = 1 << 20
        n = min(n, 64 * 1024, self._left)
        if n <= 0:
            return b""
        data = self._fh.read(n)
        self._left -= len(data)
        self._uncounted = len(data)
        return data

    def close(self):
        self._fh.close()
