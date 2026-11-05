"""The whole job as one function, shared by the CLI and the local server (Premiere panel)."""
import json
import os

from . import audio as A
from . import export, llm, planner, render
from .config import Config
from .transcribe import load_or_transcribe

FLOAT_OPTS = {"max_pause": (0.1, 10.0), "keep_pause": (0.05, 5.0), "pre_pad": (0.0, 0.5), "post_pad": (0.0, 0.8)}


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
    cfg.cut_untranscribed = bool(o.get("cut_untranscribed"))
    return cfg


def run(src, out_dir=None, options=None, progress=None):
    """Plan (and optionally render) the edit. Returns a JSON-serialisable result dict.

    options: model, language, words (path to cached words.json), retranscribe, prompt, smart,
             llm_model, max_pause, keep_pause, pre_pad, post_pad, fillers, soft_fillers,
             cut_untranscribed, render (default True), verify
    progress(stage, fraction, message)
    """
    o = dict(options or {})
    note = progress or (lambda stage, frac, msg="": None)
    cfg = make_config(o)
    src = os.path.abspath(src)
    out_dir = os.path.abspath(out_dir or os.path.dirname(src))
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(src))[0]
    ext = os.path.splitext(src)[1] or ".mp4"
    P = lambda suffix: os.path.join(out_dir, stem + suffix)
    notes = []

    note("probe", 0.02, "reading file")
    info = A.probe(src)
    if info["vfr"]:
        notes.append("variable frame rate video: cuts can't be frame-exact. Convert to constant frame rate first for best results.")
    note("audio", 0.08, f"analysing audio ({info['duration']:.0f}s)")
    samples = A.load_audio(src)
    env = A.Envelope(samples)
    vad = A.speech_intervals(samples)

    words_path = o.get("words") or P(".words.json")
    cached = os.path.exists(words_path) and not o.get("retranscribe")
    note("transcribe", 0.15, "using cached transcript" if cached else "transcribing (first run downloads the model)")
    words = load_or_transcribe(src, words_path, force=bool(o.get("retranscribe")),
                               model_size=o.get("model", "small.en"), language=o.get("language"))
    if not words:
        raise RuntimeError("no words found; is there speech in this file?")

    removed = dict(planner.find_fillers(words, cfg))
    if o.get("prompt") or o.get("smart"):
        note("claude", 0.55, "asking Claude which words to cut")
        for i, k in llm.plan_removals(words, o.get("prompt"), o.get("llm_model") or llm.DEFAULT_MODEL).items():
            removed.setdefault(i, k)

    note("plan", 0.7, "planning cuts")
    refined = planner.refine_words(words, env, cfg)
    extra = planner.untranscribed_spans(words, refined, vad, cfg) if cfg.cut_untranscribed else []
    cuts, warnings = planner.plan_cuts(words, refined, removed, env, vad, info["fps"], cfg, extra)
    keeps = planner.keep_segments(cuts, info["duration"])
    new_len = sum(b - a for a, b in keeps)
    flagged = [] if cfg.cut_untranscribed else planner.untranscribed_spans(words, refined, vad, cfg)

    cuts_json = [{"start": round(c.start, 6), "end": round(c.end, 6), "kind": c.kind} for c in cuts]
    with open(P(".cuts.json"), "w") as f:
        json.dump(cuts_json, f, indent=1)
    by_kind = {}
    for c in cuts:
        by_kind[c.kind] = by_kind.get(c.kind, 0.0) + c.length
    head = [f"{os.path.basename(src)}: {info['duration']:.1f}s -> {new_len:.1f}s  ({info['duration'] - new_len:.1f}s removed, {len(cuts)} cuts)",
            "removed by kind: " + ", ".join(f"{k} {v:.1f}s" for k, v in sorted(by_kind.items()))]
    lines = list(head)
    if notes:
        lines += ["", "notes:"] + [f"  - {n}" for n in notes]
    if warnings:
        lines += ["", "warnings:"] + [f"  - {w}" for w in warnings]
    if flagged:
        lines += ["", "speech heard but not transcribed (not cut; enable cut_untranscribed to remove):"]
        lines += [f"  - {s:.2f}-{e:.2f}s" for s, e, _ in flagged]
    lines += ["", "cuts:"] + [f"  {c.start:8.2f} -> {c.end:8.2f}  ({c.length:5.2f}s)  {c.kind}" for c in cuts]
    with open(P(".report.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")

    files = {"cuts": P(".cuts.json"), "report": P(".report.txt"), "words": words_path}
    note("export", 0.78, "writing Premiere XML and EDL")
    if info["fps"]:
        export.write_xmeml(P(".xml"), src, keeps, info, name=stem + " (autocut)")
        export.write_edl(P(".edl"), keeps, info["fps"], title=stem)
        files["xml"], files["edl"] = P(".xml"), P(".edl")

    result = {
        "source": src, "original_duration": info["duration"], "new_duration": new_len,
        "cut_count": len(cuts), "removed_by_kind": by_kind, "cuts": cuts_json,
        "warnings": warnings, "notes": notes, "untranscribed": [[s, e] for s, e, _ in flagged],
        "summary": head, "files": files,
    }
    if o.get("render", True):
        out = P(".cut" + ext)
        note("render", 0.85, "rendering")
        render.render(src, out, keeps, info, cfg.fade_ms, cfg.crf)
        files["video"] = out
        if o.get("verify"):
            note("verify", 0.95, "re-transcribing the output")
            from .verify import verify
            result["verify"] = verify(out, [w for i, w in enumerate(words) if i not in removed],
                                      o.get("model", "small.en"), o.get("language"))
    note("done", 1.0, "done")
    return result
