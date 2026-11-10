"""The local service: auth, input validation, and a real job through the API."""
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from scipy.io import wavfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

from autocut import llm, pipeline, server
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

    # The Premiere panel's export is audio-only, and Premiere's uncompressed preset writes AIFF —
    # which the media whitelist rejected on the first real run (2026-11-08), after the export itself
    # had worked. So this pins the whole audio-only path through the API: accepted by validation,
    # probed with no video stream, planned with the frame rate supplied as fps_override.
    aif = os.path.join(tmp, "audio_only.aif")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", wav, aif], check=True)
    code, r = call(port, "POST", "/plan", {"path": aif, "out_dir": os.path.join(tmp, "out_aif"),
                                           "options": {"words": words, "render": False, "fps_override": 29.97}})
    assert code == 202, (code, r)
    for _ in range(240):
        _, ja = call(port, "GET", "/jobs/" + r["id"])
        if ja["status"] in ("done", "error"):
            break
        time.sleep(0.5)
    assert ja["status"] == "done", ja
    acuts = ja["result"]["cuts"]
    assert ja["result"]["cut_count"] > 0
    assert not [t for t in real if any(min(t["end"], c["end"]) - max(t["start"], c["start"]) > 0.005 for c in acuts)]
    ok(f"audio-only source (.aif, no video stream): {ja['result']['cut_count']} cuts, 0 words clipped")

    j = run_job({"words": words, "render": True})
    assert j["status"] == "done" and os.path.getsize(j["result"]["files"]["video"]) > 1000
    ok("job with render: video written; progress reached " + f"{j['progress']:.0%}")

    # --- "cut in place" (write_files:False): nothing touches disk but the transcript cache --------
    quiet_dir = os.path.join(tmp, "out_quiet")
    code, r = call(port, "POST", "/plan", {"path": src, "out_dir": quiet_dir, "options": {"words": words, "render": False, "write_files": False}})
    assert code == 202, (code, r)
    for _ in range(240):
        _, j = call(port, "GET", "/jobs/" + r["id"])
        if j["status"] in ("done", "error"):
            break
        time.sleep(0.5)
    assert j["status"] == "done", j
    res = j["result"]
    assert res["cut_count"] > 0 and res["cuts"] and res["warnings"] is not None  # still fully in the response
    assert set(res["files"]) == {"words"}, res["files"]  # no cuts/report/xml/edl keys
    assert os.listdir(quiet_dir) == [] if os.path.isdir(quiet_dir) else True
    ok(f"write_files:False job: {res['cut_count']} cuts returned in the response, nothing written to {quiet_dir}")

    # --- no out_dir given: support files land in a hidden .autocut/ next to the source, not beside it
    code, r = call(port, "POST", "/plan", {"path": src, "options": {"words": words, "render": False}})
    assert code == 202, (code, r)
    for _ in range(240):
        _, j = call(port, "GET", "/jobs/" + r["id"])
        if j["status"] in ("done", "error"):
            break
        time.sleep(0.5)
    assert j["status"] == "done", j
    default_dir = os.path.join(os.path.dirname(src), ".autocut")
    xml_path = j["result"]["files"]["xml"]
    assert os.path.dirname(xml_path) == default_dir, xml_path
    assert not os.path.exists(os.path.join(os.path.dirname(src), os.path.basename(xml_path)))  # not scattered beside the footage
    ok(f"no out_dir: support files went to {default_dir}, not scattered next to the source")

    # --- AI edit: Claude's reply is stubbed, everything around it is real ----------------------
    os.environ["AUTOCUT_HOME"] = os.path.join(tmp, "ai_home")
    os.makedirs(os.environ["AUTOCUT_HOME"])
    os.environ.pop("ANTHROPIC_API_KEY", None)
    ai_body = lambda extra=None: {"path": src, "out_dir": os.path.join(tmp, "out_ai"),
                                  "options": dict({"words": words, "render": False, "write_files": False, "ai_edit": True}, **(extra or {}))}

    def ai_job(extra=None):
        code, r = call(port, "POST", "/plan", ai_body(extra))
        assert code == 202, (code, r)
        for _ in range(240):
            _, j = call(port, "GET", "/jobs/" + r["id"])
            if j["status"] in ("done", "error"):
                return j
            time.sleep(0.5)
        raise AssertionError("job timed out")

    j = ai_job()
    assert j["status"] == "error" and "API key" in j["error"], j
    ok("AI edit with no key fails immediately and says where the key goes")
    key_file = llm.key_path()
    open(key_file, "w").write("sk-test\n")
    assert llm.api_key() == "sk-test"
    for bad_pieces in ([[5, 2]], [["a", 2]], "x", [[1, 2, 3]], [[True, 2]]):
        assert call(port, "POST", "/plan", ai_body({"pieces": bad_pieces}))[0] == 400, bad_pieces
    ok("malformed 'pieces' rejected with 400")
    many = [[i + 0.12345678901234, i + 0.52345678901234] for i in range(5000)]
    # A missing file is refused by validation, so a 400 here proves the body got past the size limit.
    code, j = call(port, "POST", "/plan", {"path": "/nonexistent/x.mp4", "options": {"pieces": many}})
    assert code == 400 and "large" not in j["error"], (code, j)
    # Only the length is declared: the service answers without reading a body this size.
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.putrequest("POST", "/plan")
    c.putheader("Authorization", "Bearer " + TOKEN)
    c.putheader("Content-Length", str(server.MAX_BODY + 1))
    c.endheaders()
    code = c.getresponse().status
    c.close()
    assert code == 413, code
    ok("the most pieces the service accepts fit in a request; a bigger body is still refused")
    assert pipeline._span_on_timeline([{"start": 9.5, "end": 10.3}, {"start": 12.0, "end": 20.5}],
                                      {0: 0, 1: 1}, [(10.0, 11.0), (11.5, 20.0)], 0, 1) == (10.0, 20.0)
    ok("a word overhanging its piece is reported inside it, where the panel can find it")

    calls, seen = [], {}
    w = json.load(open(words))
    env_, ref_ = None, None

    def fake_plan_edit(text, live, instruction=None, pause_limit=0.6, pause_keep=0.3, model=None, client=None, progress=None):
        calls.append(text)
        seen["instruction"] = instruction
        # the first run of words that really has silence at both ends, read from what Claude is shown
        ids = [int(m) for m in re.findall(r"(\d+):\S+ \|", text)]
        if len(ids) < 3:                               # only the later runs, on a slice of the clip
            return {"summary": "nothing", "keep_pauses": [], "dropped": 0, "model": "stub", "usage": None, "removals": []}
        return {"summary": "one retake", "keep_pauses": [], "dropped": 0, "model": "stub", "usage": None, "removals": [
            {"first_word": ids[0] + 1, "last_word": ids[2], "type": "retake", "confidence": "high", "reason": "said again"},
            {"first_word": 0, "last_word": 0, "type": "stutter", "confidence": "low", "reason": "no clean end"},
        ]}

    real_plan_edit, llm.plan_edit = llm.plan_edit, fake_plan_edit
    try:
        j = ai_job({"prompt": "cut the tangent"})
        assert j["status"] == "done", j
        ai = j["result"]["ai"]
        assert seen["instruction"] == "cut the tangent" and len(calls) == 1 and not ai["cached"]
        good = ai["proposals"][1] if ai["proposals"][0]["first_word"] == 0 else ai["proposals"][0]
        assert good["cut"] and good["why_not"] is None and good["text"], good
        assert not any(c["kind"] in ("llm", "stutter") for c in j["result"]["cuts"]), "Claude's cuts must wait for review"
        real_kept = [t for k, t in enumerate(truth) if not (good["first_word"] <= k <= good["last_word"])]
        assert not [t for t in real_kept if min(t["end"], good["cut"]["end"]) - max(t["start"], good["cut"]["start"]) > 0.005]
        assert j["result"]["edge_safety"] is not None
        ok(f"AI edit job: words {good['first_word']}-{good['last_word']} cut whole in one cut, no kept word touched, nothing applied before review")

        j = ai_job({"prompt": "cut the tangent"})
        assert j["status"] == "done" and j["result"]["ai"]["cached"] and len(calls) == 1, (j.get("error"), len(calls))
        ok("the same transcript and instruction reuse Claude's answer instead of paying twice")
        j = ai_job({"prompt": "something else"})
        assert j["status"] == "done" and len(calls) == 2, len(calls)
        ok("a different instruction asks again")

        dur = j["result"]["original_duration"]
        j = ai_job({"pieces": [[dur / 2, dur]]})
        assert j["status"] == "done" and len(calls) == 3
        assert not re.search(r"(^|\s)0:", calls[-1]) and "[already cut]" not in calls[-1], "words already gone must not be shown"
        ok("on an already-cut sequence Claude only reads what is still on the timeline")
    finally:
        llm.plan_edit = real_plan_edit

    # The real SDK against a stand-in API: pins what this code actually sends and how it reads a
    # streamed reply. It cannot say whether the real API accepts it; no test here can.
    got, status_seen = {}, {"code": 200}

    class Stub(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            got["path"], got["beta"] = self.path, self.headers.get("anthropic-beta")
            got["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if status_seen["code"] != 200:
                data = json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "bad key"}}).encode()
                self.send_response(status_seen["code"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            reply = json.dumps({"summary": "fine", "keep_pauses": [4], "removals": [
                {"first_word": 1, "last_word": 2, "type": "retake", "confidence": "high", "reason": "again"}]})
            usage = {"input_tokens": 11, "output_tokens": 22}
            events = [("message_start", {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "stub-model",
                                                                              "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}}),
                      ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                      ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": reply}}),
                      ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                      ("message_delta", {"type": "message_delta", "delta": {"stop_reason": status_seen.get("stop", "end_turn"), "stop_sequence": None}, "usage": {"output_tokens": 22}}),
                      ("message_stop", {"type": "message_stop"})]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for name, ev in events:
                self.wfile.write(f"event: {name}\ndata: {json.dumps(ev)}\n\n".encode())

    stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    import anthropic
    client = anthropic.Anthropic(api_key="sk-test", base_url=f"http://127.0.0.1:{stub.server_address[1]}", max_retries=0)
    out = llm.plan_edit("0:a | 1:b 2:c | 3:d 4:e", {0, 1, 2, 3, 4}, "tighten it", 0.6, 0.3, "claude-opus-5-5", client=client)
    assert out["removals"][0]["first_word"] == 1 and out["keep_pauses"] == [4] and out["model"] == "stub-model", out
    b = got["body"]
    assert b["model"] == "claude-opus-5-5" and b["stream"] is True and b["fallbacks"] == "default", b.keys()
    assert b["output_config"]["format"]["type"] == "json_schema" and b["output_config"]["effort"] == "high"
    assert llm.FALLBACK_BETA in (got["beta"] or ""), got["beta"]
    assert "tighten it" in b["messages"][0]["content"] and "0:a | 1:b" in b["messages"][0]["content"]
    ok("real SDK: streams structured output with fallbacks on, and reads the reply")
    out = llm.plan_edit("0:a", {0}, model="claude-haiku-5-5", client=client)
    assert "fallbacks" not in got["body"], "Haiku has no server-side fallback; sending it is an error"
    status_seen["stop"] = "max_tokens"
    try:
        llm.plan_edit("0:a", {0}, client=client)
        raise AssertionError("a cut-off reply must not be applied")
    except RuntimeError as e:
        assert "cut off" in str(e)
    status_seen["code"] = 401
    try:
        llm.plan_edit("0:a", {0}, client=client)
        raise AssertionError("a rejected key must fail")
    except RuntimeError as e:
        assert "rejected" in str(e)
    ok("a cut-off reply and a rejected key both stop with a plain message")
    stub.shutdown()
    del os.environ["AUTOCUT_HOME"]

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
