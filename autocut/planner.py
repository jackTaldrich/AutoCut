"""Turns a word-level transcript + the real audio into a list of safe cuts.

The transcript decides WHAT to remove. The audio decides WHERE the edges go.
Nothing is ever cut inside a protected region:

  protected = (every kept word, extended outward to where the energy actually
               decays, plus pre/post padding)
              U (anything the VAD hears as speech, dilated)

Cuts are only made in the complement of that set.
"""
import re
from dataclasses import dataclass

import numpy as np

from .intervals import complement, dilate, merge, overlap_len, subtract


@dataclass
class Cut:
    start: float
    end: float
    kind: str  # pause | filler | soft_filler | llm | untranscribed | lead | trail

    @property
    def length(self):
        return self.end - self.start


REMOVAL_KINDS = {"filler", "soft_filler", "llm", "untranscribed"}


def norm(w):
    return re.sub(r"[^a-z']", "", w.lower())


# --------------------------------------------------------------------- fillers
def find_fillers(words, cfg):
    """Return {word_index: kind}."""
    toks = [norm(w["text"]) for w in words]
    out = {}
    for i, t in enumerate(toks):
        if t in cfg.fillers:
            out[i] = "filler"
    if not cfg.soft_fillers:
        return out

    def gap_before(i):
        return words[i]["start"] - words[i - 1]["end"] if i > 0 else 9.0

    def gap_after(i):
        return words[i + 1]["start"] - words[i]["end"] if i < len(words) - 1 else 9.0

    for i, t in enumerate(toks):
        if t == "like" and gap_before(i) > 0.12 and gap_after(i) > 0.12:
            out[i] = "soft_filler"
        elif t == "you" and i + 1 < len(toks) and toks[i + 1] == "know" and (gap_before(i) > 0.12 or gap_after(i + 1) > 0.12):
            out[i] = out[i + 1] = "soft_filler"
        elif t == "i" and i + 1 < len(toks) and toks[i + 1] == "mean" and (gap_before(i) > 0.12 or gap_after(i + 1) > 0.12):
            out[i] = out[i + 1] = "soft_filler"
    return out


# ------------------------------------------------------------ boundary refining
def _walk_back(env, s, lo, max_ext):
    i = env.frame_at(s)
    if env.db[i] <= env.thr:
        return s
    limit = env.frame_at(max(lo, s - max_ext))
    while i > limit and env.db[i - 1] > env.thr:
        i -= 1
    return min(s, max(lo, env.time_of(i) - env.hop / 2))


def _walk_fwd(env, e, hi, max_ext):
    i = env.frame_at(e)
    if env.db[i] <= env.thr:
        return e
    limit = env.frame_at(min(hi, e + max_ext))
    while i < limit and env.db[i + 1] > env.thr:
        i += 1
    return max(e, min(hi, env.time_of(i) + env.hop / 2))


def refine_words(words, env, cfg):
    """Only ever EXTENDS a word's span outward (never shrinks it), so the result
    always contains what the transcript claimed plus any audible tail/onset."""
    out, n = [], len(words)
    for k, w in enumerate(words):
        s, e = w["start"], max(w["end"], w["start"] + 0.02)
        prev_e = words[k - 1]["end"] if k > 0 else 0.0
        next_s = words[k + 1]["start"] if k < n - 1 else env.duration
        lo = max(0.0, prev_e if prev_e < s else s - 0.02)
        hi = min(env.duration, next_s if next_s > e else e + 0.02)
        out.append((_walk_back(env, s, lo, cfg.max_extend_onset),
                    _walk_fwd(env, e, hi, cfg.max_extend_offset)))
    return out


# ------------------------------------------------------------------ snapping
def _snap_frame(t, fps, lo, hi, prefer=None):
    """Nearest video-frame boundary within [lo, hi]. prefer='down'/'up' picks the nearest
    boundary on that side first (used to remove a filler completely instead of leaving a sliver)."""
    if not fps:
        return t
    k = round(t * fps)
    cands = [c for c in ((k - 2) / fps, (k - 1) / fps, k / fps, (k + 1) / fps, (k + 2) / fps) if lo - 1e-9 <= c <= hi + 1e-9]
    if not cands:
        return t
    if prefer == "down":
        side = [c for c in cands if c <= t + 1e-9]
    elif prefer == "up":
        side = [c for c in cands if c >= t - 1e-9]
    else:
        side = []
    return min(side or cands, key=lambda c: abs(c - t))


def _kept_side_quiet(env, c, side, dur):
    """Is the audio that SURVIVES next to this edge quiet? Starts 15 ms away to skip the
    25 ms analysis window's smear across the edge."""
    a, b = (c - 0.04, c - 0.015) if side == "start" else (c + 0.015, c + 0.04)
    a, b = max(0.0, a), min(dur, b)
    return b <= a or env.mean_db(a, b) <= env.thr + 2.0


def _place_removal_edge(env, t, fps, side, lo, hi, dur):
    """Nearest frame boundary to t whose kept side is verified quiet. Looks outward first
    (removes the whole word) then inward. None if speech continues across every candidate."""
    g = 1.0 / fps if fps else 0.005
    k = int(np.floor(t / g + 1e-9)) if side == "start" else int(np.ceil(t / g - 1e-9))
    step = -1 if side == "start" else 1
    outward = [(k + step * j) * g for j in range(0, 4)]
    inward = [(k - step * j) * g for j in range(1, 3)]
    for c in outward + inward:
        if lo - 1e-9 <= c <= hi + 1e-9 and _kept_side_quiet(env, c, side, dur):
            return c
    return None


def _quietest(env, t, lo, hi, radius=0.025):
    a, b = max(lo, t - radius), min(hi, t + radius)
    if b <= a:
        return t
    i, j = env.frame_at(a), env.frame_at(b)
    seg = env.db[i:j + 1]
    if len(seg) == 0:
        return t
    best = min(range(len(seg)), key=lambda k: (round(float(seg[k]), 1), abs(env.time_of(i + k) - t)))
    return min(max(env.time_of(i + best), lo), hi)


# ------------------------------------------------------------------- planning
def plan_cuts(words, refined, removed, env, vad, fps, cfg, extra_removed_spans=()):
    """
    words:    [{"text","start","end"}]
    refined:  [(s, e)] from refine_words
    removed:  {word_index: kind}
    vad:      [(s, e)] speech intervals from the VAD ([] to disable that guard)
    extra_removed_spans: [(s, e, kind)] audio-only removals (untranscribed vocalizations)
    returns (cuts, warnings)
    """
    dur, warnings = env.duration, []
    removed_spans = [(refined[i][0], refined[i][1], removed[i]) for i in sorted(removed)]
    removed_spans += list(extra_removed_spans)
    rem_iv = merge([(a, b) for a, b, _ in removed_spans])

    # protected = kept words + padding, minus removed spans; plus VAD guard
    kept_iv = []
    for i, (s, e) in enumerate(refined):
        if i in removed:
            continue
        kept_iv.append((max(0.0, s - cfg.pre_pad), min(dur, e + cfg.post_pad)))
    prot = subtract(merge(kept_iv), rem_iv)
    guard = subtract(dilate(subtract(vad, dilate(rem_iv, 0.04)), cfg.vad_dilate, 0.0, dur), rem_iv)
    protected = merge(prot + guard)
    # "core" = what must never be touched: kept words' real extents (no padding) + VAD speech.
    # Cuts that remove a word may eat into the padding, but never touch it.
    core = merge([(s0, e0) for i, (s0, e0) in enumerate(refined) if i not in removed] + guard)
    HARD = 0.005   # removal edges stay at least this far from a kept word's real extent

    if not protected:
        return [], ["nothing to protect: no kept words and no speech detected; refusing to cut"]

    gaps = complement(protected, 0.0, dur)
    cuts = []
    for g0, g1 in gaps:
        L = g1 - g0
        inside = [(a, b, k) for a, b, k in removed_spans if b > g0 and a < g1]

        if g0 <= 1e-6:                                         # leading silence
            c0, c1, kind = g0, g1 - cfg.lead_keep, "lead"
        elif g1 >= dur - 1e-6:                                 # trailing silence
            c0, c1, kind = g0 + cfg.trail_keep, g1, "trail"
        elif inside:                                           # removed word(s) live here
            last_end = max(b for _, b, _ in inside)
            c0, c1 = g0, max(g1 - cfg.join_keep, min(last_end, g1))
            kind = inside[0][2]
        else:                                                  # natural pause
            S = L + cfg.pre_pad + cfg.post_pad
            if S <= cfg.max_pause:
                continue
            cutlen = S - max(cfg.keep_pause, cfg.pre_pad + cfg.post_pad)
            c0 = g0 + (L - cutlen) / 2
            c1 = c0 + cutlen
            kind = "pause"
        if c1 - c0 < cfg.min_cut:
            continue

        removal = bool(inside) and kind not in ("lead", "trail", "pause")
        if removal:
            before = [e for _, e in core if e <= g0 + 1e-6]
            after = [b for b, _ in core if b >= g1 - 1e-6]
            lo_hard = (max(before) + HARD) if before else 0.0
            hi_hard = (min(after) - HARD) if after else dur
            n0, n1 = c0, c1
            if c0 > 1e-6:
                n0 = _place_removal_edge(env, c0, fps, "start", lo_hard, hi_hard, dur)
            if c1 < dur - 1e-6:
                n1 = _place_removal_edge(env, c1, fps, "end", lo_hard, hi_hard, dur)
            if n0 is None or n1 is None or n1 - n0 < cfg.min_cut:
                warnings.append(f"dropped cut {c0:.2f}-{c1:.2f}s ({kind}): no quiet edge nearby (speech continues across it)")
                continue
            c0, c1 = n0, n1
        else:
            # natural silence: quietest nearby point, then frame grid, never leaving the gap
            c0 = _quietest(env, c0, g0, g1) if c0 > 1e-6 else c0
            c1 = _quietest(env, c1, g0, g1) if c1 < dur - 1e-6 else c1
            if c0 > 1e-6:
                c0 = _snap_frame(c0, fps, g0, g1)
            if c1 < dur - 1e-6:
                c1 = _snap_frame(c1, fps, g0, g1)

        # final safety: look at the KEPT side of each edge (the audio that survives next to the
        # cut). If it is still loud there, speech continues across the edge and cutting would
        # clip it. (The cut side is allowed to be loud: that is the removed filler itself.)
        loud = []
        SMEAR = 0.015
        if c0 > 1e-6 and env.mean_db(max(0.0, c0 - SMEAR - 0.025), max(0.0, c0 - SMEAR)) > env.thr + 2.0:
            loud.append(f"{c0:.2f}s")
        if c1 < dur - 1e-6 and env.mean_db(min(dur, c1 + SMEAR), min(dur, c1 + SMEAR + 0.025)) > env.thr + 2.0:
            loud.append(f"{c1:.2f}s")
        if loud:
            warnings.append(f"dropped cut {c0:.2f}-{c1:.2f}s ({kind}): speech continues across the edge at {', '.join(loud)}")
            continue
        cuts.append(Cut(c0, c1, kind))

    # hard invariant: no cut may overlap protected audio (removal cuts may use the padding,
    # but never touch a kept word's real extent)
    hard = merge([(a - HARD + 0.001, b + HARD - 0.001) for a, b in core])
    clean = []
    for c in cuts:
        bad = overlap_len(c.start, c.end, hard if c.kind in REMOVAL_KINDS else protected)
        if bad > 0.002:
            warnings.append(f"dropped cut {c.start:.2f}-{c.end:.2f}s ({c.kind}): overlaps protected speech by {bad*1000:.0f} ms")
        else:
            clean.append(c)
    return clean, warnings


def untranscribed_spans(words, refined, vad, cfg):
    """VAD speech that overlaps no transcribed word: probably a filler Whisper dropped
    (or a cough/breath). Only used when cfg.cut_untranscribed is set."""
    word_iv = merge([(s, e) for s, e in refined])
    out = []
    for a, b in vad:
        d = b - a
        if cfg.untranscribed_min <= d <= cfg.untranscribed_max and overlap_len(a, b, word_iv) < 0.3 * d:
            out.append((a, b, "untranscribed"))
    return out


def keep_segments(cuts, duration):
    return complement(merge([(c.start, c.end) for c in cuts]), 0.0, duration)
