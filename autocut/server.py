"""Local HTTP service so a Premiere panel (CEP or UXP) can drive autocut without spawning processes.

Security model (this service reads files by path and runs ffmpeg, so it is locked down):
  - binds to 127.0.0.1 only
  - every call except GET /health needs `Authorization: Bearer <token>`; the token lives in
    ~/.autocut/token (mode 600) and is printed at startup
  - the Host header must be 127.0.0.1/localhost (blocks DNS-rebinding from web pages)
  - only media file extensions, absolute paths, whitelisted and range-checked options
  - one job at a time; nothing is deleted or overwritten except autocut's own output files
"""
import argparse
import errno
import hmac
import json
import os
import re
import secrets
import sys
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, pipeline

# Audio-only containers matter as much as the video ones: the Premiere panel's own export is
# audio-only (2026-11-08) and Premiere's uncompressed-audio preset writes AIFF, which this list
# rejected on the first real run. Whitelisting a container is not a security decision — ffmpeg
# decides what it will decode either way — it is a "don't hand the service a .pdf" check.
MEDIA_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mxf",
             ".wav", ".aif", ".aiff", ".mp3", ".m4a", ".aac", ".flac"}
MAX_BODY = 256 * 1024                   # has to hold the 5000 full-precision `pieces` accepted below
BOOL_OPTS = {"smart", "soft_fillers", "cut_stutters", "cut_untranscribed", "render", "verify",
             "retranscribe", "write_files", "detect_retakes", "ai_edit"}
FLOAT_OPTS = set(pipeline.FLOAT_OPTS)
CLIP_OPTS = dict(pipeline.CLIP_OPTS, **pipeline.FPS_OPTS)


def token_path(home=None):
    return os.path.join(home or os.environ.get("AUTOCUT_HOME") or os.path.expanduser("~/.autocut"), "token")


def load_token(home=None):
    path = token_path(home)
    if os.path.exists(path):
        return open(path).read().strip()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tok = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    return tok


class BadRequest(ValueError):
    pass


def valid_piece(p):
    return (isinstance(p, list) and len(p) == 2
            and all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in p)
            and 0 <= p[0] < p[1] <= 1e7)


def validate_plan(body, allow_words=False):
    """Returns (path, out_dir, options) or raises BadRequest."""
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    path = body.get("path")
    if not isinstance(path, str) or not os.path.isabs(path):
        raise BadRequest("path must be an absolute file path")
    if os.path.splitext(path)[1].lower() not in MEDIA_EXT:
        raise BadRequest("path must be a media file (" + ", ".join(sorted(MEDIA_EXT)) + ")")
    if not os.path.isfile(path):
        raise BadRequest("file not found")
    out_dir = body.get("out_dir")
    if out_dir is not None and (not isinstance(out_dir, str) or not os.path.isabs(out_dir)):
        raise BadRequest("out_dir must be an absolute path")
    raw = body.get("options") or {}
    if not isinstance(raw, dict):
        raise BadRequest("options must be an object")
    opts = {}
    for k, v in raw.items():
        if k in BOOL_OPTS:
            if not isinstance(v, bool):
                raise BadRequest(f"{k} must be true or false")
            opts[k] = v
        elif k in FLOAT_OPTS:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise BadRequest(f"{k} must be a number")
            lo, hi = pipeline.FLOAT_OPTS[k]
            if not lo <= v <= hi:
                raise BadRequest(f"{k} must be between {lo} and {hi}")
            opts[k] = float(v)
        elif k in CLIP_OPTS:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise BadRequest(f"{k} must be a number")
            lo, hi = CLIP_OPTS[k]
            if not lo <= v <= hi:
                raise BadRequest(f"{k} must be between {lo} and {hi}")
            opts[k] = float(v)
        elif k == "model":
            if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", v):
                raise BadRequest("model must be a model name like small.en or large-v3")
            opts[k] = v
        elif k == "llm_model":
            if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", v):
                raise BadRequest("llm_model must be a model id")
            opts[k] = v
        elif k == "language":
            if not isinstance(v, str) or not re.fullmatch(r"[a-z]{2,3}(-[A-Za-z]{2,4})?", v):
                raise BadRequest("language must be a code like en")
            opts[k] = v
        elif k == "prompt":
            if not isinstance(v, str) or len(v) > 2000:
                raise BadRequest("prompt must be a string up to 2000 characters")
            opts[k] = v
        elif k == "fillers":
            if not isinstance(v, str) or len(v) > 300:
                raise BadRequest("fillers must be a comma-separated string")
            opts[k] = v
        elif k == "pieces":
            if not isinstance(v, list) or len(v) > 5000 or not all(valid_piece(p) for p in v):
                raise BadRequest("pieces must be a list of [start, end] source times")
            opts[k] = [[float(a), float(b)] for a, b in v]
        elif k == "words" and allow_words:
            opts[k] = v
        else:
            raise BadRequest(f"unknown option: {k}")
    return path, out_dir, opts


class Jobs:
    def __init__(self):
        self.items, self.order, self.lock, self.run_lock = {}, [], threading.Lock(), threading.Lock()

    def create(self):
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "status": "queued", "stage": "queued", "progress": 0.0, "message": "waiting for a free slot"}
        with self.lock:
            self.items[jid] = job
            self.order.append(jid)
            while len(self.order) > 50:
                self.items.pop(self.order.pop(0), None)
        return job

    def start(self, job, path, out_dir, opts):
        def work():
            with self.run_lock:
                job.update(status="running", stage="starting", message="starting")

                def progress(stage, frac, msg=""):
                    job.update(stage=stage, progress=frac, message=msg)

                try:
                    job["result"] = pipeline.run(path, out_dir, opts, progress)
                    job.update(status="done", stage="done", progress=1.0, message="done")
                except Exception as e:
                    traceback.print_exc(file=sys.stderr)
                    job.update(status="error", error=str(e) or e.__class__.__name__, message="failed")

        threading.Thread(target=work, daemon=True).start()


def make_handler(token, jobs, allow_words):
    class Handler(BaseHTTPRequestHandler):
        server_version = "autocut/" + __version__

        def log_message(self, *a):
            pass

        def _send(self, code, obj=None):
            data = json.dumps(obj).encode() if obj is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")   # safe: the token is the credential
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            return self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]") in ("127.0.0.1", "localhost")

        def _authed(self):
            got = self.headers.get("Authorization", "")
            return hmac.compare_digest(got.encode(), ("Bearer " + token).encode())

        def do_OPTIONS(self):
            self._send(204 if self._host_ok() else 403)

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            if self.path == "/health":
                return self._send(200, {"ok": True, "version": __version__})
            if not self._authed():
                return self._send(401, {"error": "missing or wrong token"})
            m = re.fullmatch(r"/jobs/([0-9a-f]{12})", self.path)
            job = jobs.items.get(m.group(1)) if m else None
            if job is None:
                return self._send(404, {"error": "no such job"})
            return self._send(200, job)

        def do_POST(self):
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            if not self._authed():
                return self._send(401, {"error": "missing or wrong token"})
            if self.path != "/plan":
                return self._send(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n > MAX_BODY:
                    return self._send(413, {"error": "body too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                path, out_dir, opts = validate_plan(body, allow_words)
            except (BadRequest, json.JSONDecodeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            job = jobs.create()
            jobs.start(job, path, out_dir, opts)
            return self._send(202, {"id": job["id"]})

    return Handler


def make_server(port=8765, token=None, allow_words=False):
    token = token or load_token()
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(token, Jobs(), allow_words))
    srv.token = token
    return srv


def main(argv=None):
    p = argparse.ArgumentParser(prog="autocut serve", description="Local service for the Premiere panel (127.0.0.1 only).")
    p.add_argument("--port", type=int, default=8765)
    a = p.parse_args(argv)
    try:
        srv = make_server(a.port)
    except OSError as e:
        # EADDRINUSE is the one startup failure that happens in normal use: an earlier service is
        # still running (closing its Terminal window does NOT stop it), so the raw traceback is
        # pure noise. Say what is true and what to do about it.
        if e.errno != errno.EADDRINUSE:
            raise
        print(f"port {a.port} is already in use — most likely an autocut service that is still "
              f"running from earlier (closing its window does not stop it).", file=sys.stderr)
        print(f"  see what has it:  lsof -nP -iTCP:{a.port} -sTCP:LISTEN", file=sys.stderr)
        print(f"  stop it:          pkill -f 'autocut serve'", file=sys.stderr)
        print(f"  or use another:   python -m autocut serve --port {a.port + 1}", file=sys.stderr)
        print("\nIf that service is healthy you do not need a second one: the panel talks to "
              f"whichever is listening on {a.port}. Note a running service keeps the code it "
              "started with, so restart it after changing autocut's Python.", file=sys.stderr)
        return 1
    print(f"autocut {__version__} listening on http://127.0.0.1:{srv.server_address[1]}")
    print(f"token (paste into the panel): {srv.token}")
    print(f"token file: {token_path()}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
