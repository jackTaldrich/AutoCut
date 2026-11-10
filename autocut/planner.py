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
    kind: str  # pause | filler | soft_filler | filler_trim | stutter | llm | untranscribed | lead | trail

    @property
    def length(self):
        return self.end - self.start


REMOVAL_KINDS = {"filler", "soft_filler", "filler_trim", "stutter", "llm", "untranscribed"}


def norm(w):
    return re.sub(r"[^a-z']", "", w.lower())


# Runs of the same letter squeezed to one: "ummmm" -> "um", "uhhh" -> "uh", "errrr" -> "er".
# Whisper spells a stretched filler however long it sounded, so an exact word-set match alone misses
# most real ones; the set stays the source of truth and this only matches the same word drawn out.
def collapse_repeats(t):
    return re.sub(r"(.)\1+", r"\1", t)


# Shaped like a filler without being one the set covers — pure diagnostics for the report, never
# cut. The vowel+h/m alphabet with an h/m ending catches "huh", "heh", "ooh", "uhuh", "ahem";
# NOT_FILLERS drops the handful of real English words with the same shape, which would otherwise
# swamp the list on any real transcript.
FILLER_SHAPE = re.compile(r"^[uaeohm]{1,6}[hm]$")
NOT_FILLERS = {"am", "ham", "hem", "hum", "mum", "ohm", "oh"}


# --------------------------------------------------------------------- fillers
def find_fillers(words, cfg):
    """Return {word_index: kind}."""
    toks = [norm(w["text"]) for w in words]
    collapsed = {collapse_repeats(f) for f in cfg.fillers}
    out = {}
    for i, t in enumerate(toks):
        # len >= 2 on the collapsed route so a lone "m" (an initial, say) can't match via "mm".
        if t in cfg.fillers or (len(t) > 1 and collapse_repeats(t) in collapsed):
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


def filler_candidates(words, found):
    """[(index, text)] of tokens that look like a filler the set doesn't cover.

    Filler matching is an exact match against the word set (plus repeat-collapsing), so a spelling
    Whisper invents is silently kept, and nothing has ever checked the set against real speech. This
    is the list to read after a real run to decide what the set is missing.
    """
    out = []
    for i, w in enumerate(words):
        t = norm(w["text"])
        if i not in found and t not in NOT_FILLERS and FILLER_SHAPE.match(t):
            out.append((i, w["text"].strip()))
    return out


# Words that repeat for real reasons in technical material: someone reading out digits and
# symbols is not stuttering.
NUMBER_WORDS = {"zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"}


def find_stutters(words, fillers, cfg):
    """{word_index: "stutter"} — a word said twice running where the first go is a cut-off attempt.

    Text alone cannot tell a stutter from deliberate repetition, and on real material it is mostly
    the latter: in a 26-minute lecture, 23 single-word repeats and 69 phrases restarted within 12
    seconds were nearly all a teacher repeating terminology on purpose. Cutting those would delete
    the content. What separates a disfluency is its ACOUSTIC shape — the first attempt is cut short
    and the second follows immediately — so that, not the text match, is what this keys on. Fillers
    are stepped over so "the uh the" reads as "the the".

    Marks the FIRST attempt for removal: the last one is the complete one.
    """
    out, live = {}, [i for i in range(len(words)) if norm(words[i]["text"]) and i not in fillers]
    for k in range(1, len(live)):
        i, j = live[k - 1], live[k]
        word = norm(words[i]["text"])
        if word != norm(words[j]["text"]) or len(word) < 2 or word in NUMBER_WORDS:
            continue
        gap = words[j]["start"] - words[i]["end"]
        first, second = words[i]["end"] - words[i]["start"], words[j]["end"] - words[j]["start"]
        if 0 < second and gap <= cfg.stutter_gap and first <= cfg.stutter_ratio * second and first <= 0.5:
            out[i] = "stutter"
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


def _kept_side_quiet(env, c, side, dur, margin=2.0):
    """Is the audio that SURVIVES next to this edge quiet? Starts 15 ms away to skip the
    25 ms analysis window's smear across the edge.

    Both measures have to agree. Mean energy says whether speech is present; the PEAK says whether
    a consonant burst is, and a burst is what mean energy hides — measured on real speech, 12% of
    the frames this check would call quiet on energy alone contain a transient above the peak
    threshold. Cutting on one of those clips the word.
    """
    a, b = (c - 0.04, c - 0.015) if side == "start" else (c + 0.015, c + 0.04)
    a, b = max(0.0, a), min(dur, b)
    if b <= a:
        return True
    return env.mean_db(a, b) <= env.thr + margin and env.peak_db(a, b) <= env.pk_thr + margin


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
def tighten_removal(env, s, e):
    """Trim silence off the ends of a span that is about to be removed.

    Whisper's filler timestamps can be wildly long — measured on real speech, an "uh" claiming 1.36 s
    because it had swallowed the pause after it — and `refine_words` only ever pushes a span outward
    (invariant 2), never inward, so the claimed span is what gets cut. Giving back the parts that are
    BELOW the quiet threshold is always safe: nothing audible is handed back, so a removed filler can
    never be left as a fragment, and every cut built from this span gets smaller, not bigger.
    """
    i0, i1 = env.frame_at(s), env.frame_at(e)
    loud = [i for i in range(i0, i1 + 1) if env.db[i] > env.thr]
    if not loud:
        return s, e                      # nothing audible in there to aim at; leave it alone
    pad = env.hop                        # one frame of slack, so an onset can't be shaved off
    return max(s, env.time_of(loud[0]) - pad), min(e, env.time_of(loud[-1]) + pad)


def filler_extent(env, words, refined, i, cfg):
    """Where a filler actually is, taken from the audio rather than from the transcript's idea of it.

    Whisper's word timestamps come from DTW over cross-attention and are rounded to 10 ms; on real
    speech (measured 2026-11-06) filler spans were off by up to 0.57 s, three were silent at their own
    midpoint, and four collapsed a 0.5 s "uh" to a single instant. Only 4 of 15 were even a plausible
    length. This is invariant 1 doing its job — the transcript says THAT there is a filler here, the
    audio says WHERE — so the span becomes the contiguous voiced run around the claimed position,
    kept strictly inside the refined span so it can only ever tighten the claim, never widen it.
    That bound is not optional: see the comment below.
    """
    s, e = refined[i]
    # Never outside the refined span. Letting the run run free was tried on real speech 2026-11-06
    # and made things worse, not better: with no dip between a filler and the word beside it the
    # "voiced run" simply swallows the word, and clamping to the neighbouring words' timestamps is
    # no protection because those are wrong by the same 0.5 s the filler's are. --verify caught it
    # (kept words going missing next to a cut went 3 -> 13). refine_words' energy walk is the
    # project's sanctioned, bounded way to widen a span; this stays inside what it produced.
    lo, hi = s, e
    if hi - lo < 0.02:
        return tighten_removal(env, s, e)
    j0, j1 = env.frame_at(lo), env.frame_at(hi)

    # the voiced run covering the claimed centre; failing that, the longest one in the window (the
    # claimed centre lands in silence often enough to need the fallback)
    k = env.frame_at((s + e) / 2)
    if not (j0 <= k <= j1 and env.db[k] > env.thr):
        best, run = None, None
        for f in range(j0, j1 + 1):
            if env.db[f] > env.thr:
                run = f if run is None else run
            elif run is not None:
                if best is None or f - run > best[1] - best[0]:
                    best = (run, f - 1)
                run = None
        if run is not None and (best is None or j1 - run > best[1] - best[0]):
            best = (run, j1)
        if best is None:
            return tighten_removal(env, s, e)
        k = (best[0] + best[1]) // 2

    a = b = k
    while a > j0 and env.db[a - 1] > env.thr:
        a -= 1
    while b < j1 and env.db[b + 1] > env.thr:
        b += 1
    pad = env.hop
    a_t, b_t = max(lo, env.time_of(a) - pad), min(hi, env.time_of(b) + pad)
    if b_t - a_t > cfg.max_filler_span:      # too long to be only a filler; leave the claim alone
        return tighten_removal(env, s, e)
    return a_t, b_t


def _shorten_filler(env, inside, fps, cfg, core=()):
    """Cut the middle out of a long filler, for when removing it outright was refused.

    OFF unless cfg.trim_fillers is set, and the reason is measured rather than cautious: the premise
    was that a cut *inside* a filler joins filler to filler, so no word could be clipped however
    wrong the surrounding timestamps are. On real speech the premise does not hold — the audio at
    these cut edges is speech, up to -4.6 dB, because filler_extent's span overruns into the
    neighbouring word. See config.trim_fillers for the full numbers. Only real fillers ever
    qualified: cutting the middle out of an ordinary word the LLM asked to drop would leave a
    mangled fragment.
    """
    if not cfg.trim_fillers:
        return None
    best = None
    for a, b, kind in inside:
        if (kind in ("filler", "soft_filler") and cfg.max_filler < b - a <= cfg.max_filler_span
                and (best is None or b - a > best[1] - best[0])):
            best = (a, b)
    if best is None:
        return None
    a, b = best

    # WHERE inside the span is chosen by the audio, not by arithmetic. The old version cut at a
    # fixed offset (a + keep_filler/2) and that is what clipped words: measured on the real talk,
    # its edges sat at a median peak of -9.9 dB (speech), while the quietest window available inside
    # the SAME span averaged -34.5 dB — 22.8 dB of safety left on the table by not looking. Invariant
    # 1 applies here like everywhere else.
    lo, hi = a + 0.04, b - 0.04          # keep both measurement windows inside the filler's own span
    if hi - lo < cfg.min_cut:
        return None
    frames = env.db[env.frame_at(a):max(env.frame_at(a) + 1, env.frame_at(b))]
    if not len(frames):
        return None
    gate = float(np.median(frames))      # a trim edge must be quieter than the filler's own typical level

    def ok_left(t):
        return env.peak_db(t - 0.04, t - 0.015) <= gate

    def ok_right(t):
        return env.peak_db(t + 0.015, t + 0.04) <= gate

    # Take the earliest safe start and the latest safe end, so the most filler goes.
    step, c0, c1 = 0.005, None, None
    t = lo
    while t <= hi:
        if c0 is None and ok_left(t):
            c0 = t
        if ok_right(t):
            c1 = t
        t += step
    if c0 is None or c1 is None or c1 - c0 < cfg.min_cut:
        return None

    # Snapping inward can only shorten the cut, so it cannot drag an edge out of the quiet region.
    c0 = _snap_frame(c0, fps, c0, b, prefer="up")
    c1 = _snap_frame(c1, fps, a, c1, prefer="down")
    if c1 - c0 < cfg.min_cut or not (ok_left(c0) and ok_right(c1)):
        return None
    # Never overlap what must not be touched: kept words' real extents and VAD speech outside the
    # removal spans (plan_cuts calls this `core`). The old fixed offset happened to stay clear; a
    # search that maximises the cut has to be told.
    if core and overlap_len(c0, c1, core) > 1e-6:
        return None
    return (c0, c1)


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
    removed_spans = []
    for i in sorted(removed):
        # A filler's span comes from the audio (filler_extent); any other removal is a real word, so
        # its span is the transcript's, with only the silence trimmed off the ends.
        span = (filler_extent(env, words, refined, i, cfg) if removed[i] in ("filler", "soft_filler")
                else tighten_removal(env, refined[i][0], refined[i][1]))
        removed_spans.append(span + (removed[i],))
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
                short = _shorten_filler(env, inside, fps, cfg, core)
                if short:
                    cuts.append(Cut(short[0], short[1], "filler_trim"))
                    continue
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
        if c0 > 1e-6 and not _kept_side_quiet(env, c0, "start", dur):
            loud.append(f"{c0:.2f}s")
        if c1 < dur - 1e-6 and not _kept_side_quiet(env, c1, "end", dur):
            loud.append(f"{c1:.2f}s")
        if loud:
            short = _shorten_filler(env, inside, fps, cfg, core) if removal else None
            if short:
                cuts.append(Cut(short[0], short[1], "filler_trim"))
                continue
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


# --------------------------------------------------------------------- anchors
# Where a removal of several words may begin and end. A sentence is removed whole or not at all, so
# unlike plan_cuts this never looks inside the range: only its two ends have to be safe.
@dataclass
class Anchor:
    silence_start: float
    silence_end: float
    cut_starts_at: float    # where a cut begins if the words AFTER this silence are removed
    cut_ends_at: float      # where a cut ends if the words BEFORE it are removed

    @property
    def length(self):
        return self.silence_end - self.silence_start


def _quiet_runs(env, min_len):
    """[(start, end)] of the stretches that pass the same two-measure test as _kept_side_quiet."""
    quiet = (env.db <= env.thr + 2.0) & (env.pk <= env.pk_thr + 2.0)
    edges = np.flatnonzero(np.diff(np.concatenate([[0], quiet.astype(np.int8), [0]])))
    return [(env.time_of(a), env.time_of(b - 1)) for a, b in zip(edges[::2], edges[1::2])
            if (b - a) * env.hop >= min_len]


def _voiced_time(env, a, b):
    if b <= a:
        return 0.0
    return float(np.count_nonzero(env.db[env.frame_at(a):env.frame_at(b) + 1] > env.thr)) * env.hop


def _boundary_of(refined, starts, ends, env, u, v, cfg):
    """Which gap between words the silence [u, v] belongs to: k means between words k and k+1.

    Whisper butts its word spans together, so on a real talk 569 of 895 silences sat partly or wholly
    under a word it claimed. Which side of the silence that word is really on is read from where its
    claimed span is actually loud. None when the audio can't say: loud on both sides is a word with
    a silence inside it, loud on neither is a word whose position was invented.
    """
    claimed = range(int(np.searchsorted(ends, u, "right")), int(np.searchsorted(starts, v, "left")))
    if not len(claimed):
        return claimed.start - 1
    last_before = claimed.start - 1
    seen_after = False
    for i in claimed:
        before = _voiced_time(env, refined[i][0], u) >= cfg.anchor_voiced
        after = _voiced_time(env, v, refined[i][1]) >= cfg.anchor_voiced
        if before == after or (before and seen_after):
            return None
        if before:
            last_before = i
        seen_after = seen_after or after
    return last_before


def _down_for_a_frame(env, c, side, g, cfg):
    """Is the waveform down for the whole frame on the kept side of c? A cut only lands to within a
    frame, so one frame is all the room it needs. The second test is edge_safety's own window."""
    a, b = (c - g, c) if side == "start" else (c, c + g)
    return (env.sample_peak_db(a, b) <= env.pk_thr + cfg.moment_margin
            and _kept_side_quiet(env, c, side, env.duration, cfg.moment_margin))


def _moment(kept_before, kept_after, env, g, cfg):
    """(cut_starts_at, cut_ends_at) for a dip between two words, either None if there isn't one.

    Each edge starts from the word being KEPT and only moves away from it, so the search can't land
    in that word's own trailing sound or in a stop closure inside it, where a quiet frame also exists.
    It stops `moment_reach` frames out: a dip further on is inside the word being removed, and
    cutting there would leave the start of that word behind. A dip this short says nothing about
    which word it belongs to, so the claimed spans have to.
    """
    def far_side(first, step, side):
        # A soft consonant fades below any level test, so stay as far from the kept word as the dip allows.
        best = None
        for c in range(first, first + step * cfg.moment_reach, step):
            if _down_for_a_frame(env, c * g, side, g, cfg):
                best = c * g
            elif best is not None:
                break
        return best

    return (far_side(int(np.ceil(kept_before[1] / g - 1e-9)), 1, "start"),
            far_side(int(np.floor(kept_after[0] / g + 1e-9)), -1, "end"))


def find_anchors(refined, env, vad, fps, cfg):
    """{k: Anchor} for every gap between words k and k+1 that a removal can safely begin or end in.

    The silences come from the audio and only then get matched to the transcript (invariant 1). Both
    edges still go through _place_removal_edge, so invariant 3's gate is the one the planner uses
    everywhere. Whisper's claim about a kept word is not consulted for the edge, which is safe for
    the reason tighten_removal is: the edge sits inside verified silence, so nothing audible can
    land on the wrong side of it (invariant 2 is about spans, and no span here changes).

    Where no real silence exists, a one-frame dip will do (`_moment`). Either edge of those can be
    None: a dip can be usable from one side and not the other.
    """
    if not refined:
        return {}
    starts = np.array([s for s, _ in refined])
    ends = np.maximum.accumulate(np.array([e for _, e in refined]))
    found = {}
    # The pads are not optional here either. A soft consonant trails off below the quiet threshold,
    # so the first part of a "silence" can still be the end of a word: a shorter run, or an edge
    # placed closer than post_pad, clipped those in 474 of 1623 synthetic gaps.
    for u, v in _quiet_runs(env, cfg.post_pad + cfg.pre_pad):
        k = _boundary_of(refined, starts, ends, env, u, v, cfg)
        # Before the first word or after the last there is nothing to anchor between.
        if k is None or k < 0 or k >= len(refined) - 1:
            continue
        a = _place_removal_edge(env, u + cfg.post_pad, fps, "start", u + cfg.post_pad, v, env.duration)
        b = _place_removal_edge(env, v - cfg.pre_pad, fps, "end", u, v - cfg.pre_pad, env.duration)
        if a is None or b is None or overlap_len(a - 0.04, a, vad) > 0.005 or overlap_len(b, b + 0.04, vad) > 0.005:
            continue
        if k not in found or v - u > found[k].length:
            found[k] = Anchor(u, v, a, b)
    # No VAD test here: it pads every phrase, so it calls all of fluent speech "speech".
    g = 1.0 / fps if fps else 1.0 / 30.0
    for k in range(len(refined) - 1):
        if k not in found:
            a, b = _moment(refined[k], refined[k + 1], env, g, cfg)
            if a is not None or b is not None:
                at = a if a is not None else b
                found[k] = Anchor(at, at, a, b)
    return found


def _silent_throughout(env, a, b):
    """Is [a, b] quiet at every moment, by the same two measures as _quiet_runs? Stays 15 ms inside
    each end for the reason _kept_side_quiet does: the analysis window smears across a boundary."""
    a, b = a + 0.015, b - 0.015
    if b <= a:
        return True
    i, j = env.frame_at(a), env.frame_at(b) + 1
    return bool(np.all(env.db[i:j] <= env.thr + 2.0) and np.all(env.pk[i:j] <= env.pk_thr + 2.0))


def range_cut(first, last, anchors, piece_of, pieces, refined, env, cfg):
    """One cut removing words first..last whole, or (None, why).

    All or nothing, because half a removed sentence is worse than the whole mistake left in. So the
    range is not handed to plan_cuts, which judges each gap separately and could accept one piece
    and refuse the next.

    `piece_of` maps each word still on the timeline to its index in `pieces`, the source ranges that
    remain. The edge of a piece is already a cut, so a range reaching it needs no anchor there. But
    a cut that far also takes everything between that edge and the word, which the transcript says
    nothing about: an intro, applause, a closing remark Whisper missed. Only silence may go with it.
    """
    piece = piece_of.get(first)
    if piece is None or piece_of.get(last) != piece:
        return None, "runs across material an earlier pass already cut"
    lo, hi = pieces[piece]

    def edge(neighbour, gap, attr, piece_edge, a, b):
        if piece_of.get(neighbour) != piece:
            return piece_edge if _silent_throughout(env, a, b) else None
        return getattr(anchors[gap], attr) if gap in anchors else None

    start = edge(first - 1, first - 1, "cut_starts_at", lo, lo, refined[first][0])
    end = edge(last + 1, last, "cut_ends_at", hi, refined[last][1], hi)
    if start is None and end is None:
        return None, "speech runs straight into both ends"
    if start is None:
        return None, "speech runs straight into the start"
    if end is None:
        return None, "speech runs straight into the end"
    if end - start < cfg.min_cut:
        return None, "too short to cut"
    return Cut(start, end, "llm"), None


def pause_cuts_to_keep(cuts, anchors, keep):
    """The natural-pause cuts that fall in silences Claude asked to leave at full length."""
    held = [(anchors[k].silence_start, anchors[k].silence_end) for k in keep if k in anchors]
    return [c for c in cuts if c.kind == "pause" and any(min(c.end, b) > max(c.start, a) for a, b in held)]


# -------------------------------------------------------------------- retakes
# A retake is a sentence the speaker abandoned and started again. Unlike a stutter (one word, cut
# short, see find_stutters) the evidence is a whole PHRASE repeated verbatim after a false start.
#
# Measured on the real 26-minute lecture before any of this was written: 69 phrases were restarted
# within 12 seconds and nearly all were legitimate — a teacher repeating terminology on purpose.
# Deleting them deterministically would delete the content, which is why retake removal was refused as an automatic step. What makes it workable is
# REVIEW: surface candidates, rank them, and let a human accept each one. So this returns a ranked
# candidate list with its reasoning, never a cut, and the strongest discriminator it has is how
# often the phrase occurs in the whole talk — terminology recurs, a false start does not.
def _phrase_counts(toks, max_len):
    """How many times each normalised phrase (up to max_len words) occurs in the whole transcript.

    This is what separates "he said it twice because he fluffed it" from "he says it twenty times
    because it is the subject of the lecture".
    """
    counts = {}
    for n in range(2, max_len + 1):
        for i in range(len(toks) - n + 1):
            key = " ".join(toks[i:i + n])
            counts[key] = counts.get(key, 0) + 1
    return counts


def find_retakes(words, fillers, cfg):
    """Ranked candidate false starts, as a list of dicts. Nothing is cut here.

    Each candidate is {first, second, words_removed, text, repeat_text, confidence, why}, where
    `first` is the [start, end] word-index span to REMOVE (the abandoned attempt, including anything
    said between it and the restart) and `second` is the attempt that was kept.
    """
    live = [i for i in range(len(words)) if norm(words[i]["text"]) and i not in fillers]
    toks = [norm(words[i]["text"]) for i in live]
    if len(live) < 4:
        return []
    counts = _phrase_counts(toks, cfg.retake_max_words)
    at = {}
    for p, t in enumerate(toks):
        at.setdefault(t, []).append(p)

    out, consumed = [], -1
    for p in range(len(toks)):
        if p <= consumed:
            continue
        best = None
        for q in at.get(toks[p], []):
            if q <= p:
                continue
            # The restart has to come soon after, and the two attempts can't overlap.
            if words[live[q]]["start"] - words[live[p]]["start"] > cfg.retake_window:
                break
            k = 0
            while (p + k < q and q + k < len(toks) and toks[p + k] == toks[q + k]
                   and k < cfg.retake_max_words):
                k += 1
            if k < cfg.retake_min_words:
                continue
            if best is None or k > best[1]:
                best = (q, k)
        if best is None:
            continue
        q, k = best
        phrase = " ".join(toks[p:p + k])
        occurrences = counts.get(phrase, 2)
        # The abandoned attempt runs from the start of the first phrase up to just before the
        # restart, so whatever the speaker said in between (a trailing wrong word, "sorry") goes too.
        a_lo, a_hi = live[p], live[q] - 1
        if a_hi < a_lo:
            continue
        gap_before_restart = words[live[q]]["start"] - words[a_hi]["end"]
        last = words[a_hi]
        broke_off = gap_before_restart >= cfg.retake_break or (last["end"] - last["start"]) <= 0.12

        why = [f"{k} words repeated verbatim"]
        score = k
        if occurrences > 2:
            score -= 2 * (occurrences - 2)
            why.append(f"but that phrase occurs {occurrences}x in the talk (sounds like terminology)")
        if broke_off:
            score += 2
            why.append("the first attempt breaks off" if gap_before_restart >= cfg.retake_break
                       else "the first attempt's last word is clipped short")
        if gap_before_restart <= cfg.stutter_gap:
            score += 1
            why.append("the restart follows immediately")
        if all(t in NUMBER_WORDS or len(t) < 2 for t in toks[p:p + k]):
            score -= 4
            why.append("all digits or single letters (read aloud, not a retake)")

        out.append({
            "first": [a_lo, a_hi], "second": [live[q], live[min(q + k - 1, len(live) - 1)]],
            "start": float(words[a_lo]["start"]), "end": float(words[a_hi]["end"]),
            "words_removed": a_hi - a_lo + 1,
            "text": " ".join(words[i]["text"].strip() for i in range(a_lo, a_hi + 1)),
            "repeat_text": " ".join(words[i]["text"].strip() for i in range(live[q], min(live[q] + k, len(words)))),
            "score": score,
            "confidence": "high" if score >= 6 else ("medium" if score >= 4 else "low"),
            "why": "; ".join(why),
        })
        consumed = q + k - 1
    out.sort(key=lambda c: (-c["score"], c["start"]))
    return out
