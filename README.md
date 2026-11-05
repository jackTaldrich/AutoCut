# autocut

Cut dead air, filler words and bad takes from talking-head video **without clipping words**.

The transcript decides *what* to remove. The audio decides *where the cut edges go*, so a bad
transcript timestamp can't slice a word in half.

## Install

```bash
pip install faster-whisper anthropic numpy scipy     # no PyTorch needed
# ffmpeg + ffprobe must be on your PATH (brew install ffmpeg)
```

The first run downloads the Whisper model. Set `ANTHROPIC_API_KEY` only if you use `--prompt` / `--smart`.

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

Outputs (next to the input, or `-o DIR`):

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

A panel posts a media file path, polls for progress, then imports the generated XML. Localhost only, every
call except `/health` needs the token, and only whitelisted options are accepted. The endpoint contract is
in `CLAUDE.md`. The panel is in `premiere-panel/`: run `install.ps1` (Windows) or `install.sh` (Mac), restart Premiere, open
Window > Extensions > AutoCut. **It has never been loaded in Premiere.** Adobe's CEP panels are reported not to
load in Premiere 2026 on some setups; if it doesn't appear, a UXP version is the next step.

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

Whisper tends to silently delete "um"/"uh" from transcripts. The tool prompts it toward verbatim output;
anything the VAD hears but Whisper never transcribed is **listed in the report** (not cut) unless you pass
`--cut-untranscribed`, since it could be a real word Whisper missed.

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
- `--prompt` sends your transcript text to the Anthropic API.
