"""End to end: synthetic video -> CLI (cached jittered transcript) -> render + XML + EDL."""
import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

import numpy as np
from scipy.io import wavfile
from scipy.signal import correlate

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from autocut import audio as A
from synth import SR, jittered_transcript, make_clip

FPS = 30


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def stream_dur(path, kind):
    out = sh("ffprobe", "-v", "error", "-select_streams", kind, "-show_entries", "stream=duration", "-of", "csv=p=0", path)
    return float(out.strip().split()[0])


def main():
    tmp = tempfile.mkdtemp(prefix="autocut_it_")
    x, truth = make_clip(seed=3)
    wav = os.path.join(tmp, "a.wav")
    wavfile.write(wav, SR, (x * 32767).astype(np.int16))
    src = os.path.join(tmp, "clip.mp4")
    dur = len(x) / SR
    sh("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate={FPS}:duration={dur:.3f}",
       "-i", wav, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-shortest", src)

    words = jittered_transcript(truth, 3, late_start=0.12, early_end=0.15)
    words_path = os.path.join(tmp, "clip.words.json")
    json.dump(words, open(words_path, "w"))

    out_dir = os.path.join(tmp, "out")
    r = subprocess.run([sys.executable, "-m", "autocut", src, "-o", out_dir, "--words", words_path],
                       cwd=ROOT, capture_output=True, text=True)
    print(r.stdout.strip())
    assert r.returncode == 0, r.stderr[-1500:]

    cuts = json.load(open(os.path.join(out_dir, "clip.cuts.json")))
    assert cuts, "expected some cuts on a clip with dead air and fillers"
    dur = A.probe(src)["duration"]
    assert any(c["kind"] == "filler" for c in cuts), "fillers were not cut"

    # 1. cut edges sit on the video frame grid (otherwise A/V drift accumulates)
    off = []
    for c in cuts:
        for t in (c["start"], c["end"]):
            if t > 1e-3 and t < dur - 1e-3:
                off.append(abs(t * FPS - round(t * FPS)) / FPS)
    assert max(off) < 0.002, f"cut edge off the frame grid by {max(off)*1000:.1f} ms"
    print(f"ok  {len(cuts)} cuts, all edges frame-aligned (worst {max(off)*1000:.2f} ms)")

    # 2. output exists; audio and video lengths agree and match the plan
    outp = os.path.join(out_dir, "clip.cut.mp4")
    kept = dur - sum(c["end"] - c["start"] for c in cuts)
    dv, da = stream_dur(outp, "v:0"), stream_dur(outp, "a:0")
    assert abs(dv - kept) < 2 / FPS, f"video {dv:.3f}s vs plan {kept:.3f}s"
    assert abs(dv - da) < 0.05, f"A/V length mismatch: video {dv:.3f}s audio {da:.3f}s"
    print(f"ok  planned {kept:.2f}s, video {dv:.2f}s, audio {da:.2f}s (A/V within {abs(dv-da)*1000:.0f} ms)")

    # 3. rendered audio is the kept parts of the original, in order (cross-correlation)
    keeps = []
    cur = 0.0
    for c in cuts:
        if c["start"] > cur:
            keeps.append((cur, c["start"]))
        cur = c["end"]
    if cur < dur:
        keeps.append((cur, dur))
    exp = np.concatenate([x[int(a * SR):int(b * SR)] for a, b in keeps])
    got = A.load_audio(outp)
    n = min(len(exp), len(got))
    xc = correlate(got[:n], exp[:n], mode="full", method="fft")
    lag = int(np.argmax(xc)) - (n - 1)
    norm = np.sqrt(np.sum(got[:n] ** 2) * np.sum(exp[:n] ** 2)) + 1e-12
    rho = float(np.max(xc) / norm)
    assert abs(lag) < SR * 0.03 and rho > 0.9, f"output audio does not match plan: corr={rho:.3f} lag={lag}"
    print(f"ok  output audio matches the planned segments (corr {rho:.3f}, lag {lag/SR*1000:.1f} ms)")

    # 4. no real word was cut
    real = [t for t in truth if t["kind"] == "word"]
    bad = [t for t in real if any(min(t["end"], c["end"]) - max(t["start"], c["start"]) > 0.005 for c in cuts)]
    assert not bad, f"{len(bad)} word(s) clipped"
    print(f"ok  0 of {len(real)} words clipped, with stamps up to 120 ms late / 150 ms early")

    # 5. exports are well-formed
    root = ET.parse(os.path.join(out_dir, "clip.xml")).getroot()
    seq_frames = int(root.find("sequence/duration").text)
    vclips = root.findall("sequence/media/video/track/clipitem")
    assert len(vclips) == len(keeps) and abs(seq_frames - round(kept * FPS)) <= len(keeps)
    ends = [int(c.find("end").text) for c in vclips]
    starts = [int(c.find("start").text) for c in vclips]
    assert starts[0] == 0 and all(starts[i + 1] == ends[i] for i in range(len(ends) - 1)), "timeline has gaps"
    edl = [l for l in open(os.path.join(out_dir, "clip.edl")) if l[:3].isdigit()]
    assert len(edl) == len(keeps)
    print(f"ok  xmeml parses ({len(vclips)} clips, gapless, {seq_frames} frames); EDL has {len(edl)} events")
    print("\nPASS")


if __name__ == "__main__":
    main()
