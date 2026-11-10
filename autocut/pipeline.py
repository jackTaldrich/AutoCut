"""The whole job as one function, shared by the CLI and the local server (Premiere panel)."""
import hashlib
import json
import os
import shutil
import time

from . import audio as A
from . import cache
from . import export, llm, planner, render
from .config import DEFAULT_MODEL, Config
from . import transcribe as transcribe_mod
from .transcribe import load_or_transcribe

FLOAT_OPTS = {"max_pause": (0.1, 10.0), "keep_pause": (0.05, 5.0), "pre_pad": (0.0, 0.5), "post_pad": (0.0, 0.8)}
# Not Config fields: a window (in source-media seconds) that keeps/render/export are clamped to,
# so a single timeline clip can be cut in place without touching the rest of the source file.
CLIP_OPTS = {"clip_start": (0.0, 1e7), "clip_end": (0.0, 1e7)}
# Not a Config field either: overrides info["fps"] after probing. Needed when `src` is an audio-only
# export of a Premiere sequence (no video stream for ffprobe to read fps from, but cut edges still
# need to land on that sequence's real frame grid) — see "cut in place" for a nested sequence.
FPS_OPTS = {"fps_override": (1.0, 300.0)}

# Where the Premiere panel drops the scratch exports it makes for nested sequences (host.jsx).
PANEL_TMP = os.path.join(os.path.expanduser("~"), ".autocut", "tmp")


def prune_panel_exports(keep=None, min_age=600.0):
    """Delete the panel's scratch exports and return the bytes freed.

    When the panel cuts a clip that is really a nested sequence, it exports that sequence's whole AV
    to PANEL_TMP just so there is a file to analyse. Those are full renders — 25 GB for a 26-minute
    sequence — and each one is dead as soon as the job reading it finishes, since every export gets a
    fresh name and nothing ever looks an old one up again. Nothing deleted them, which filled a
    460 GB disk (2026-11-06), so every job now clears them on its way in.

    `keep` (this job's own source) and anything written in the last `min_age` seconds are left alone,
    so a retry doesn't need a fresh export and a job can't delete a pick that's still in flight.
    """
    keep = os.path.abspath(keep) if keep else None
    # ONLY a panel job may prune the panel's exports. A job reading anything else — a CLI run on some
    # file, or the test suite — has no business deleting them, and on 2026-11-08 that is exactly what
    # happened: `python tests/test_server.py` runs real jobs, this function defaulted to the real
    # ~/.autocut/tmp, and the suite deleted a 315 MB export the user's next panel run needed. The
    # guard is also the honest reading of the request behind this ("clear these caches when you run
    # the rendering"): the rendering here means the panel's own export.
    if keep and os.path.dirname(keep) != os.path.abspath(PANEL_TMP):
        return 0
    cutoff, freed = time.time() - min_age, 0
    try:
        names = os.listdir(PANEL_TMP)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(PANEL_TMP, name)
        if not name.startswith("autocut_export_") or (keep and os.path.abspath(path) == keep):
            continue
        try:
            if os.path.getmtime(path) > cutoff:
                continue
            size = os.path.getsize(path)
            os.remove(path)
            freed += size
        except OSError:
            pass
    return freed


def make_config(o):
    cfg = Config()
    for k, (lo, hi) in FLOAT_OPTS.items():
        if o.get(k) is not None:
            v = float(o[k])
            if not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo} and {hi}")
            setattr(cfg, k, v)
    if o.get("fillers") is not None:
        cfg.fillers = {x.strip().lower() for x in str(o["fillers"]).split(",") if x.strip()}
    cfg.soft_fillers = bool(o.get("soft_fillers"))
    if o.get("cut_stutters") is not None:
        cfg.cut_stutters = bool(o["cut_stutters"])
    cfg.cut_untranscribed = bool(o.get("cut_untranscribed"))
    return cfg


def removal_detail(words, found, cuts, env=None, refined=None, cfg=None):
    """What filler detection actually did, for the report and the result dict.

    Filler accuracy has only ever been measured on synthetic speech, where the transcript is known
    to contain the fillers. On real speech the two ways it can go wrong are invisible from the cut
    list alone: Whisper can spell a filler in a way the word set doesn't cover, and Whisper can
    decline to transcribe one at all. So each detected filler is reported with whether a cut really
    removed it (the planner drops a cut rather than clip a word, invariant 3), together with the
    tokens that merely look like fillers — the list to read when deciding what the set is missing.
    """
    def span_of(i):
        """The span the planner actually worked on: for a filler that is the audio-derived extent,
        not Whisper's word timings, which are routinely half a second out. Scoring against the word
        would call a fully removed filler "shortened"."""
        w = words[i]
        if env is not None and refined is not None and cfg is not None and found.get(i) in ("filler", "soft_filler"):
            try:
                return planner.filler_extent(env, words, refined, i, cfg)
            except Exception:
                pass
        return w["start"], w["end"]

    def fate(i):
        a, b = span_of(i)
        w = {"start": a, "end": b}
        """gone | shortened | left — what actually happened to this filler in the cut.

        The three are worth telling apart: a shortened filler is still audible (it is the safe
        fallback for one the speaker ran straight through), so anything still hearing "uh" in the
        result is counting those, not a detection failure.
        """
        span = max(1e-6, w["end"] - w["start"])
        def overlap(c):
            return max(0.0, min(c.end, w["end"]) - max(c.start, w["start"]))
        covered = sum(overlap(c) for c in cuts)
        # A `filler_trim` cuts the MIDDLE out of a filler and leaves keep_filler of it on either
        # side, so something is audible BY CONSTRUCTION no matter how much of the span it covers.
        # Without this, lowering keep_filler relabels trims as "gone" (the stub shrinks past the 80%
        # line) and the report claims fillers vanished when they were only trimmed shorter — the one
        # number you would read to answer "why do I still hear fillers?".
        trimmed = sum(overlap(c) for c in cuts if c.kind == "filler_trim")
        if covered > 0.8 * span and trimmed < 0.5 * covered:
            return "gone"
        return "shortened" if covered > 0.05 * span else "left"

    hits = []
    for i, k in sorted(found.items()):
        a, b = span_of(i)
        hits.append({"text": words[i]["text"].strip(), "start": round(a, 3), "end": round(b, 3),
                     "kind": k, "fate": fate(i), "removed": fate(i) == "gone"})
    return {"found": hits,
            "removed": sum(1 for h in hits if h["fate"] == "gone"),
            "shortened": sum(1 for h in hits if h["fate"] == "shortened"),
            "left": sum(1 for h in hits if h["fate"] == "left"),
            "candidates": [{"text": t, "start": round(words[i]["start"], 3)}
                           for i, t in planner.filler_candidates(words, found)]}


def edge_safety(env, cuts, cfg):
    """How loud the kept audio is immediately outside each cut — the measurement that says whether a
    cut ate into speech.

    This is the invariant the whole tool exists for, so it is measured on every run rather than
    assumed, and it measures EVERY cut. It used to skip `filler_trim` on the grounds that such a cut
    sits inside a filler and is "loud on both sides by design" — and that exclusion is exactly how
    word-clipping went unnoticed for days while this check reported "clean" (2026-11-08: the user
    heard clipped words in the output; 120 of the 128 excluded edges turned out to be above -40 dB,
    the loudest -4.6 dB). An instrument with a hole the size of the defect is worse than none.
    Nothing is excluded now: if a cut kind cannot pass this check, that kind is the problem.
    """
    worst, worst_peak = None, None
    for c in cuts:
        # The same window the planner guarantees: 15 ms clear of the edge, so the 25 ms analysis
        # window isn't smeared across it and reading the audio that was deliberately removed.
        for a, b, at in ((max(0.0, c.start - 0.04), max(0.0, c.start - 0.015), c.start),
                         (min(env.duration, c.end + 0.015), min(env.duration, c.end + 0.04), c.end)):
            if b <= a:
                continue
            level, pk = env.mean_db(a, b), env.peak_db(a, b)
            if worst is None or level > worst["db"]:
                worst = {"db": round(float(level), 1), "at": round(float(at), 3), "kind": c.kind}
            if worst_peak is None or pk > worst_peak["db"]:
                worst_peak = {"db": round(float(pk), 1), "at": round(float(at), 3), "kind": c.kind}
    if worst is None:
        return None
    worst["threshold_db"] = round(float(env.thr), 1)
    # The peak is the one that catches a consonant burst sitting inside an otherwise quiet window.
    worst["peak_db"] = worst_peak["db"]
    worst["peak_at"] = worst_peak["at"]
    worst["peak_threshold_db"] = round(float(env.pk_thr), 1)
    worst["clean"] = worst["db"] <= env.thr + 6 and worst_peak["db"] <= env.pk_thr + 6
    return worst


def stutter_lines(stutters):
    hits = stutters["found"]
    if not hits:
        return ["stutters: none found"]
    lines = [f"stutters: {len(hits)} found, {stutters['removed']} removed, "
             f"{stutters['left']} left in (no quiet edge to cut on)"]
    lines += [f"  - {h['fate']:9} {h['text']!r} at {h['start']:.2f}s" for h in hits]
    return lines


def filler_lines(fillers):
    hits = fillers["found"]
    left = [h for h in hits if h["fate"] == "left"]
    lines = [f"fillers: {len(hits)} detected, {fillers['removed']} removed, "
             f"{fillers['shortened']} shortened (still audible), {fillers['left']} left in"]
    lines += [f"  - left {h['text']!r} at {h['start']:.2f}s (no quiet edge to cut on)" for h in left]
    if fillers["candidates"]:
        lines += ["  tokens that look like fillers but aren't in the word set (not cut; add them with --fillers if they are):"]
        lines += [f"    - {c['text']!r} at {c['start']:.2f}s" for c in fillers["candidates"]]
    return lines


def live_pieces(words, pieces):
    """{word_index: piece_index} for the words whose middle is still on the timeline."""
    out = {}
    for i, w in enumerate(words):
        mid = (w["start"] + w["end"]) / 2
        for p, (lo, hi) in enumerate(pieces):
            if lo <= mid <= hi:
                out[i] = p
                break
    return out


def _context(words, piece_of, first, last, n=8):
    """The words either side of a removal, so the reviewer reads the sentence as it will play."""
    p = piece_of[first]
    before = [i for i in range(max(0, first - n), first) if piece_of.get(i) == p]
    after = [i for i in range(last + 1, min(len(words), last + 1 + n)) if piece_of.get(i) == p]
    return " ".join(words[i]["text"].strip() for i in before), " ".join(words[i]["text"].strip() for i in after)


def _span_on_timeline(words, piece_of, pieces, a, b):
    """Where words a..b sit, inside their pieces. A word counts as live by its middle, so its raw
    span can overhang the piece it is in, and the panel can only place a time that is in one."""
    return (round(max(float(words[a]["start"]), pieces[piece_of[a]][0]), 6),
            round(min(float(words[b]["end"]), pieces[piece_of[b]][1]), 6))


def ai_review(words, refined, env, vad, fps, cfg, fillers, pieces, o, cache_dir, note):
    """Claude's reading of the whole talk as a list of proposals for a person to accept.

    Each proposal carries its own finished cut, already through the audio gate, or the reason it has
    none. Nothing here depends on which others get accepted, so the panel can apply any combination
    without another round trip. Claude's reply is kept in the cache slot: a retry, or reopening the
    panel, must not pay for the same answer twice.
    """
    piece_of = live_pieces(words, pieces)
    if not piece_of:
        raise RuntimeError("no transcribed words in the part of this source that is on the timeline")
    anchors = planner.find_anchors(refined, env, vad, fps, cfg)
    stutters = planner.find_stutters(words, fillers, cfg)
    unheard = planner.untranscribed_spans(words, refined, vad, cfg)
    text = llm.build_transcript(words, refined, env, anchors, fillers, stutters, unheard, piece_of, pieces)
    model = o.get("llm_model") or llm.EDIT_MODEL
    instruction = o.get("prompt") or ""
    ident = hashlib.sha1("\0".join([llm.EDIT_SYSTEM, model, instruction, str(cfg.max_pause),
                                    str(cfg.keep_pause), text]).encode("utf-8")).hexdigest()
    path = os.path.join(cache_dir, "ai_edit.json")
    reply = None
    try:
        with open(path) as f:
            saved = json.load(f)
        if saved.get("ident") == ident:
            reply = saved["reply"]
    except (OSError, ValueError, KeyError):
        pass
    cached = reply is not None
    if not cached:
        note("claude", 0.45, f"Claude is reading {len(piece_of)} words")
        reply = llm.plan_edit(text, set(piece_of), instruction, cfg.max_pause, cfg.keep_pause, model,
                              progress=lambda s: note("claude", 0.45, f"Claude is editing the talk ({s:.0f}s)"))
        try:
            with open(path, "w") as f:
                json.dump({"ident": ident, "reply": reply}, f)
        except OSError:
            pass

    proposals, ai_cuts = [], []
    for r in reply["removals"]:
        a, b = r["first_word"], r["last_word"]
        if a not in piece_of or b not in piece_of:      # a cached reply for an older timeline
            continue
        cut, why = planner.range_cut(a, b, anchors, piece_of, pieces, refined, env, cfg)
        before, after = _context(words, piece_of, a, b)
        start, end = _span_on_timeline(words, piece_of, pieces, a, b)
        # start/end are for finding the words on the timeline. Only `cut` is ever cut.
        proposals.append(dict(r, text=" ".join(words[i]["text"].strip() for i in range(a, b + 1)),
                              before=before, after=after, start=start, end=end, why_not=why,
                              cut=None if cut is None else {"start": round(cut.start, 6), "end": round(cut.end, 6), "kind": cut.kind}))
        if cut:
            ai_cuts.append(cut)
    return {"model": reply.get("model", model), "summary": reply["summary"], "cached": cached,
            "usage": reply.get("usage"), "proposals": proposals, "keep_pauses": reply["keep_pauses"],
            "anchors": len(anchors), "words": len(piece_of), "dropped": reply.get("dropped", 0)}, ai_cuts, anchors


def run(src, out_dir=None, options=None, progress=None):
    """Plan (and optionally render) the edit. Returns a JSON-serialisable result dict.

    options: model, language, words (path to cached words.json), retranscribe, prompt, smart,
             llm_model, max_pause, keep_pause, pre_pad, post_pad, fillers, soft_fillers,
             cut_untranscribed, render (default True), verify, write_files (default True)
    progress(stage, fraction, message)

    Support files (transcript cache, cuts.json, report.txt, xml, edl) default to a hidden
    `.autocut/` folder next to the source rather than sitting loose alongside the footage; pass
    `out_dir` to put them somewhere else entirely. `write_files: False` skips cuts.json/report.txt
    /xml/edl altogether (everything they'd contain is already in the returned dict) — used by the
    "cut in place" panel flow, which needs none of them. The transcript cache still gets written
    even then, since re-transcribing the same source on every job would be far more costly than one
    small hidden JSON file.
    """
    o = dict(options or {})
    note = progress or (lambda stage, frac, msg="": None)
    cfg = make_config(o)
    ai_edit = bool(o.get("ai_edit"))
    if ai_edit:
        llm.require_key()
        cfg.cut_stutters = False           # Claude decides those, with the detector's hits marked for it
    src = os.path.abspath(src)
    out_dir = os.path.abspath(out_dir) if out_dir else os.path.join(os.path.dirname(src), ".autocut")
    os.makedirs(out_dir, exist_ok=True)
    write_files = o.get("write_files", True)
    stem = os.path.splitext(os.path.basename(src))[0]
    ext = os.path.splitext(src)[1] or ".mp4"
    P = lambda suffix: os.path.join(out_dir, stem + suffix)
    notes = []

    # The panel's scratch exports are gigabytes each and nothing needs the old ones (see
    # prune_panel_exports); every job clears them, so they can't pile up the way they did once.
    freed = prune_panel_exports(keep=src)
    if freed:
        notes.append(f"cleared {freed / 1e9:.1f} GB of stale Premiere scratch exports from {PANEL_TMP}")

    note("probe", 0.02, "reading file")
    info = A.probe(src)
    if o.get("fps_override"):
        info["fps"] = float(o["fps_override"])
    if info["vfr"]:
        notes.append("variable frame rate video: cuts can't be frame-exact. Convert to constant frame rate first for best results.")
    note("audio", 0.08, f"analysing audio ({info['duration']:.0f}s)")
    samples = A.load_audio(src)
    env = A.Envelope(samples)
    vad = A.speech_intervals(samples)

    # The transcript goes in the single cache slot (autocut.cache), which is wiped whenever it turns
    # out to be for a different project/sequence/source — so there is never more than one.
    words_path = o.get("words")
    if not words_path:
        slot, freed = cache.use(cache.key_for(src, o.get("model", DEFAULT_MODEL)))
        if freed:
            notes.append(f"cleared {freed / 1e6:.0f} MB of cache belonging to a different sequence")
        words_path = os.path.join(slot, "words.json")
        legacy = P(".words.json")
        if not os.path.exists(words_path) and os.path.exists(legacy):
            try:                       # keep a transcript someone already waited for
                shutil.move(legacy, words_path)
                notes.append("moved an existing transcript into the cache slot")
            except OSError:
                words_path = legacy
    cached = os.path.exists(words_path) and not o.get("retranscribe")
    if cached:
        note("transcribe", 0.15, "using cached transcript")
    else:
        # Say up front whether this run is about to download anything: transcribing a long file is
        # slow enough on its own that "is it stuck downloading?" is the obvious question.
        model_name = o.get("model", DEFAULT_MODEL)
        have = transcribe_mod.cached_path(model_name)
        note("transcribe", 0.15, f"transcribing with {model_name} "
             + (f"(model already in {transcribe_mod.MODEL_DIR}, no download)" if have
                else f"(first run: downloading the model into {transcribe_mod.MODEL_DIR})"))
    words = load_or_transcribe(src, words_path, force=bool(o.get("retranscribe")),
                               model_size=o.get("model", DEFAULT_MODEL), language=o.get("language"))
    if not words:
        raise RuntimeError(
            f"no words found; is there speech in this file? {src} is {info['duration']:.1f}s long. "
            + (f"Used a cached transcript at {words_path} — delete it and retry if that cache might be stale/wrong for this file."
               if cached else "Transcribed fresh (no cache was used).")
        )

    fillers_found = planner.find_fillers(words, cfg)
    removed = dict(fillers_found)
    # A repeated word whose first go was cut short — see planner.find_stutters for why this keys on
    # the sound of it rather than the text.
    stutters_found = planner.find_stutters(words, fillers_found, cfg) if cfg.cut_stutters else {}
    for _i, _k in stutters_found.items():
        removed.setdefault(_i, _k)
    if (o.get("prompt") or o.get("smart")) and not ai_edit:
        note("claude", 0.55, "asking Claude which words to cut")
        for i, k in llm.plan_removals(words, o.get("prompt"), o.get("llm_model") or llm.DEFAULT_MODEL).items():
            removed.setdefault(i, k)

    note("plan", 0.7, "planning cuts")
    refined = planner.refine_words(words, env, cfg)
    extra = planner.untranscribed_spans(words, refined, vad, cfg) if cfg.cut_untranscribed else []
    cuts, warnings = planner.plan_cuts(words, refined, removed, env, vad, info["fps"], cfg, extra)
    ai, ai_cuts = None, []
    if ai_edit:
        lo = float(o.get("clip_start") or 0.0)
        hi = float(o["clip_end"]) if o.get("clip_end") is not None else info["duration"]
        if info["fps"]:
            lo, hi = round(lo * info["fps"]) / info["fps"], round(hi * info["fps"]) / info["fps"]
        pieces = [tuple(p) for p in sorted(o["pieces"])] if o.get("pieces") else [(lo, hi)]
        ai, ai_cuts, anchors = ai_review(words, refined, env, vad, info["fps"], cfg, fillers_found, pieces, o,
                                         os.path.dirname(words_path), note)
        note("plan", 0.75, "planning cuts")
        held = planner.pause_cuts_to_keep(cuts, anchors, ai["keep_pauses"])
        ai["kept_pause_count"] = len(held)
        cuts = [c for c in cuts if not any(c is h for h in held)]
    keeps = planner.keep_segments(cuts, info["duration"])
    if o.get("clip_start") is not None or o.get("clip_end") is not None:
        lo = float(o.get("clip_start") or 0.0)
        hi = float(o["clip_end"]) if o.get("clip_end") is not None else info["duration"]
        if info["fps"]:                      # the clip's in/out came from Premiere's frame grid; stay on it
            lo = round(lo * info["fps"]) / info["fps"]
            hi = round(hi * info["fps"]) / info["fps"]
        keeps = [(max(a, lo), min(b, hi)) for a, b in keeps if min(b, hi) - max(a, lo) > 1e-6]
        cuts = [planner.Cut(max(c.start, lo), min(c.end, hi), c.kind) for c in cuts
                if min(c.end, hi) - max(c.start, lo) > 1e-6]
    new_len = sum(b - a for a, b in keeps)
    flagged = [] if cfg.cut_untranscribed else planner.untranscribed_spans(words, refined, vad, cfg)
    fillers = removal_detail(words, fillers_found, cuts, env, refined, cfg)
    stutters = removal_detail(words, stutters_found, cuts, env, refined, cfg)
    # Every cut the run could make, Claude's included: this instrument does not get to exempt any.
    edges = edge_safety(env, cuts + ai_cuts, cfg)

    cuts_json = [{"start": round(c.start, 6), "end": round(c.end, 6), "kind": c.kind} for c in cuts]
    by_kind = {}
    for c in cuts:
        by_kind[c.kind] = by_kind.get(c.kind, 0.0) + c.length
    head = [f"{os.path.basename(src)}: {info['duration']:.1f}s -> {new_len:.1f}s  ({info['duration'] - new_len:.1f}s removed, {len(cuts)} cuts)",
            "removed by kind: " + ", ".join(f"{k} {v:.1f}s" for k, v in sorted(by_kind.items()))]

    files = {"words": words_path}
    if write_files:
        with open(P(".cuts.json"), "w") as f:
            json.dump(cuts_json, f, indent=1)
        lines = list(head)
        if notes:
            lines += ["", "notes:"] + [f"  - {n}" for n in notes]
        if warnings:
            lines += ["", "warnings:"] + [f"  - {w}" for w in warnings]
        lines += [""] + filler_lines(fillers) + [""] + stutter_lines(stutters)
        if edges:
            lines += ["", "clipping check: loudest audio kept next to any cut is "
                      f"{edges['db']:.0f} dB (threshold {edges['threshold_db']:.0f}), "
                      f"loudest single moment {edges['peak_db']:.0f} dB (threshold {edges['peak_threshold_db']:.0f})"
                      + ("" if edges["clean"] else
                         f" — ABOVE, at {edges['at']:.2f}s / {edges['peak_at']:.2f}s: listen to those cuts")]
        if flagged:
            lines += ["", "speech heard but not transcribed (not cut; enable cut_untranscribed to remove):"]
            lines += [f"  - {s:.2f}-{e:.2f}s" for s, e, _ in flagged]
        lines += ["", "cuts:"] + [f"  {c.start:8.2f} -> {c.end:8.2f}  ({c.length:5.2f}s)  {c.kind}" for c in cuts]
        with open(P(".report.txt"), "w") as f:
            f.write("\n".join(lines) + "\n")
        files["cuts"], files["report"] = P(".cuts.json"), P(".report.txt")
        note("export", 0.78, "writing Premiere XML and EDL")
        if info["fps"]:
            export.write_xmeml(P(".xml"), src, keeps, info, name=stem + " (autocut)")
            export.write_edl(P(".edl"), keeps, info["fps"], title=stem)
            files["xml"], files["edl"] = P(".xml"), P(".edl")

    result = {
        "source": src, "original_duration": info["duration"], "new_duration": new_len,
        "cut_count": len(cuts), "removed_by_kind": by_kind, "cuts": cuts_json,
        "warnings": warnings, "notes": notes, "untranscribed": [[s, e] for s, e, _ in flagged],
        "fillers": fillers, "stutters": stutters, "edge_safety": edges,
        "summary": head, "files": files,
    }
    if ai:
        result["ai"] = ai
    # Retake candidates are DETECTION ONLY and come back ranked, never as cuts: on real material the
    # top-ranked candidate was a false positive (parallel construction, two cases being explained),
    # so a human decides each one. See planner.find_retakes.
    if o.get("detect_retakes"):
        takes = planner.find_retakes(words, fillers_found, cfg)
        if o.get("clip_start") is not None or o.get("clip_end") is not None:
            lo = float(o.get("clip_start") or 0.0)
            hi = float(o["clip_end"]) if o.get("clip_end") is not None else info["duration"]
            takes = [t for t in takes if t["start"] >= lo - 1e-6 and t["end"] <= hi + 1e-6]
        result["retakes"] = takes
        result["summary"] = head + [f"retake candidates: {len(takes)} "
                                    f"({sum(1 for t in takes if t['confidence'] == 'high')} high, "
                                    f"{sum(1 for t in takes if t['confidence'] == 'medium')} medium)"]
    if o.get("render", True):
        out = P(".cut" + ext)
        note("render", 0.85, "rendering")
        render.render(src, out, keeps, info, cfg.fade_ms, cfg.crf)
        files["video"] = out
        if o.get("verify"):
            note("verify", 0.95, "re-transcribing the output")
            from .verify import verify
            result["verify"] = verify(out, [w for i, w in enumerate(words) if i not in removed],
                                      o.get("model", DEFAULT_MODEL), o.get("language"), cuts)
    note("done", 1.0, "done")
    return result
