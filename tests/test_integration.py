"""End to end: synthetic video -> CLI (cached jittered transcript) -> render + XML + EDL."""
import json
import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

import numpy as np
from scipy.io import wavfile
from scipy.signal import correlate

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from autocut import audio as A, pipeline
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

    # 6. clip_start/clip_end (used by the Premiere panel's "cut in place") scope cuts/render to a
    # window of the source, as if only a trimmed timeline clip were being cut
    lo, hi = 3.0, dur - 2.0
    out_dir2 = os.path.join(tmp, "out2")
    res = pipeline.run(src, out_dir2, {"words": words_path, "render": True, "clip_start": lo, "clip_end": hi})
    frame = 1 / FPS  # lo/hi get snapped to the nearest frame inside pipeline.run; allow for that
    assert all(lo - frame <= c["start"] and c["end"] <= hi + frame for c in res["cuts"]), "a cut landed outside the clip window"
    windowed_keeps = [(max(a, lo), min(b, hi)) for a, b in keeps if min(b, hi) - max(a, lo) > 1e-6]
    expected = sum(b - a for a, b in windowed_keeps)
    assert abs(res["new_duration"] - expected) < 1e-3, f"windowed duration {res['new_duration']:.3f}s vs expected {expected:.3f}s"
    dv2 = stream_dur(res["files"]["video"], "v:0")
    assert abs(dv2 - expected) < 2 / FPS, f"windowed render {dv2:.3f}s vs plan {expected:.3f}s"
    print(f"ok  clip_start/clip_end scoped {len(res['cuts'])} cuts and the render to {expected:.2f}s (window {lo:.1f}-{hi:.1f}s)")

    # 7. every job clears the Premiere panel's leftover scratch exports (they are whole-sequence
    # renders, 25 GB apiece, and once filled a disk), but never the one it is reading and never one
    # fresh enough to belong to a pick still in flight
    panel_tmp = os.path.join(tmp, "panel_tmp")
    os.makedirs(panel_tmp)
    stale, mine, fresh, other = [os.path.join(panel_tmp, n) for n in
                                 ("autocut_export_Footage_1.mp4", "autocut_export_Footage_2.mp4",
                                  "autocut_export_Footage_3.mp4", "something_else.mp4")]
    for f in (stale, mine, fresh, other):
        open(f, "wb").write(b"x" * 1024)
    old_time = time.time() - 3600
    for f in (stale, mine, other):
        os.utime(f, (old_time, old_time))
    outsider = os.path.join(tmp, "some_other_video.mp4")
    open(outsider, "wb").write(b"x")
    survivor = os.path.join(panel_tmp, "autocut_export_Seq_999x1.mp4")
    open(survivor, "wb").write(b"y" * 2048)
    os.utime(survivor, (old_time, old_time))        # old enough to prune, if it were eligible
    saved_tmp, pipeline.PANEL_TMP = pipeline.PANEL_TMP, panel_tmp
    try:
        # A job reading media from ANYWHERE ELSE must not touch the panel's exports. Without this
        # the test suite itself deleted a real 315 MB export (2026-11-08): every pipeline.run pruned
        # the real ~/.autocut/tmp no matter which file the job was actually about.
        freed_outside = pipeline.prune_panel_exports(keep=outsider)
        survived = os.path.exists(survivor)      # must still be here: that job was not a panel job
        freed = pipeline.prune_panel_exports(keep=mine)   # this one is, so it does prune
    finally:
        pipeline.PANEL_TMP = saved_tmp
    assert freed_outside == 0 and survived, "a job on unrelated media pruned the panel's exports"
    assert not os.path.exists(stale), "a stale panel export survived the cleanup"
    assert os.path.exists(mine), "the cleanup deleted the export the job is reading"
    assert os.path.exists(fresh), "the cleanup deleted an export written seconds ago"
    assert os.path.exists(other), "the cleanup deleted a file that is not a panel export"
    # the stale export (1024 B) plus the one left over from the guard check above (2048 B): both are
    # old panel exports and neither is the file this job is reading
    assert freed == 1024 + 2048, f"reported {freed} bytes freed, expected {1024 + 2048}"
    print("ok  only a panel job prunes panel exports (a job on other media leaves them alone)")
    print("ok  panel scratch exports pruned (stale gone; current, fresh and unrelated files kept)")
    check_single_cache_slot(tmp)
    print("\nPASS")


def check_single_cache_slot(tmp):
    """The cache holds exactly one entry: a different sequence wipes the previous one.

    The user's requirement, 2026-11-08: "a cache only persists until something changes (different
    sequence/clip/project) ... never more than one cache stored". The clip WINDOW is deliberately
    not part of the key — it changes neither the audio nor its transcript — so this checks identity,
    not the window.
    """
    from autocut import cache
    real_dir = cache.CACHE_DIR
    cache.CACHE_DIR = os.path.join(tmp, "cachetest")
    try:
        # A panel export is content-addressed by its own name, so the SAME sequence re-exported
        # to a fresh file still hits the cached transcript — that is the whole point of the slot.
        e1 = os.path.join(tmp, "autocut_export_Edits_1717849x2.aif")
        e1b = os.path.join(tmp, "copy", "autocut_export_Edits_1717849x2.aif")
        e2 = os.path.join(tmp, "autocut_export_Edits_1600000x2.aif")
        k1 = cache.key_for(e1, "small.en")
        assert k1 == cache.key_for(e1b, "small.en"), "a re-export of the same sequence must reuse the slot"
        assert k1 != cache.key_for(e2, "small.en"), "a changed sequence must get a new slot"
        assert k1 != cache.key_for(e1, "medium.en"), "a different model must get a new slot"
        # No caller metadata may enter the key: two tools asking about one file must agree, or they
        # wipe each other's transcript (the bug behind "optimize the transcribing process").
        assert k1 == cache.key_for(e1, "small.en"), "the key must be stable"
        k2 = cache.key_for(e2, "small.en")

        d1, _ = cache.use(k1)
        open(os.path.join(d1, "words.json"), "w").write("[]")
        assert os.listdir(cache.CACHE_DIR) == [k1]

        d2, freed = cache.use(k2)                 # a different sequence arrives
        assert os.listdir(cache.CACHE_DIR) == [k2], "the old slot was not removed"
        assert not os.path.exists(os.path.join(d1, "words.json")), "stale transcript survived"
        assert freed > 0, "nothing was reported as freed"

        d2b, freed2 = cache.use(k2)               # the same one again must not wipe itself
        assert d2b == d2 and freed2 == 0, "re-using the same key cleared its own cache"
        print("ok  cache holds one slot only (a different sequence wipes it; the same one is kept)")
    finally:
        cache.CACHE_DIR = real_dir

if __name__ == "__main__":
    main()
