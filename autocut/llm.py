"""Prompt-driven editing. Claude only chooses WHICH WORDS go; it never sees or sets timestamps.
Every time boundary still comes from the audio-grounded planner."""
import json
import os
import re

# "claude-sonnet-5-5" was never a real model id, so this path would have failed on the first live
# call even with a key configured (caught 2026-11-08, before it ever made one). Override with
# AUTOCUT_MODEL if a newer model is wanted.
DEFAULT_MODEL = os.environ.get("AUTOCUT_MODEL", "claude-sonnet-5")
DEFAULT_INSTRUCTION = ("Remove false starts, flubbed takes and repeated attempts at the same sentence "
                       "(keep the best, usually the last, take). Keep everything else.")

SYSTEM = """You are an assistant to a video editor. You receive a transcript where every word is \
tagged with its index like `12:word`. You decide which runs of words to DELETE to satisfy the \
editor's instruction.

Rules:
- Reply with ONLY a JSON object: {"remove": [{"start": <int>, "end": <int>, "reason": "<few words>"}]}
  start and end are inclusive word indices. No other text.
- Delete only what the instruction asks for. When unsure, keep the words.
- Prefer deleting whole sentences or clauses. Never leave a sentence grammatically broken.
- When the speaker repeats a take, keep the cleanest complete one and delete the others.
- Never delete a run that is part of a longer word-for-word needed statement just to shorten it.
- Do not delete filler words like um/uh; another step handles those."""


def _chunks(words, size=2500):
    """Split at sentence ends near `size` words."""
    out, start = [], 0
    while start < len(words):
        end = min(start + size, len(words))
        if end < len(words):
            for j in range(end, max(start + size // 2, start + 1), -1):
                if re.search(r"[.!?]$", words[j - 1]["text"]):
                    end = j
                    break
        out.append((start, end))
        start = end
    return out


def plan_removals(words, instruction=None, model=DEFAULT_MODEL, client=None):
    """Returns {word_index: 'llm: <reason>'}."""
    import anthropic

    # The panel exposes this through one text field, so the likeliest failure by far is that nobody
    # set a key on the machine running the service. Say that, rather than surfacing an SDK traceback.
    if client is None and not (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
        raise RuntimeError(
            "an instruction for Claude was given, but ANTHROPIC_API_KEY is not set for the autocut "
            "service — set it in the shell that runs `autocut serve` and restart it, or clear the "
            "instruction field to cut pauses and fillers only")
    client = client or anthropic.Anthropic()
    instruction = instruction or DEFAULT_INSTRUCTION
    removed = {}
    for a, b in _chunks(words):
        body = " ".join(f"{i}:{words[i]['text']}" for i in range(a, b))
        msg = client.messages.create(
            model=model, max_tokens=4000, system=SYSTEM,
            messages=[{"role": "user", "content": f"Editor's instruction: {instruction}\n\nTranscript:\n{body}"}],
        )
        text = "".join(blk.text for blk in msg.content if getattr(blk, "type", "") == "text")
        removed.update(parse_removals(text, a, b))
    return removed


def parse_removals(text, lo, hi):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}
    out = {}
    for item in data.get("remove", []):
        try:
            s, e = int(item["start"]), int(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        s, e = max(s, lo), min(e, hi - 1)          # clamp to this chunk
        for i in range(s, e + 1):
            out[i] = "llm"
    return out
