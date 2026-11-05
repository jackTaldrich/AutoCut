"""Synthetic 'speech': voiced vowels with soft fricative onsets and trailing consonant tails,
filler 'um's, room noise, and a transcript whose timestamps are deliberately wrong.
Not real speech, but it has the property that matters: the quiet edges of words."""
import numpy as np
from scipy.signal import butter, lfilter

SR = 16000


def _formant(x, f, bw):
    r = np.exp(-np.pi * bw / SR)
    th = 2 * np.pi * f / SR
    return lfilter([1 - r], [1, -2 * r * np.cos(th), r * r], x)


def vowel(dur, f0, rng, amp=0.2):
    n = int(dur * SR)
    t = np.arange(n) / SR
    src = 2 * ((t * f0) % 1.0) - 1                       # glottal-ish sawtooth
    x = _formant(_formant(_formant(src, 650 + rng.integers(-150, 150), 90), 1100, 110), 2500, 160)
    x /= np.max(np.abs(x)) + 1e-9
    env = np.minimum(1, t / 0.02) * np.minimum(1, (dur - t) / 0.06)   # 20 ms attack, 60 ms release
    return amp * x * np.clip(env, 0, 1)


def fricative(dur, amp, rng, decay=False):
    n = int(dur * SR)
    b, a = butter(2, [3500 / (SR / 2), 7500 / (SR / 2)], btype="band")
    x = lfilter(b, a, rng.standard_normal(n))
    x /= np.max(np.abs(x)) + 1e-9
    env = np.linspace(1, 0.1, n) if decay else np.linspace(0.3, 1, n)
    return amp * x * env


def make_clip(seed=0, n_words=14, fillers=True, noise=0.0025):
    """returns audio, truth, where truth = [{'start','end','kind'}] are the ACOUSTIC extents."""
    rng = np.random.default_rng(seed)
    parts, truth, t = [], [], 0.0

    def silence(d):
        nonlocal t
        parts.append(np.zeros(int(d * SR)))
        t += d

    def add(sig, kind, lead=0, tail=0):
        nonlocal t
        d = len(sig) / SR
        truth.append({"start": t, "end": t + d, "kind": kind, "cs": t + lead / SR, "ce": t + d - tail / SR})
        parts.append(sig)
        t += d

    silence(rng.uniform(0.8, 1.6))                                     # leading dead air
    for k in range(n_words):
        if fillers and rng.random() < 0.18:
            add(vowel(rng.uniform(0.25, 0.45), 110, rng, amp=0.12), "filler")
            silence(rng.uniform(0.05, 0.25))
        v = vowel(rng.uniform(0.15, 0.35), rng.uniform(100, 170), rng)
        pre = fricative(rng.uniform(0.03, 0.07), 0.02, rng) if rng.random() < 0.6 else np.zeros(0)   # soft onset
        post = fricative(rng.uniform(0.04, 0.08), 0.02, rng, decay=True) if rng.random() < 0.6 else np.zeros(0)  # trailing 's'/'t'
        add(np.concatenate([pre, v, post]), "word", lead=len(pre), tail=len(post))
        r = rng.random()
        silence(rng.uniform(0.04, 0.12) if r < 0.5 else rng.uniform(0.7, 1.5) if r < 0.8 else rng.uniform(0.2, 0.5))
    silence(rng.uniform(0.8, 1.6))                                     # trailing dead air

    x = np.concatenate(parts)
    x += noise * rng.standard_normal(len(x))                           # default ~ -52 dBFS room noise
    return x.astype(np.float32), truth


def jittered_transcript(truth, seed=0, late_start=0.12, early_end=0.15, spread=0.04):
    """A transcript with a bad aligner: word starts land late, word ends land early."""
    rng = np.random.default_rng(seed + 1000)
    words, i = [], 0
    for tr in truth:
        s = tr["start"] + rng.uniform(-spread, late_start)
        e = tr["end"] - rng.uniform(-spread, early_end)
        if e <= s:
            e = s + 0.05
        text = "um" if tr["kind"] == "filler" else f"w{i}"
        i += tr["kind"] != "filler"
        words.append({"text": text, "start": float(s), "end": float(e)})
    return words
