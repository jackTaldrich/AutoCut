# autocut

Cut dead air, filler words and bad takes from talking-head video **without clipping words**.

The transcript decides *what* to remove. The audio decides *where the cut edges go*, so a bad
transcript timestamp can't slice a word in half.

## Install

```bash
pip install faster-whisper anthropic numpy scipy     # no PyTorch needed
# ffmpeg + ffprobe must be on your PATH (brew install ffmpeg)
```

The first run downloads the Whisper model. An Anthropic API key is needed only for `--prompt` / `--smart` and the
panel's AI edit: set `ANTHROPIC_API_KEY`, or put the key in `~/.autocut/anthropic_key`.

## Use

```bash
# pauses + filler words (no API key needed)
python -m autocut talk.mp4

# plus a plain-English instruction handled by Claude
python -m autocut talk.mp4 --prompt "keep only the parts about pricing, drop tangents and repeated takes"

# plan only: write the cut list / report / Premiere XML, skip the render
python -m autocut talk.mp4 --no-render

# after rendering, re-transcribe the output and list any expected word that went missing
python -m autocut talk.mp4 --verify
```

Outputs (in a `.autocut/` folder next to the input, or `-o DIR`):

| file | what it is |
| --- | --- |
| `talk.cut.mp4` | the rendered edit |
| `talk.report.txt` | what was cut and why, plus warnings (**read the warnings**) |
| `talk.cuts.json` | every cut, full precision, with its reason |
| `talk.xml` | Final Cut Pro 7 XML (xmeml): **import this into Premiere** for an editable timeline |
| `talk.edl` | CMX3600 EDL |
| `talk.words.json` | cached transcript, so re-runs with different settings don't re-transcribe |

Premiere imports **FCP 7 XML and EDL, not FCPXML**. The XML passes a structural check here (parses,
gapless, correct frame math) but **I have not been able to open it in Premiere**, so try it on a short clip first.

## Local service (for a Premiere panel)

```bash
python -m autocut serve        # http://127.0.0.1:8765, prints a token; also stored in ~/.autocut/token
```

Or just double-click `autocut-serve.command` in Finder — same thing, no command line needed.

A panel posts a media file path, polls for progress, then imports the generated XML. Localhost only, every
call except `/health` needs the token, and only whitelisted options are accepted. The panel is in `premiere-panel/`: run `install.ps1` (Windows) or `install.sh` (Mac), restart Premiere, open
Window > Extensions > AutoCut. **It has never been loaded in Premiere.** Adobe's CEP panels are reported not to
load in Premiere 2026 on some setups; if it doesn't appear, a UXP version is the next step.

The endpoint contract:

```
GET  /health                  -> {"ok": true, "version": "..."}        (no token)
POST /plan                    {"path": "/abs/file.mp4", "out_dir": "/abs" (optional),
                               "options": {"prompt": "...", "model": "small.en", "max_pause": 0.6,
                                           "keep_pause": 0.3, "pre_pad": 0.08, "post_pad": 0.15,
                                           "fillers": "um,uh", "soft_fillers": false,
                                           "cut_untranscribed": false, "render": false, "verify": false,
                                           "write_files": true, "clip_start": 12.3, "clip_end": 48.0,
                                           "fps_override": 29.97, "detect_retakes": false,
                                           "ai_edit": false, "pieces": [[0.0, 61.2], [63.0, 120.5]]}}
                              -> 202 {"id": "..."}
GET  /jobs/<id>               -> {"status": "queued|running|done|error", "stage", "progress" 0-1,
                                  "message", "result": {...cuts, warnings, files.xml...}, "error"}
```

Every call except `/health` needs `Authorization: Bearer <token>`. `ai_edit` adds `result.ai`: Claude's
proposed removals, each with its own finished cut or the reason it has none, for a person to accept or not.
`pieces` lists the source ranges still on the timeline, so an already-cut sequence is analysed as it now plays.

## How it avoids clipping words

1. **Words are only ever extended, never shrunk.** Each word's span from the transcript is
   widened outward to where the audio energy actually decays below the noise floor.
2. **Always-kept padding:** 80 ms before each onset, 150 ms after each offset.
3. **VAD guard.** Anything Silero VAD hears as speech is protected too, even if the transcript missed it.
4. **Pauses are shortened, not deleted** (default: anything over 0.6 s becomes 0.3 s).
5. **Edge placement uses the audio.** Cuts land on the quietest nearby point and on the video frame
   grid (so audio and video can't drift apart). When removing a filler, an edge is accepted only if
   the audio left on the kept side is verified quiet; otherwise that cut is **dropped and reported**.
6. **Hard invariant:** no cut may overlap protected audio. Violations are dropped, not trusted.
7. **8 ms fade at every cut edge** (not an overlapping crossfade, which would shift sync).

Tuning flags: `--max-pause`, `--keep-pause`, `--pre-pad`, `--post-pad`, `--fillers um,uh,...`,
`--soft-fillers` (pause-flanked "like", "you know", "I mean"), `--cut-untranscribed`.

Whisper tends to silently delete "um"/"uh" from transcripts. The nudge back toward verbatim output goes in
as `hotwords`, which conditions **every** window — an `initial_prompt` only conditions the first 30 seconds,
and on real speech that was the difference between 2 and 18 fillers found in a three-minute slice. Note that
**a bigger model is not better here**: on that same slice small.en found 18 fillers, medium.en 9 (it tidies
disfluencies away) and large-v3 32 — but large-v3 puts most of them inside continuous speech, where cutting
would clip a word, so none of them survived edge placement and small.en's did. `small.en` is the default.
Models download once into `~/.autocut/models` and are then opened with `local_files_only`, so no run
touches the network; `python -m autocut models` shows what is cached and pre-fetches by name.
Transcription uses faster-whisper's batched pipeline where available — measured at 9-14x realtime
against 2x for the plain path.

Anything the VAD hears but Whisper never transcribed is **listed in the report** (not cut) unless you pass
`--cut-untranscribed`, since it could be a real word Whisper missed.

Filler matching also covers stretched spellings — "ummmm", "uhhh", "errrr" match "um"/"uh"/"er" — and the
report's `fillers:` section says how many were detected, how many were actually removed, and which tokens
*looked* like fillers without being in the word set ("huh", "ooh", "ahem"), so you can see what your own
footage needs before touching `--fillers`.

## What was tested, and what wasn't

Tested here (`python tests/test_planner.py`, `python tests/test_integration.py`):
synthetic speech with soft consonant onsets/tails, filler "um"s and room noise, with transcript timestamps
deliberately wrong, 40 clips and about 560 words per row.

| timestamp error | zero-margin cutter clips | 150 ms-margin cutter clips | autocut clips | fillers removed |
| --- | --- | --- | --- | --- |
| none | 0 | 0 | 0 | 92/98 |
| up to 80 ms | 142 | 0 | 0 | 95/98 |
| up to 150 ms | 198 | 0 | 0 | 96/98 |
| up to 250 ms | 247 | 74 | 0 | 96/98 |
| up to 350 ms | 264 | 135 | **19** | 92/98 |

Background noise (stamps up to 150 ms off): clean to -40 dBFS; at -30 dBFS one word lost only an inaudible
consonant; at -24 dBFS three words lost real voiced audio.

The end-to-end test renders a real video and checks: every cut edge on the frame grid, A/V lengths agree within
1 ms, the output audio matches the planned segments (correlation 0.986), and the XML/EDL are well-formed.

**Not tested here, because the sandbox blocks the model download:** real Whisper transcription on real speech.
Synthetic speech is not real speech. Expect the same behavior, but tune on your own footage. Also untested:
the Claude prompt step against the live API (only its reply parsing), `--verify`, and the XML inside Premiere.

## Known limits

- **Transcript errors beyond about 250 ms** cause clipped words (table above). Use a larger model (`--model large-v3`)
  or a forced aligner if your transcript is that far off. `--verify` will tell you.
- **Very noisy recordings** (about -24 dBFS room noise or worse, or music underneath) break the energy thresholds.
- **Fillers run directly into a neighbouring word** ("so-um") often have no quiet gap; those cuts are dropped
  and listed in the report rather than forced.
- **Variable frame rate video** (most phone footage) can't be cut frame-exactly; the tool warns. Convert to constant frame rate first.
- Whisper on CPU is slow for `large-v3`; start with `--model small.en`.
- `--prompt` and the panel's AI edit send your transcript text to the Anthropic API.
- **AI edit can only cut where the waveform dips**, even if only for one video frame. A slip the speaker runs straight
  through ("gain, sorry, chain") is listed for review but has no clean edge, so it stays yours to cut by hand.
