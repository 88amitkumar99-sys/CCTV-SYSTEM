"""A tiny fake Telegram Bot API used by the end-to-end test (no real bot or internet needed)."""
import os
import threading

from flask import Flask, jsonify, request
from werkzeug.serving import make_server


class MockTelegram:
    def __init__(self, port, out_dir):
        self.port = port
        self.out_dir = out_dir
        os.makedirs(out_dir, exist_ok=True)
        self.videos = []          # dicts: caption, size, path, streaming, thumb_size, chat_id
        self.messages = []        # alert texts
        self.lock = threading.Lock()
        self._server = None
        self._thread = None
        self.app = self._build()

    def _build(self):
        app = Flask("mock-telegram")

        @app.post("/bot<token>/getMe")
        def get_me(token):
            return jsonify(ok=True, result={"id": 1, "is_bot": True, "username": "mock_cctv_bot"})

        @app.post("/bot<token>/getUpdates")
        def get_updates(token):
            return jsonify(ok=True, result=[{"update_id": 1, "message": {"chat": {"id": 42, "first_name": "Tester"}}}])

        @app.post("/bot<token>/sendMessage")
        def send_message(token):
            with self.lock:
                self.messages.append(request.form.get("text", ""))
            return jsonify(ok=True, result={"message_id": 1})

        @app.post("/bot<token>/sendVideo")
        def send_video(token):
            f = request.files.get("video")
            if f is None:
                return jsonify(ok=False, description="no video"), 400
            with self.lock:
                n = len(self.videos) + 1
            path = os.path.join(self.out_dir, f"video_{n:03d}.mp4")
            f.save(path)
            thumb = request.files.get("thumb")
            thumb_size = len(thumb.read()) if thumb else 0
            rec = {"caption": request.form.get("caption", ""), "size": os.path.getsize(path), "path": path,
                   "streaming": request.form.get("supports_streaming"), "thumb_size": thumb_size,
                   "chat_id": request.form.get("chat_id"), "duration": request.form.get("duration"),
                   "filename": f.filename}
            with self.lock:
                self.videos.append(rec)
            return jsonify(ok=True, result={"message_id": n})

        return app

    def start(self):
        self._server = make_server("127.0.0.1", self.port, self.app, threaded=True)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def snapshot(self):
        with self.lock:
            return list(self.videos), list(self.messages)
