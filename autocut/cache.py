"""One cache slot, wiped the moment it is for something else.

The panel's scratch exports once filled a 460 GB disk, and transcripts accumulated quietly beside
them (two `.words.json` files for two versions of the same sequence were found on 2026-11-08). So
this holds exactly ONE entry: `use(key)` deletes everything that is not that key and hands back a
directory to put things in.

WHAT THE KEY IS, and why it is not the clip window: the key identifies the PROJECT and SEQUENCE (or
plain source file). The clip in/out window deliberately does NOT go into it, because the window
changes neither the audio nor its transcript — re-transcribing 26 minutes because someone dragged a
trim handle would be a bad trade, and anything window-dependent (which cuts, which retake
candidates) is cheap to recompute from the cached transcript. Change sequence, project or source
file and the slot is a different one, so the old contents go.
"""
import hashlib
import os
import shutil

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".autocut", "cache")


def key_for(src, model=None):
    """A name for one piece of AUDIO, so every tool asking about it lands in the same slot.

    Two rules, and the reason for each:

    - **Nothing about the CALLER is in the key.** It used to take project/sequence too, and because
      the retake tool passed the sequence name and the pause tool didn't, the two tools computed
      different keys for the same file — so switching tools wiped the other's transcript and
      re-transcribed 26 minutes (found 2026-11-08, which is the bug behind "can you optimize the
      transcribing process"). A caller must not be able to split the slot by passing more metadata.

    - **"Unchanged" is decided by content, not by mtime.** The panel's own exports are already
      content-addressed by name (`autocut_export_<sequence>_<ms>x<items>`, see exportKeyFor in
      host.jsx): change the sequence's length or item count and the name changes. So for those, the
      name IS the identity, and re-exporting the same sequence — even to a brand new file — still
      hits the cached transcript. Any other file can be edited in place with no name change, so
      those are keyed on size and mtime as well.
    """
    base = os.path.basename(src or "")
    if base.startswith("autocut_export_"):
        ident = base                       # content-addressed by whoever wrote it
    else:
        try:
            st = os.stat(src)
            ident = "%s:%d:%d" % (os.path.abspath(src), st.st_size, int(st.st_mtime))
        except OSError:
            ident = os.path.abspath(src or "")
    return hashlib.sha1((ident + "|" + (model or "")).encode("utf-8", "replace")).hexdigest()[:16]


def use(key):
    """Make `key` the only entry in the cache and return its directory (created if needed)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    freed = 0
    for name in os.listdir(CACHE_DIR):
        if name == key:
            continue
        path = os.path.join(CACHE_DIR, name)
        try:
            freed += _size(path)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
        except OSError:
            pass
    mine = os.path.join(CACHE_DIR, key)
    os.makedirs(mine, exist_ok=True)
    return mine, freed


def _size(path):
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def clear():
    """Drop the whole cache. Nothing in it is anything but a recomputable copy."""
    freed = _size(CACHE_DIR)
    shutil.rmtree(CACHE_DIR, ignore_errors=True)
    return freed
