from dataclasses import dataclass, field

FILLERS_DEFAULT = {"um", "uh", "uhm", "umm", "uhh", "erm", "er", "hmm", "hm", "mm", "mmm", "mhm", "ah", "eh"}


@dataclass
class Config:
    # --- pause handling -------------------------------------------------
    max_pause: float = 0.60     # silences longer than this get shortened
    keep_pause: float = 0.30    # total silence left after shortening
    lead_keep: float = 0.20     # silence kept before the first word
    trail_keep: float = 0.30    # silence kept after the last word
    min_cut: float = 0.08       # never make a cut shorter than this

    # --- word protection (the anti-clipping part) -----------------------
    pre_pad: float = 0.08       # audio always kept before a word's onset
    post_pad: float = 0.15      # audio always kept after a word's offset
    max_extend_onset: float = 0.20   # how far the energy walk may extend an onset earlier
    max_extend_offset: float = 0.30  # ... and an offset later
    vad_dilate: float = 0.06    # extra protection around anything the VAD hears as speech
    join_keep: float = 0.06     # silence left where a removed word used to be

    # --- filler handling ------------------------------------------------
    fillers: set = field(default_factory=lambda: set(FILLERS_DEFAULT))
    soft_fillers: bool = False          # "like", "you know", "I mean" when pause-flanked
    cut_untranscribed: bool = False     # cut VAD speech that Whisper never transcribed
    untranscribed_min: float = 0.12
    untranscribed_max: float = 1.00

    # --- render ---------------------------------------------------------
    fade_ms: float = 8.0        # short fade at every cut edge to prevent clicks
    crf: int = 18
