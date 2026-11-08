"""After rendering, transcribe the OUTPUT and diff it against the words we meant to keep.
A kept word that is missing from the output is the signature of a clipped word."""
import difflib

from .planner import norm
from .transcribe import transcribe

NEAR_CUT = 0.5   # seconds: how close to a cut a word has to be for its loss to implicate the cut


def verify(out_path, expected_words, model_size="small.en", language=None, cuts=()):
    """Returns {similarity, missing, missing_near_cuts}.

    `missing` alone is not evidence of clipping. Measured on real speech (2026-11-06): a 180 s slice
    came back with 24 "missing" words and 0.76 similarity, and not one of them was inside a cut —
    they were a second transcription pass of the same audio disagreeing with the first about a
    stutter ("and, and, and"), a digit string, and a passage the first pass had timestamped as
    zero-length. Two independent ASR runs simply differ. What a clipped word looks like is a kept
    word going missing NEXT TO A CUT, so that subset is separated out here; it is the one to read.
    """
    got = [norm(w["text"]) for w in transcribe(out_path, model_size=model_size, language=language)]
    exp = [norm(w["text"]) for w in expected_words]
    exp = [(i, t) for i, t in enumerate(exp) if t]
    got = [t for t in got if t]
    sm = difflib.SequenceMatcher(a=[t for _, t in exp], b=got, autojunk=False)
    missing = []
    for tag, i1, i2, _j1, _j2 in sm.get_opcodes():
        if tag in ("delete", "replace"):
            missing += [exp[k] for k in range(i1, i2)]

    near = []
    for i, t in missing:
        w = expected_words[i]
        gap = min((max(c.start - w["end"], w["start"] - c.end, 0.0) for c in cuts), default=9.0)
        if gap <= NEAR_CUT:
            near.append({"word_index": i, "word": t, "start": round(w["start"], 3), "gap_to_cut": round(gap, 3)})
    return {"similarity": sm.ratio(),
            "missing": [{"word_index": i, "word": t} for i, t in missing],
            "missing_near_cuts": near}
