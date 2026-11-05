"""The local service: auth, input validation, and a real job through the API."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np
from scipy.io import wavfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

from autocut import server
from synth import SR, jittered_transcript, make_clip

TOKEN = "t" * 64


def call(port, method, path, body=None, token=TOKEN, host=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    if host:
        h["Host"] = host
    c.request(method, path, json.dumps(body) if body is not None else None, h)
    r = c.getresponse()
    raw = r.read()
    return r.status, (json.loads(raw) if raw else None)


def main():
    tmp = tempfile.mkdtemp(prefix="autocut_srv_")
    x, truth = make_clip(seed=5)
    wav = os.path.join(tmp, "a.wav")
    wavfile.write(wav, SR, (x * 32767).astype(np.int16))
    src = os.path.join(tmp, "talk.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=30:duration={len(x)/SR:.3f}",
                    "-i", wav, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", src], check=True)
    words = os.path.join(tmp, "w.json")
    json.dump(jittered_transcript(truth, 5), open(words, "w"))
    junk = os.path.join(tmp, "junk.mp4")
    open(junk, "wb").write(b"not a video")
    notmedia = os.path.join(tmp, "secrets.txt")
    open(notmedia, "w").write("x")

    srv = server.make_server(0, TOKEN, allow_words=True)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ok = lambda m: print("ok ", m)

    # --- auth and host checks ------------------------------------------------
    assert call(port, "GET", "/health", token=None)[0] == 200;                                ok("/health is open (no secrets in it)")
    assert call(port, "POST", "/plan", {"path": src}, token=None)[0] == 401;                  ok("no token -> 401")
    assert call(port, "POST", "/plan", {"path": src}, token="wrong")[0] == 401;               ok("wrong token -> 401")
    assert call(port, "GET", "/jobs/abcdefabcdef", token=None)[0] == 401;                     ok("job status needs the token too")
    assert call(port, "POST", "/plan", {"path": src}, host="evil.example.com")[0] == 403;     ok("foreign Host header (DNS rebinding) -> 403")

    # --- validation ----------------------------------------------------------
    bad = [({"path": "talk.mp4"}, "relative path"), ({"path": notmedia}, "non-media extension"),
           ({"path": os.path.join(tmp, "nope.mp4")}, "missing file"), ({"path": src, "options": {"bogus": 1}}, "unknown option"),
           ({"path": src, "options": {"pre_pad": 9}}, "out-of-range number"), ({"path": src, "options": {"render": "yes"}}, "wrong type"),
           ({"path": src, "options": {"model": "../../etc/passwd"}}, "path-ish model name"),
           ({"path": src, "options": {"prompt": "x" * 3000}}, "oversized prompt"), ({"path": src, "out_dir": "rel"}, "relative out_dir")]
    for body, why in bad:
        code, resp = call(port, "POST", "/plan", body)
        assert code == 400, (why, code, resp)
    ok(f"{len(bad)} invalid requests rejected with 400")
    srv2 = server.make_server(0, TOKEN, allow_words=False)
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    assert call(srv2.server_address[1], "POST", "/plan", {"path": src, "options": {"words": words}})[0] == 400;  ok("'words' (arbitrary file read) refused unless a test enables it")

    # --- a real job: plan only, then with render -----------------------------
    def run_job(options):
        code, r = call(port, "POST", "/plan", {"path": src, "out_dir": os.path.join(tmp, "out"), "options": options})
        assert code == 202, (code, r)
        for _ in range(240):
            _, j = call(port, "GET", "/jobs/" + r["id"])
            if j["status"] in ("done", "error"):
                return j
            time.sleep(0.5)
        raise AssertionError("job timed out")

    j = run_job({"words": words, "render": False})
    assert j["status"] == "done", j
    res = j["result"]
    assert res["cut_count"] > 0 and os.path.exists(res["files"]["xml"]) and "video" not in res["files"]
    real = [t for t in truth if t["kind"] == "word"]
    assert not [t for t in real if any(min(t["end"], c["end"]) - max(t["start"], c["start"]) > 0.005 for c in res["cuts"])]
    ok(f"plan-only job: {res['cut_count']} cuts, {res['original_duration']:.1f}s -> {res['new_duration']:.1f}s, XML written, 0 words clipped")

    j = run_job({"words": words, "render": True})
    assert j["status"] == "done" and os.path.getsize(j["result"]["files"]["video"]) > 1000
    ok("job with render: video written; progress reached " + f"{j['progress']:.0%}")

    # --- failures come back as clean errors, not crashes ---------------------
    code, r = call(port, "POST", "/plan", {"path": junk, "options": {"words": words}})
    assert code == 202
    for _ in range(60):
        _, j = call(port, "GET", "/jobs/" + r["id"])
        if j["status"] != "queued" and j["status"] != "running":
            break
        time.sleep(0.5)
    assert j["status"] == "error" and j.get("error"), j
    ok("corrupt media -> job status 'error' with a message; server still alive: " + str(call(port, "GET", "/health", token=None)[0]))

    # --- token file is created private ---------------------------------------
    t = server.load_token(os.path.join(tmp, "home"))
    mode = os.stat(server.token_path(os.path.join(tmp, "home"))).st_mode & 0o777
    assert len(t) == 64 and mode == 0o600 and server.load_token(os.path.join(tmp, "home")) == t
    ok(f"token file created with mode {oct(mode)} and is stable across restarts")
    print("\nPASS")


if __name__ == "__main__":
    main()
