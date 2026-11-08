import json
import os

# Whisper silently "cleans up" fillers unless something keeps nudging it toward verbatim output.
# This text is that nudge, and it goes in as `hotwords`, NOT `initial_prompt`: an initial prompt only
# conditions the FIRST 30-second window, and `condition_on_previous_text=False` (which we need, or
# one hallucination poisons the rest of the file) stops it carrying forward, so for a 26-minute file
# it was steering 2% of the audio. Measured on real speech, 2026-11-06, on a 3-minute slice:
# initial_prompt 2 fillers, hotwords 18 — against 124 that Premiere's own transcription found across
# the whole talk, i.e. the difference between filler removal working and not existing.
VERBATIM_PROMPT = "Um, so, uh, I was like, you know, thinking - uh - that, um, we should, I mean, just start. Okay, yeah."

# One predictable place for the models, in this project's own folder next to the token and the
# panel's scratch exports, rather than wherever the HuggingFace cache happens to point. They are
# downloaded once and reused; nothing here ever deletes them.
MODEL_DIR = os.path.join(os.path.expanduser("~"), ".autocut", "models")


# Loaded models, keyed by how they were loaded. The service is long-running, so without this every
# job pays to read the model off disk again.
_LOADED = {}


def cached_path(model_size):
    """Where this model already lives on disk, or None if it has never been fetched.

    Cheap: resolves the snapshot path without loading the model, so it can be used to tell the user
    up front whether a run is about to download anything.
    """
    from faster_whisper.utils import download_model
    try:
        return download_model(model_size, cache_dir=MODEL_DIR, local_files_only=True)
    except Exception:
        return None


def load_model(model_size="small.en", device="auto", compute_type="auto"):
    """Return (model, where_it_came_from) — "memory", "cache" or "downloaded".

    Worth being explicit about, because "is it downloading again?" is otherwise unanswerable: the
    files live in MODEL_DIR, which is this project's own folder rather than whatever the HuggingFace
    cache is set to, and once they are there the model is opened with local_files_only=True. That
    flag cannot reach the network at all — no revision check, no silent re-fetch, and it still works
    with no internet. Only a model that genuinely isn't on disk triggers a download, once.
    """
    key = (model_size, device, compute_type)
    if key in _LOADED:
        return _LOADED[key], "memory"
    from faster_whisper import WhisperModel

    os.makedirs(MODEL_DIR, exist_ok=True)
    where = "cache" if cached_path(model_size) else "downloaded"
    model = WhisperModel(model_size, device=device, compute_type=compute_type,
                         download_root=MODEL_DIR, local_files_only=(where == "cache"))
    _LOADED[key] = model
    return model, where


def batched(model):
    """The batched pipeline if this faster-whisper has one, else None to use the plain path."""
    try:
        from faster_whisper import BatchedInferencePipeline
    except ImportError:
        return None
    try:
        return BatchedInferencePipeline(model=model)
    except Exception:
        return None


def transcribe(audio_path, model_size="small.en", language=None, device="auto", compute_type="auto"):
    model, _where = load_model(model_size, device, compute_type)
    opts = dict(
        language=language,
        word_timestamps=True,
        beam_size=5,
        hotwords=VERBATIM_PROMPT,           # every window, not just the first one — see above
        condition_on_previous_text=False,   # stops one hallucination from poisoning the rest
        vad_filter=True,
        vad_parameters=dict(threshold=0.3, min_silence_duration_ms=400, speech_pad_ms=250),
        hallucination_silence_threshold=2.0,
    )
    # Batched inference, measured on real speech 2026-11-07: 9.6x realtime against 2.0x for the
    # plain path — 26 minutes of talk in under three instead of thirteen — while finding slightly
    # MORE fillers (19 vs 17 on a 3-minute slice) and planning cuts of the same quality (the one
    # edge that looked marginal measured -66 dB, i.e. silence). Explicitly setting int8 or
    # cpu_threads was tried in the same sweep and made it twice as SLOW; leave those on auto.
    runner = batched(model)
    segments, _info = (runner.transcribe(audio_path, batch_size=16, **opts) if runner
                       else model.transcribe(audio_path, **opts))
    words = []
    for seg in segments:
        for w in seg.words or []:
            text = w.word.strip()
            if text:
                words.append({"text": text, "start": float(w.start), "end": float(w.end), "prob": float(w.probability)})
    return words


def load_or_transcribe(audio_path, cache_path, force=False, **kw):
    if not force and os.path.exists(cache_path):
        with open(cache_path) as f:
            return json.load(f)
    words = transcribe(audio_path, **kw)
    with open(cache_path, "w") as f:
        json.dump(words, f, indent=1)
    return words
