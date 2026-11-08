import argparse
import os
import sys

from . import llm, pipeline
from .config import DEFAULT_MODEL


def build_parser():
    p = argparse.ArgumentParser(prog="autocut", description="Cut pauses, fillers and bad takes without clipping words.")
    p.add_argument("input")
    p.add_argument("-o", "--out-dir", default=None, help="output folder (default: next to the input)")
    p.add_argument("--model", default=DEFAULT_MODEL,
                   help=f"faster-whisper model (default {DEFAULT_MODEL}; bigger is NOT better for fillers — see README)")
    p.add_argument("--language", default=None)
    p.add_argument("--words", default=None, help="use this words.json instead of transcribing")
    p.add_argument("--retranscribe", action="store_true", help="ignore the cached transcript")
    p.add_argument("--prompt", default=None, help="natural-language edit instruction; runs the Claude pass")
    p.add_argument("--smart", action="store_true", help="run the Claude pass with the default 'remove bad takes' instruction")
    p.add_argument("--llm-model", default=llm.DEFAULT_MODEL)
    p.add_argument("--max-pause", type=float, default=None)
    p.add_argument("--keep-pause", type=float, default=None)
    p.add_argument("--pre-pad", type=float, default=None)
    p.add_argument("--post-pad", type=float, default=None)
    p.add_argument("--fillers", default=None, help="comma list replacing the default filler set; '' disables")
    p.add_argument("--soft-fillers", action="store_true", help="also cut pause-flanked 'like', 'you know', 'I mean'")
    p.add_argument("--cut-untranscribed", action="store_true", help="cut speech the VAD hears that Whisper never transcribed")
    p.add_argument("--no-render", action="store_true", help="plan only; write cuts.json/report/xml/edl")
    p.add_argument("--verify", action="store_true", help="re-transcribe the output and report missing words")
    return p


def models_main(argv):
    """`autocut models` — what is cached, where, and how big. Answers "will this download again?"
    without starting a job: a model listed here is opened with local_files_only, which cannot reach
    the network. `autocut models <name>` fetches one ahead of time."""
    from . import transcribe as T

    for name in argv:
        print(f"fetching {name} …")
        T.load_model(name)
    print(f"model cache: {T.MODEL_DIR}")
    known = ["tiny.en", "base.en", "small.en", "medium.en", "large-v3"]
    for name in known:
        path = T.cached_path(name)
        if not path:
            print(f"  {name:10}  not downloaded")
            continue
        size = sum(os.path.getsize(os.path.join(dirpath, f))
                   for dirpath, _d, files in os.walk(path) for f in files)
        print(f"  {name:10}  {size / 1e6:7.0f} MB  {path}"
              + ("   <- used by default" if name == DEFAULT_MODEL else ""))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "serve":
        from .server import main as serve_main
        return serve_main(argv[1:])
    if argv and argv[0] == "models":
        return models_main(argv[1:])

    a = build_parser().parse_args(argv)
    options = {
        "model": a.model, "language": a.language, "words": a.words, "retranscribe": a.retranscribe,
        "prompt": a.prompt, "smart": a.smart, "llm_model": a.llm_model,
        "max_pause": a.max_pause, "keep_pause": a.keep_pause, "pre_pad": a.pre_pad, "post_pad": a.post_pad,
        "fillers": a.fillers, "soft_fillers": a.soft_fillers, "cut_untranscribed": a.cut_untranscribed,
        "render": not a.no_render, "verify": a.verify,
    }

    def progress(stage, frac, msg=""):
        if msg:
            print(f"[{frac:4.0%}] {msg}")

    try:
        r = pipeline.run(a.input, a.out_dir, options, progress)
    except Exception as e:  # clean one-line failure instead of a traceback for expected problems
        if os.environ.get("AUTOCUT_DEBUG"):
            raise
        sys.exit(f"autocut: {e}")

    print("\n".join(r["summary"]))
    if r["warnings"]:
        print(f"\n{len(r['warnings'])} warning(s), see {r['files']['report']}")
    for n in r["notes"]:
        print(f"note: {n}", file=sys.stderr)
    if "video" in r["files"]:
        print(f"wrote {r['files']['video']}")
    if "verify" in r:
        v = r["verify"]
        print(f"verify: similarity {v['similarity']:.3f}, {len(v['missing'])} expected word(s) missing from output")
        for m in v["missing"][:30]:
            print(f"   missing: {m['word']!r} (word #{m['word_index']})")
    print(f"report: {r['files']['report']}")


if __name__ == "__main__":
    main()
