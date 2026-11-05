"""Does the planner clip words when the transcript timestamps are bad?
Compares timestamp-trusting baselines against autocut, then sweeps timestamp error and noise
to find where autocut itself breaks."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from autocut import audio as A
from autocut import planner
from autocut.config import Config
from synth import SR, jittered_transcript, make_clip

FPS = 30.0
SEEDS = range(40)


def naive_cuts(words, cfg, margin):
    """Cut every gap longer than max_pause straight from the transcript timestamps.
    margin = silence left on each side of the cut (0 = cut exactly between the stamps)."""
    return [(a["end"] + margin, b["start"] - margin) for a, b in zip(words, words[1:])
            if b["start"] - a["end"] > cfg.max_pause and b["start"] - a["end"] - 2 * margin > 0.05]


def clipped(truth, cuts, tol=0.005):
    return [t for t in truth if any(min(t["end"], c1) - max(t["start"], c0) > tol for c0, c1 in cuts)]


def min_margin(truth, cuts):
    """Smallest distance (s) between a cut edge and a real word's acoustic extent."""
    m = 9.0
    for t in truth:
        for c0, c1 in cuts:
            if c1 <= t["start"]:
                m = min(m, t["start"] - c1)
            elif c0 >= t["end"]:
                m = min(m, c0 - t["end"])
            else:
                m = min(m, -(min(t["end"], c1) - max(t["start"], c0)))
    return m


def covered(t, cuts):
    """fraction of a truth interval covered by cuts"""
    L = t["end"] - t["start"]
    return sum(max(0.0, min(t["end"], c1) - max(t["start"], c0)) for c0, c1 in cuts) / L


def run(late, early, noise=0.0025, label=""):
    cfg = Config()
    tot = n0 = n150 = nours = 0
    nfill = nfill_cut = ndropped = nvoiced = 0
    margins = []
    for seed in SEEDS:
        x, truth = make_clip(seed, noise=noise)
        words = jittered_transcript(truth, seed, late_start=late, early_end=early)
        real = [t for t in truth if t["kind"] == "word"]
        tot += len(real)
        n0 += len(clipped(real, naive_cuts(words, cfg, 0.0)))
        n150 += len(clipped(real, naive_cuts(words, cfg, 0.15)))
        env = A.Envelope(x)
        removed = planner.find_fillers(words, cfg)
        refined = planner.refine_words(words, env, cfg)
        cuts, warns = planner.plan_cuts(words, refined, removed, env, [], FPS, cfg)
        ndropped += len(warns)
        cc = [(c.start, c.end) for c in cuts]
        fill = [t for t in truth if t["kind"] == "filler"]
        nfill += len(fill)
        nfill_cut += sum(covered(t, cc) >= 0.9 for t in fill)
        nours += len(clipped(real, cc))
        nvoiced += len(clipped([{'start': t['cs'], 'end': t['ce']} for t in real], cc))
        margins.append(min_margin(real, cc))
    print(f"{label:30s} words={tot:3d} | clipped: naive(0ms margin)={n0:3d}  naive(150ms margin)={n150:3d}  "
          f"autocut={nours:3d} (voiced part only: {nvoiced:2d}) | fillers removed {nfill_cut}/{nfill} | min margin={min(margins)*1000:5.0f} ms")
    return nours, nfill_cut, nfill


if __name__ == "__main__":
    print("clipped = a cut overlaps a real word's acoustic extent by > 5 ms. 40 clips, ~660 words each row.\n")
    print("-- timestamp error sweep (quiet room) --")
    fails = []
    for late, early in [(0, 0), (0.06, 0.08), (0.12, 0.15), (0.20, 0.25), (0.30, 0.35), (0.45, 0.50)]:
        n, fc, ft = run(late, early, label=f"stamps late<={late*1000:.0f} early<={early*1000:.0f} ms")
        if late <= 0.12 and n:
            fails.append(("clipped words at stamps", late))
        if late <= 0.12 and fc < 0.9 * ft:
            fails.append(("fillers not removed at stamps", late, f"{fc}/{ft}"))
    print("\n-- background noise sweep (stamps late<=120, early<=150 ms) --")
    for noise, name in [(0.0025, "-52 dBFS (quiet room)"), (0.01, "-40 dBFS"), (0.03, "-30 dBFS (noisy)"), (0.06, "-24 dBFS (very noisy)")]:
        n, fc, ft = run(0.12, 0.15, noise=noise, label=f"noise {name}")
        if noise <= 0.01 and n:
            fails.append(("clipped words at noise", noise))
    print("\nPASS" if not fails else f"\nFAIL: {fails}")
    sys.exit(1 if fails else 0)
