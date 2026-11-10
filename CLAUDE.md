# autocut

Cuts dead air, filler words and bad takes from talking-head video without clipping words. CLI first,
and a local service so a Premiere Pro panel can drive it. Read README.md for usage.

## Commands

```bash
pip install -r requirements.txt            # needs ffmpeg + ffprobe on PATH
python -m autocut talk.mp4                 # plan + render
python -m autocut talk.mp4 --no-render --verify
python -m autocut serve                    # local service for the panel (127.0.0.1:8765)
pkill -f 'autocut serve'                   # stop it — closing its Terminal window does NOT

python tests/test_planner.py               # clipping + filler-removal sweeps (synthetic speech)
python tests/test_integration.py           # real ffmpeg render, frame alignment, XML/EDL
python tests/test_server.py                # auth, validation, real jobs through the API

sh premiere-panel/install.sh               # copy the panel into Premiere's extensions folder
python -m autocut models                   # what's in the model cache, and pre-fetch by name
```

All three tests must pass before you commit. None of them need the network or a Whisper model.

**A running service keeps the code it started with.** Every change to `autocut/*.py` needs the
service restarted before the panel sees it. Closing its Terminal window does not stop it — only
`pkill -f 'autocut serve'` or Ctrl-C does. Do not leave a detached service running: it holds port
8765 and makes the next `python -m autocut serve` fail.

**After editing anything in `premiere-panel/` (host.jsx, main.js, index.html, the manifest), run
`sh premiere-panel/install.sh`.** Premiere loads the copy under
`~/Library/Application Support/Adobe/CEP/extensions/com.autocut.panel`, not the repo. Then fully
restart Premiere: ExtendScript changes don't reload any other way.

## Architecture

- `pipeline.py`  the whole job as `run(src, out_dir, options, progress)`; CLI and server both call it
- `planner.py`   the core: transcript + audio -> safe cuts (read its module docstring first)
- `audio.py`     ffprobe/ffmpeg, energy envelope, Silero VAD (bundled with faster-whisper, no torch)
- `transcribe.py`, `llm.py`   Whisper word timestamps; Claude chooses WHICH WORDS to drop (never timestamps).
  The panel's "AI edit" gives Claude the whole talk annotated from the waveform; it can only start or end a
  removal at a silence or one-frame dip found by `planner.find_anchors`, and `planner.range_cut` removes a range whole or not at all
- `render.py`, `export.py`    ffmpeg concat render; FCP7 XML (xmeml) + CMX3600 EDL for Premiere
- `server.py`    stdlib HTTP service, token-authed, localhost only
- `tests/synth.py`   synthetic speech with soft consonant onsets/tails, fillers, noise, and wrong timestamps

## Invariants. Do not break these

1. **Transcript decides what; audio decides where.** Never place a cut edge from a transcript timestamp alone.
2. **Word spans are only ever extended outward** (`refine_words`), never shrunk. The one exception
   runs the other way on purpose: `tighten_removal` hands back the *silent* ends of a span that is
   about to be REMOVED (Whisper's filler timestamps can be wildly long), which only ever makes a cut
   smaller, and gives back nothing audible — so a removed word can't be left as a fragment.
3. **A removal edge is accepted only if the audio on the kept side is quiet — by BOTH mean energy
   and PEAK** (`_place_removal_edge`/`_kept_side_quiet`). Mean energy over a 25 ms window smooths
   straight over a consonant burst, and a cut placed on one clips the word. If no edge qualifies,
   drop the cut and add a warning. A dropped cut is correct, a clipped word is not: **not clipping
   beats removing every filler.** For the same reason `cfg.trim_fillers` (`_shorten_filler`, kind
   `filler_trim`) is OFF by default: a filler's span can overrun into the neighbouring word, so a
   cut inside it is not guaranteed to be filler on both sides.
   AI edit's one-frame moments (`planner._moment`) follow the same rule with a shorter window: the
   whole frame on the kept side must be down, by sample peak and by edge_safety's own window and limit.
4. **Cut edges sit on the video frame grid**, or audio/video drift apart over many cuts.
5. **An instrument that exempts a case cannot be trusted about that case.** `edge_safety` measures
   **every** cut, with no exemptions: if a kind cannot pass, that kind is the problem.
   `tests/test_planner.py::check_no_loud_cut_edges` pins both halves.
5b. **Don't loosen a test threshold to make it pass.** The planner test measures both words clipped AND
   fillers removed on purpose: a test on clipping alone passes by dropping every filler cut.
6. Fades at cut edges are 8 ms, not overlapping crossfades (those shift sync).
7. The server must stay locked down: 127.0.0.1 only, bearer token, Host-header check, whitelisted options,
   no network-supplied transcript paths. It reads files and runs ffmpeg for whoever holds the token.
