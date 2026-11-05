"""After rendering, transcribe the OUTPUT and diff it against the words we meant to keep.
A kept word that is missing from the output is the signature of a clipped word."""
import difflib

from .planner import norm
from .transcribe import transcribe


def verify(out_path, expected_words, model_size="small.en", language=None):
    got = [norm(w["text"]) for w in transcribe(out_path, model_size=model_size, language=language)]
    exp = [norm(w["text"]) for w in expected_words]
    exp = [(i, t) for i, t in enumerate(exp) if t]
    got = [t for t in got if t]
    sm = difflib.SequenceMatcher(a=[t for _, t in exp], b=got, autojunk=False)
    missing = []
    for tag, i1, i2, _j1, _j2 in sm.get_opcodes():
        if tag in ("delete", "replace"):
            missing += [exp[k] for k in range(i1, i2)]
    ratio = sm.ratio()
    return {"similarity": ratio, "missing": [{"word_index": i, "word": t} for i, t in missing]}
