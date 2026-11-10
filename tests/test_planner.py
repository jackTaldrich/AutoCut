"""Does the planner clip words when the transcript timestamps are bad?
Compares timestamp-trusting baselines against autocut, then sweeps timestamp error and noise
to find where autocut itself breaks."""
import os
import re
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


# Filler matching is the one part of this that real speech, not synthetic speech, decides: Whisper
# spells a stretched filler however long it sounded ("ummmm"), so an exact word-set match misses
# most of them. This checks the spellings match and, just as important, that ordinary words don't.
def check_filler_matching():
    cfg = Config()
    def hit(text):
        return 0 in planner.find_fillers([{"text": text, "start": 0.0, "end": 0.3}], cfg)

    should = ["um", "Um,", "UM", "ummmm", "uh", "uhhh", "uhhmm", "erm", "errrr", "hmmmm", "mm", "mmmm", "mhm", "ahh", "ehh"]
    should_not = ["word", "the", "I", "mean", "like", "am", "home", "me", "m", "a", "hum", "uh-huh", "mom", "him"]
    bad = [t for t in should if not hit(t)] + [t for t in should_not if hit(t)]
    # candidates are diagnostics only: listed for the report, never cut
    words = [{"text": t, "start": float(i), "end": float(i) + 0.3} for i, t in enumerate(["huh", "ooh", "ahem", "um", "the", "am"])]
    found = planner.find_fillers(words, cfg)
    cands = [t for _, t in planner.filler_candidates(words, found)]
    if sorted(cands) != ["ahem", "huh", "ooh"]:
        bad.append(f"candidates were {cands}")
    # an explicit word set still means exactly that set (plus its own stretched spellings)
    cfg.fillers = {"um"}
    if not hit("ummm") or hit("uh"):
        bad.append("an explicit --fillers list leaked other words")
    print(f"{'filler spellings':30s} {len(should)} stretched/cased spellings matched, {len(should_not)} ordinary words not"
          if not bad else f"filler matching FAILED: {bad}")
    return bad


# A filler the speaker runs straight through has no silence either side, so removing it outright
# would clip the words around it and the cut is correctly dropped. Shortening it from the INSIDE is
# always available though, and that is what this pins: the long "uh" gets shorter, and neither
# neighbour is touched. Measured on real speech (2026-11-06) this is the difference between 1 and 9
# filler cuts in three minutes, because real fillers are almost never surrounded by silence.
def check_filler_shortening():
    """filler_trim must refuse to cut through a filler's own sustained vocalisation.

    This used to assert the opposite — that a long uniform "uhhh" gets trimmed to 0.20s — because
    the cut position was arithmetic (a + keep_filler/2) and never looked at the audio. On real
    speech that put the edges at a median peak of -9.8 dB, i.e. straight through speech, and the
    user heard clipped words (2026-11-08). The mechanism is audio-grounded now and OFF by default;
    what is pinned here is the refusal, plus the one shape where trimming is genuinely safe.
    """
    import numpy as np
    from synth import vowel
    rng = np.random.default_rng(7)
    cfg, bad = Config(), []
    cfg.trim_fillers = True    # force the mechanism on; it must still refuse the unsafe case
    # "hello" | a 0.70s uniform "uhhh" | "world", butted together with no gaps at all. There is no
    # quiet point anywhere inside that filler, so every possible cut would splice mid-vowel.
    parts = [np.zeros(int(0.5 * SR)), vowel(0.50, 120, rng), vowel(0.70, 110, rng, amp=0.12),
             vowel(0.50, 125, rng), np.zeros(int(0.5 * SR))]
    x = (np.concatenate(parts) + rng.normal(0, 0.0025, sum(len(p) for p in parts))).astype(np.float32)
    words = [{"text": "hello", "start": 0.50, "end": 1.00},
             {"text": "uh", "start": 1.00, "end": 1.70},
             {"text": "world", "start": 1.70, "end": 2.20}]
    env = A.Envelope(x)
    refined = planner.refine_words(words, env, cfg)
    cuts, warns = planner.plan_cuts(words, refined, {1: "filler"}, env, A.speech_intervals(x), FPS, cfg)
    if [c for c in cuts if c.kind == "filler_trim"]:
        bad.append("trimmed through a uniform filler — every edge there is mid-vowel")
    if not any("no quiet edge" in w for w in warns):
        bad.append(f"expected the filler to be dropped with a reason, got {warns}")
    for c in cuts:  # nothing may touch either neighbour's acoustic extent
        for lo, hi in (refined[0], refined[2]):
            if min(c.end, hi) - max(c.start, lo) > 0.005:
                bad.append(f"cut {c.start:.2f}-{c.end:.2f}s clips a word at {lo:.2f}-{hi:.2f}s")

    # The safe shape, as a unit test of the function itself: a span whose ENDS are quiet and whose
    # middle is the vocalisation. The cut must land in the quiet parts, which is what makes the
    # splice inaudible — and it must be chosen by the audio, not by an offset.
    quiet, loud = vowel(0.14, 110, rng, amp=0.004), vowel(0.34, 110, rng, amp=0.12)
    y = np.concatenate([np.zeros(int(0.4 * SR)), vowel(0.30, 120, rng), quiet, loud, quiet,
                        vowel(0.30, 125, rng), np.zeros(int(0.4 * SR))]).astype(np.float32)
    y = (y + rng.normal(0, 0.0025, len(y))).astype(np.float32)
    env2 = A.Envelope(y)
    a, b = 0.70, 0.70 + 0.14 + 0.34 + 0.14
    got = planner._shorten_filler(env2, [(a, b, "filler")], FPS, cfg)
    if not got:
        bad.append("refused to trim a filler with quiet ends, where a safe cut does exist")
    else:
        c0, c1 = got
        med = float(np.median(env2.db[env2.frame_at(a):env2.frame_at(b)]))
        el, er = env2.peak_db(c0 - 0.04, c0 - 0.015), env2.peak_db(c1 + 0.015, c1 + 0.04)
        if not (a <= c0 < c1 <= b):
            bad.append(f"the trim {c0:.3f}-{c1:.3f}s left the filler's span {a:.2f}-{b:.2f}s")
        if max(el, er) > med:
            bad.append(f"the trim edges ({el:.0f}/{er:.0f} dB) are louder than the span median ({med:.0f} dB)")

    # tighten_removal hands back silence, never anything audible
    s0, e0 = planner.tighten_removal(env, 1.00, 2.60)      # span claims 1.6s; audio stops at 2.20
    if e0 > 2.30 or s0 > 1.05:
        bad.append(f"tighten_removal kept silence: {s0:.2f}-{e0:.2f}s of a claimed 1.00-2.60s")
    print(f"{'filler shortening':30s} refused inside a uniform filler, cut in the quiet part when one "
          f"exists, over-long span tightened to {s0:.2f}-{e0:.2f}s" if not bad else f"filler shortening FAILED: {bad}")
    return bad


def check_no_loud_cut_edges():
    """With the shipped defaults, no cut may have speech beside it — checking EVERY kind.

    The bug this pins (2026-11-08): `filler_trim` cuts sliced through audio up to -4.6 dB and
    `edge_safety` excluded that kind from its own check, so a run reported "clean" while the user
    could hear clipped words. Both halves are covered here — the planner must not emit such a cut
    with the defaults, and the check must not look away from any kind.
    """
    import numpy as np
    from synth import vowel
    rng = np.random.default_rng(11)
    cfg, bad = Config(), []
    # A filler the speaker runs straight through: no silence anywhere around it, so removing it
    # outright is refused — exactly the case that used to fall back to trimming.
    parts = [np.zeros(int(0.5 * SR)), vowel(0.50, 120, rng), vowel(0.70, 110, rng, amp=0.12),
             vowel(0.50, 125, rng), np.zeros(int(0.5 * SR))]
    x = (np.concatenate(parts) + rng.normal(0, 0.0025, sum(len(p) for p in parts))).astype(np.float32)
    words = [{"text": "hello", "start": 0.50, "end": 1.00},
             {"text": "uh", "start": 1.00, "end": 1.70},
             {"text": "world", "start": 1.70, "end": 2.20}]
    env = A.Envelope(x)
    refined = planner.refine_words(words, env, cfg)
    cuts, _w = planner.plan_cuts(words, refined, {1: "filler"}, env, A.speech_intervals(x), FPS, cfg)
    if any(c.kind == "filler_trim" for c in cuts):
        bad.append("filler_trim must be opt-in (cfg.trim_fillers) — it cuts through speech")
    for c in cuts:
        for a, b in ((max(0.0, c.start - 0.04), max(0.001, c.start - 0.015)),
                     (min(env.duration, c.end + 0.015), min(env.duration, c.end + 0.04))):
            if b <= a:
                continue
            if env.peak_db(a, b) > env.pk_thr + 6:
                bad.append(f"cut {c.start:.2f}-{c.end:.2f}s ({c.kind}) has a "
                           f"{env.peak_db(a, b):.0f} dB peak beside it (floor {env.pk_thr:.0f})")
    # and the instrument itself must not exempt a kind
    from autocut.pipeline import edge_safety
    loud = planner.Cut(1.20, 1.40, "filler_trim")
    e = edge_safety(env, [loud], cfg)
    if e is None or e["peak_db"] < env.pk_thr:
        bad.append("edge_safety ignored a filler_trim cut — that exclusion hid real clipping")
    print(f"{'loud cut edges':30} {'none with the defaults; edge_safety exempts no kind' if not bad else bad}")
    return bad


# A stutter and a deliberate repetition look identical in the transcript — "the the" either way.
# What tells them apart is that the stutter's first go is cut short and the second follows
# immediately. Measured on a real lecture, getting this wrong would have deleted someone reading
# bit strings aloud and repeating technical terms on purpose, so both directions are
# pinned here.
def check_stutter_detection():
    cfg, bad = Config(), []

    def words(pairs):
        out, t = [], 0.0
        for text, dur, gap in pairs:
            out.append({"text": text, "start": t, "end": t + dur})
            t += dur + gap
        return out

    stuttered = words([("I", 0.20, 0.10), ("the", 0.08, 0.00), ("the", 0.22, 0.10), ("point", 0.30, 0.0)])
    got = planner.find_stutters(stuttered, {}, cfg)
    if got != {1: "stutter"}:
        bad.append(f"a cut-short 'the the' should drop word 1, got {got}")

    deliberate = words([("very", 0.26, 0.05), ("very", 0.28, 0.05), ("good", 0.30, 0.0)])
    if planner.find_stutters(deliberate, {}, cfg):
        bad.append("an evenly-spoken 'very very' is emphasis, not a stutter")

    spaced = words([("the", 0.10, 0.60), ("the", 0.24, 0.0)])     # half a second apart
    if planner.find_stutters(spaced, {}, cfg):
        bad.append("two 'the's half a second apart are not a stutter")

    digits = words([("one", 0.08, 0.00), ("one", 0.26, 0.0)])     # reading a bit string
    if planner.find_stutters(digits, {}, cfg):
        bad.append("repeated number words are content in technical material, not stutters")

    # fillers are stepped over, so "the uh the" reads as "the the"
    through = words([("the", 0.08, 0.00), ("uh", 0.20, 0.00), ("the", 0.24, 0.0)])
    if planner.find_stutters(through, planner.find_fillers(through, cfg), cfg) != {0: "stutter"}:
        bad.append("a filler between the two attempts should not hide the stutter")

    print(f"{'stutters':30s} cut-short repeats caught; emphasis, spacing, digits and fillers handled"
          if not bad else f"stutter detection FAILED: {bad}")
    return bad


# Claude picks the words, so everything that can go wrong in the AUDIO has to be impossible by the
# time its choice reaches a cut. Measured over every pair of anchors in the sweep: a removal between
# two anchors takes all of its own words and touches none of the others, including with a bad aligner.
def check_range_cuts():
    cfg, bad = Config(), []
    wrong = pairs = anchors_total = 0
    for late, early in [(0, 0), (0.06, 0.08), (0.12, 0.15)]:
        for seed in SEEDS:
            x, truth = make_clip(seed)
            words = jittered_transcript(truth, seed, late_start=late, early_end=early)
            env = A.Envelope(x)
            refined = planner.refine_words(words, env, cfg)
            anchors = planner.find_anchors(refined, env, [], FPS, cfg)
            anchors_total += len(anchors)
            piece_of = {i: 0 for i in range(len(words))}
            pieces = [(0.0, env.duration)]
            for k, an in anchors.items():
                # the silence really is between those two words, not one word over
                if ((an.cut_starts_at is not None and an.cut_starts_at < truth[k]["end"] - 0.005)
                        or (an.cut_ends_at is not None and an.cut_ends_at > truth[k + 1]["start"] + 0.005)):
                    wrong += 1
            ks = sorted(k for k, an in anchors.items() if an.cut_starts_at is not None and an.cut_ends_at is not None)
            for a, b in zip(ks, ks[2:]):                 # a removal from just after one anchor to just before another
                cut, why = planner.range_cut(a + 1, b, anchors, piece_of, pieces, refined, env, cfg)
                if cut is None:
                    bad.append(f"seed {seed}: refused words between two anchors: {why}")
                    continue
                pairs += 1
                kept = truth[:a + 1] + truth[b + 1:]
                gone = truth[a + 1:b + 1]
                cc = [(cut.start, cut.end)]
                if clipped(kept, cc):
                    bad.append(f"seed {seed}: range cut {cut.start:.2f}-{cut.end:.2f}s clipped a kept word")
                # the same 5 ms that `clipped` allows, applied to the other side of the cut. A moment
                # stays as far from the KEPT word as it can, which is what keeps that word whole, so a
                # removed word's fading end may survive within the search reach if it is itself quiet.
                moment = anchors[a].length == 0 or anchors[b].length == 0
                allowed = cfg.moment_reach / FPS if moment else 0.005
                if any((1 - covered(t, cc)) * (t["end"] - t["start"]) > allowed for t in gone):
                    bad.append(f"seed {seed}: range cut left part of a removed word behind")
                loud = env.pk_thr + cfg.moment_margin
                if moment and any(env.sample_peak_db(t["start"], cut.start) > loud or env.sample_peak_db(cut.end, t["end"]) > loud
                                  for t in gone):
                    bad.append(f"seed {seed}: what a moment left of a removed word is audible")
                if abs(cut.start * FPS - round(cut.start * FPS)) > 1e-6 or abs(cut.end * FPS - round(cut.end * FPS)) > 1e-6:
                    bad.append(f"seed {seed}: range cut off the frame grid")
    if wrong:
        bad.append(f"{wrong} of {anchors_total} anchors were matched to the wrong word boundary")

    # A silence inside one claimed word (a stop's closure, or a merged token) says nothing about
    # which words it falls between, so it must not become somewhere a removal can start.
    import numpy as np
    from synth import vowel
    rng = np.random.default_rng(3)
    tone = lambda d: vowel(d, 120, rng)
    gap = lambda d: np.zeros(int(d * SR))
    y = np.concatenate([gap(0.5), tone(0.3), gap(0.3), tone(0.2), gap(0.2), tone(0.2), gap(0.3), tone(0.3), gap(0.5)])
    y = (y + rng.normal(0, 0.0025, len(y))).astype(np.float32)
    # word 1 claims a span that runs across the 0.2 s silence inside it; words 0 and 2 are honest
    w = [{"text": "aa", "start": 0.5, "end": 0.8}, {"text": "bb", "start": 1.1, "end": 1.7}, {"text": "cc", "start": 2.0, "end": 2.3}]
    env = A.Envelope(y)
    ref = planner.refine_words(w, env, cfg)
    an = planner.find_anchors(ref, env, [], FPS, cfg)
    if sorted(an) != [0, 1]:
        bad.append(f"expected anchors at the two real gaps only, got {sorted(an)}")
    all_live = {0: 0, 1: 0, 2: 0}
    if planner.range_cut(1, 1, {0: an[0]}, all_live, [(0.0, env.duration)], ref, env, cfg)[0] is not None:
        bad.append("a removal with no silence at its end must be refused, not moved")

    # Already-cut sequences: the edge of a piece needs no anchor, and a range across pieces is refused.
    two = {0: 0, 1: 0, 2: 1}
    pieces = [(0.0, 1.9), (1.95, env.duration)]
    cut, _ = planner.range_cut(2, 2, an, two, pieces, ref, env, cfg)
    if cut is None or abs(cut.start - 1.95) > 1e-9 or abs(cut.end - env.duration) > 1e-9:
        bad.append(f"a range filling a piece should run edge to edge, got {cut}")
    if planner.range_cut(1, 2, an, two, pieces, ref, env, cfg)[0] is not None:
        bad.append("a range across an earlier cut must be refused")

    # A brief dip between two words is enough to cut on. Words that run together give nothing.
    z = np.concatenate([gap(0.5), tone(0.3), gap(0.09), tone(0.3), tone(0.3), gap(0.5)])
    z = (z + rng.normal(0, 0.0025, len(z))).astype(np.float32)
    w3 = [{"text": "aa", "start": 0.5, "end": 0.8}, {"text": "bb", "start": 0.89, "end": 1.19}, {"text": "cc", "start": 1.19, "end": 1.49}]
    env3 = A.Envelope(z)
    ref3 = planner.refine_words(w3, env3, cfg)
    an3 = planner.find_anchors(ref3, env3, [], FPS, cfg)
    if sorted(an3) != [0]:
        bad.append(f"expected a moment at the 90 ms dip only, got {sorted(an3)}")
    else:
        for name, edge in (("start", an3[0].cut_starts_at), ("end", an3[0].cut_ends_at)):
            if edge is None or not 0.795 <= edge <= 0.895 or abs(edge * FPS - round(edge * FPS)) > 1e-6:
                bad.append(f"the {name} edge of a moment must be on the grid, inside the dip, got {edge}")
        three = {0: 0, 1: 0, 2: 0}
        cut, why = planner.range_cut(0, 0, an3, three, [(0.0, env3.duration)], ref3, env3, cfg)
        if cut is None or cut.end > 0.895:
            bad.append(f"removing the word before a moment should stop at the next word, got {cut} ({why})")
        if planner.range_cut(0, 1, an3, three, [(0.0, env3.duration)], ref3, env3, cfg)[0] is not None:
            bad.append("no dip between the last two words, so a removal ending there must be refused")

    # Reaching the edge of a clip takes whatever lies between it and the word. Silence may go;
    # an intro or an outro the transcript never mentioned may not.
    cut, _ = planner.range_cut(0, 0, an, all_live, [(0.0, env.duration)], ref, env, cfg)
    if cut is None or cut.start != 0.0 or cut.end != an[0].cut_ends_at:
        bad.append(f"silence before the first word should go with it, got {cut}")
    y = np.concatenate([gap(0.5), tone(0.8), gap(0.6), tone(0.3), gap(0.5), tone(0.3), gap(0.6), tone(0.8), gap(0.5)])
    y = (y + rng.normal(0, 0.0025, len(y))).astype(np.float32)
    w = [{"text": "aa", "start": 1.9, "end": 2.2}, {"text": "bb", "start": 2.7, "end": 3.0}]
    env2 = A.Envelope(y)
    ref2 = planner.refine_words(w, env2, cfg)
    an2 = planner.find_anchors(ref2, env2, [], FPS, cfg)
    if sorted(an2) != [0]:
        bad.append(f"expected one anchor between the two words, got {sorted(an2)}")
    both = {0: 0, 1: 0}
    whole = [(0.0, env2.duration)]
    if planner.range_cut(0, 0, an2, both, whole, ref2, env2, cfg)[0] is not None:
        bad.append("removing the first word must not take the unmentioned intro before it")
    if planner.range_cut(1, 1, an2, both, whole, ref2, env2, cfg)[0] is not None:
        bad.append("removing the last word must not take the unmentioned outro after it")
    cut, _ = planner.range_cut(0, 0, an2, both, [(1.6, env2.duration)], ref2, env2, cfg)
    if cut is None or cut.start != 1.6:
        bad.append(f"once the intro is off the timeline the first word can reach the edge, got {cut}")

    held = planner.pause_cuts_to_keep([planner.Cut(an[0].silence_start + .05, an[0].silence_end - .05, "pause"),
                                       planner.Cut(an[1].silence_start + .05, an[1].silence_end - .05, "pause")], an, [1])
    if len(held) != 1 or held[0].start < an[1].silence_start:
        bad.append(f"keep_pauses should hold exactly the pause asked for, got {held}")
    print(f"{'range cuts':30s} {pairs} ranges, {anchors_total} anchors: whole words out, kept words untouched, on the grid"
          if not bad else f"range cuts FAILED: {bad[:6]}")
    return bad


def check_claude_reply_handling():
    from autocut import llm
    bad = []
    live = set(range(10))
    got = llm.clean_edit({"summary": "s", "keep_pauses": [3, "x", 3], "removals": [
        {"first_word": 5, "last_word": 6, "type": "retake", "confidence": "high", "reason": "r"},
        {"first_word": 6, "last_word": 7, "type": "retake", "confidence": "high", "reason": "overlaps"},
        {"first_word": 8, "last_word": 2, "type": "retake", "confidence": "high", "reason": "backwards"},
        {"first_word": 8, "last_word": 99, "type": "retake", "confidence": "high", "reason": "unknown word"},
        {"first_word": 1, "last_word": 1, "type": "made_up", "confidence": "certain", "reason": "r"},
    ]}, live)
    if [(r["first_word"], r["last_word"]) for r in got["removals"]] != [(1, 1), (5, 6)]:
        bad.append(f"kept the wrong removals: {got['removals']}")
    if got["dropped"] != 3 or got["keep_pauses"] != [3]:
        bad.append(f"dropped {got['dropped']}, keep_pauses {got['keep_pauses']}")
    if got["removals"][0]["type"] != "other" or got["removals"][0]["confidence"] != "low":
        bad.append("an unknown type or confidence should fall back to the cautious value")

    x, truth = make_clip(2)
    words = jittered_transcript(truth, 2)
    cfg = Config()
    env = A.Envelope(x)
    ref = planner.refine_words(words, env, cfg)
    an = planner.find_anchors(ref, env, [], FPS, cfg)
    piece_of = {i: 0 for i in range(len(words))}
    text = llm.build_transcript(words, ref, env, an, {}, {}, [], piece_of, [(0.0, env.duration)])

    # Untranscribed speech: only what is still on the timeline, and where it is heard.
    first = words[0]["start"] - 0.05
    end0 = (words[3]["start"] + words[3]["end"]) / 2 - 0.001
    start1 = words[5]["start"]
    two_pieces = [(first, end0), (start1, env.duration)]
    live2 = {i: (0 if i < 3 else 1) for i in range(len(words)) if i not in (3, 4)}
    heard = [(first - 0.2, first - 0.14),                       # before the clip: 0.06
             (end0 - 0.03, end0 - 0.01),                        # end of the first piece: 0.02
             (end0 + 0.002, end0 + 0.052),                      # in the part already cut: 0.05
             (start1 + 0.001, start1 + 0.031),                  # just after word 5: 0.03
             (env.duration - 0.05, env.duration - 0.01)]        # after the last word: 0.04
    shown = llm.build_transcript(words, ref, env, an, {}, {}, heard, live2, two_pieces)
    if "[speech 0.06s]" in shown or "[speech 0.05s]" in shown:
        bad.append("Claude was told about speech that is not on the timeline")
    at = lambda pat: re.search(pat, shown).start()
    if at(r"\[speech 0\.02s\]") > at(r"\[already cut\]"):
        bad.append("speech at the end of a piece must be read before the cut that follows it")
    if not at(r"(?<!\d)5:") < at(r"\[speech 0\.03s\]") < at(r"(?<!\d)6:"):
        bad.append("speech must be placed among the words of its own piece")
    if not shown.rstrip().endswith("[speech 0.04s]"):
        bad.append("speech after the last word must not be dropped")

    if not all(f"{i}:" in text for i in range(len(words))):
        bad.append("the transcript left out a word: Claude is meant to read all of it")
    if text.count("|") < len(an):
        bad.append("an anchor is missing from what Claude was shown")
    if any(f"{words[i]['start']:.2f}" in text for i in range(len(words))):
        bad.append("Claude was shown a word timestamp; it must only ever choose words")
    print(f"{'Claude reply handling':30s} junk, overlaps and unknown words refused; every word and anchor shown, no timestamps"
          if not bad else f"Claude reply handling FAILED: {bad}")
    return bad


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
    print()
    fails += check_filler_matching()
    fails += check_filler_shortening()
    fails += check_no_loud_cut_edges()
    fails += check_stutter_detection()
    fails += check_range_cuts()
    fails += check_claude_reply_handling()
    print("\nPASS" if not fails else f"\nFAIL: {fails}")
    sys.exit(1 if fails else 0)
