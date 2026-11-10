from dataclasses import dataclass, field

# Measured on real speech 2026-11-06, not assumed: small.en found 18 fillers in a 3-minute slice,
# medium.en 9, large-v3 32 but almost all of them inside continuous speech where nothing can be cut.
# Bigger is not better for this job, and small.en is also the fastest.
DEFAULT_MODEL = "small.en"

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
    # A filler the speaker ran straight through can't be removed without clipping the words either
    # side, so one longer than max_filler is shortened from the inside instead (filler to filler,
    # nothing else can be touched) down to keep_filler of itself.
    max_filler: float = 0.35
    keep_filler: float = 0.20
    # OFF by default since 2026-11-08, because it clips words on real speech. The idea was that a
    # cut strictly inside a filler splices filler to filler, so no word can be clipped however wrong
    # the timestamps are. Measured on the real 26-minute talk, that premise is false: of 64 trims,
    # 120 of their 128 edges had a peak above -40 dB and the loudest was -4.6 dB — full-level speech.
    # `filler_extent` routinely overruns into the neighbouring word (two of the worst spans came
    # from Whisper tokens of ZERO length, so the span was invented around a misplaced instant), and
    # the trim then cuts 15-40 ms into real speech. Thresholding cannot rescue it: requiring a trim
    # edge below -25 dB leaves 2 of 64 alive, and the relative test fails too — peak-minus-mean is a
    # median 19.7 dB at trim edges against 15.9 dB inside ordinary kept words, i.e. no separation.
    # The user's standing priority settles it: not clipping beats removing every filler.
    trim_fillers: bool = False
    # ... but a "filler" longer than this probably isn't only a filler: Whisper merges neighbouring
    # words into the token (a 1.36 s "uh" measured on real speech), and trimming the middle out of
    # that would cut a real word. Those are left alone and reported instead.
    max_filler_span: float = 1.0
    fillers: set = field(default_factory=lambda: set(FILLERS_DEFAULT))

    # --- stutters -------------------------------------------------------
    # A repeated word counts as a stutter only if the first go was cut short and the second follows
    # immediately; see planner.find_stutters for why text matching alone is not enough.
    cut_stutters: bool = True
    stutter_gap: float = 0.25    # at most this much silence between the two attempts
    stutter_ratio: float = 0.8   # the first attempt must be at most this fraction of the second
    # --- retakes (candidates for review, never cut automatically) -------
    # See planner.find_retakes: a phrase repeated verbatim after a false start. Detection only.
    retake_min_words: int = 2    # shorter than this is a stutter's job, not a retake's
    retake_max_words: int = 8    # longest phrase match considered
    retake_window: float = 12.0  # the restart has to begin within this long of the first attempt
    retake_break: float = 0.30   # silence after the first attempt that reads as breaking off

    # --- AI edit: where a multi-word removal may begin and end --------------
    # See planner.find_anchors.
    anchor_voiced: float = 0.05  # audible time that counts as a word being on that side of a silence
    moment_margin: float = 6.0   # dB over the quiet thresholds a one-frame dip may sit: edge_safety's own limit
    moment_reach: int = 3        # frames out from the end of a kept word to look for that dip

    soft_fillers: bool = False          # "like", "you know", "I mean" when pause-flanked
    cut_untranscribed: bool = False     # cut VAD speech that Whisper never transcribed
    untranscribed_min: float = 0.12
    untranscribed_max: float = 1.00

    # --- render ---------------------------------------------------------
    fade_ms: float = 8.0        # short fade at every cut edge to prevent clicks
    crf: int = 18
