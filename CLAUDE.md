# autocut

Cuts dead air, filler words and bad takes from talking-head video without clipping words. CLI first,
and a local service so a Premiere Pro panel can drive it. Read README.md for usage.

## Commands

```bash
pip install -r requirements.txt            # needs ffmpeg + ffprobe on PATH
python -m autocut talk.mp4                 # plan + render
python -m autocut talk.mp4 --no-render --verify
python -m autocut serve                    # local service for the panel (127.0.0.1:8765)

python tests/test_planner.py               # clipping + filler-removal sweeps (synthetic speech)
python tests/test_integration.py           # real ffmpeg render, frame alignment, XML/EDL
python tests/test_server.py                # auth, validation, real jobs through the API
```

All three must pass before you commit. None of them need the network or a Whisper model.

## Architecture

- `pipeline.py`  the whole job as `run(src, out_dir, options, progress)`; CLI and server both call it
- `planner.py`   the core: transcript + audio -> safe cuts (read its module docstring first)
- `audio.py`     ffprobe/ffmpeg, energy envelope, Silero VAD (bundled with faster-whisper, no torch)
- `transcribe.py`, `llm.py`   Whisper word timestamps; Claude chooses WHICH WORDS to drop (never timestamps)
- `render.py`, `export.py`    ffmpeg concat render; FCP7 XML (xmeml) + CMX3600 EDL for Premiere
- `server.py`    stdlib HTTP service, token-authed, localhost only
- `tests/synth.py`   synthetic speech with soft consonant onsets/tails, fillers, noise, and wrong timestamps

## Invariants. Do not break these

1. **Transcript decides what; audio decides where.** Never place a cut edge from a transcript timestamp alone.
2. **Word spans are only ever extended outward** (`refine_words`), never shrunk.
3. **A removal edge is accepted only if the audio on the kept side is quiet** (`_place_removal_edge`).
   If none qualifies, drop the cut and add a warning. A dropped cut is correct, a clipped word is not.
4. **Cut edges sit on the video frame grid**, or audio/video drift apart over many cuts.
5. **Don't loosen a test threshold to make it pass.** The planner test measures both words clipped AND
   fillers removed on purpose: an early version passed because it silently dropped every filler cut.
6. Fades at cut edges are 8 ms, not overlapping crossfades (those shift sync).
7. The server must stay locked down: 127.0.0.1 only, bearer token, Host-header check, whitelisted options,
   no network-supplied transcript paths. It reads files and runs ffmpeg for whoever holds the token.

## What is NOT verified. Start here on your machine

The first session was in a sandbox that blocks the Whisper model download, so:

1. **Real Whisper on real speech has never run.** Everything was tuned on synthetic speech. First job:
   run on 2-3 minutes of real footage with `--verify`, look at the report, listen to the cuts, then tune
   `pre_pad`/`post_pad`/`max_pause` in `config.py`. If real tails are longer than the 150 ms `post_pad`,
   raise it. Add a short real clip (with the words.json) as a regression fixture if the footage is shareable.
2. The Claude prompt step (`llm.py`) has only had its reply parsing tested, never a live API call.
3. `--verify` (re-transcribe the output and diff) is untested.
4. The XML has never been opened in Premiere. It parses and the frame math is checked, nothing more.
5. Known degradation: transcript timestamps off by 300 ms or more, and background noise near -24 dBFS.

## Premiere panel: contract and status

A CEP panel (Window > Extensions) lives in `premiere-panel/` (install.ps1 / install.sh). It is written but has
never been loaded in Premiere. It is a thin client of the service:

```
GET  /health                  -> {"ok": true, "version": "..."}        (no token)
POST /plan                    {"path": "/abs/file.mp4", "out_dir": "/abs" (optional),
                               "options": {"prompt": "...", "model": "small.en", "max_pause": 0.6,
                                           "keep_pause": 0.3, "pre_pad": 0.08, "post_pad": 0.15,
                                           "fillers": "um,uh", "soft_fillers": false,
                                           "cut_untranscribed": false, "render": false, "verify": false}}
                              -> 202 {"id": "..."}
GET  /jobs/<id>               -> {"status": "queued|running|done|error", "stage", "progress" 0-1,
                                  "message", "result": {...cuts, warnings, files.xml...}, "error"}
```
Every call except /health needs `Authorization: Bearer <token>` (token printed by `autocut serve`, stored
at `~/.autocut/token`). Panel flow: pick media file -> POST /plan with `render:false` -> poll -> import
`result.files.xml` into the project -> the editable "(autocut)" sequence appears.

Open questions that need a real Premiere to answer (CEP vs UXP is undecided):
- **CEP** panels (Window > Extensions) are reported not to load in Premiere 2026 on at least one
  Windows setup (github.com/tmoroney/auto-subs/issues/571). Verify on the actual version before building.
- **UXP** (Window > UXP Plugins, Premiere 25.6+, beta) is Adobe's direction. Unconfirmed: reading clip media
  paths from the active sequence, and `project.importFiles` for xmeml. Workaround for the first: let the user
  pick the file with the UXP file picker. UXP reaching localhost needs the network permission in its manifest.
- Whichever is chosen, test importing `result.files.xml` first. If Premiere rejects it, fall back to the EDL.

## Style

Plain Python 3.9+, stdlib + numpy/scipy/faster-whisper/anthropic only. No PyTorch (heavy install).
Comments explain why, not what. Keep functions small and the invariants above visible.
