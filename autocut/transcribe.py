import json
import os

# Whisper tends to silently "clean up" fillers. A prompt that contains them nudges it
# toward verbatim output, which is what makes filler removal possible at all.
VERBATIM_PROMPT = "Um, so, uh, I was like, you know, thinking - uh - that, um, we should, I mean, just start. Okay, yeah."


def transcribe(audio_path, model_size="small.en", language=None, device="auto", compute_type="auto"):
    from faster_whisper import WhisperModel

    model = WhisperModel(model_size, device=device, compute_type=compute_type)
    segments, _info = model.transcribe(
        audio_path,
        language=language,
        word_timestamps=True,
        beam_size=5,
        initial_prompt=VERBATIM_PROMPT,
        condition_on_previous_text=False,   # stops one hallucination from poisoning the rest
        vad_filter=True,
        vad_parameters=dict(threshold=0.3, min_silence_duration_ms=400, speech_pad_ms=250),
        hallucination_silence_threshold=2.0,
    )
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
