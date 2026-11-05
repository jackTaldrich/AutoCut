import os
import subprocess
import tempfile


def build_filter(keeps, duration, has_video, fade_ms):
    parts, n = [], len(keeps)
    for k, (a, b) in enumerate(keeps):
        if has_video:
            parts.append(f"[0:v]trim=start={a:.6f}:end={b:.6f},setpts=PTS-STARTPTS[v{k}]")
        fd = min(fade_ms / 1000.0, (b - a) / 2)
        af = f"[0:a]atrim=start={a:.6f}:end={b:.6f},asetpts=PTS-STARTPTS"
        if a > 1e-6:                      # a cut precedes this segment
            af += f",afade=t=in:st=0:d={fd:.4f}"
        if b < duration - 1e-6:           # a cut follows it
            af += f",afade=t=out:st={max(b - a - fd, 0):.6f}:d={fd:.4f}"
        parts.append(af + f"[a{k}]")
    if has_video:
        ins = "".join(f"[v{k}][a{k}]" for k in range(n))
        parts.append(f"{ins}concat=n={n}:v=1:a=1[outv][outa]")
    else:
        ins = "".join(f"[a{k}]" for k in range(n))
        parts.append(f"{ins}concat=n={n}:v=0:a=1[outa]")
    return ";\n".join(parts)


def render(src, out, keeps, info, fade_ms=8.0, crf=18):
    """Re-encode only the kept segments, concatenated. Audio and video are cut at the same
    instants (frame-aligned by the planner), so sync cannot drift."""
    graph = build_filter(keeps, info["duration"], info["has_video"], fade_ms)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write(graph)
        script = f.name
    try:
        base = ["ffmpeg", "-y", "-v", "error", "-i", src]
        maps = ["-map", "[outv]", "-map", "[outa]"] if info["has_video"] else ["-map", "[outa]"]
        codec = (["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"]
                 if info["has_video"] else [])
        tail = maps + codec + [out]
        # ffmpeg <7 calls it -filter_complex_script, >=7 prefers -/filter_complex
        r = subprocess.run(base + ["-filter_complex_script", script] + tail, capture_output=True, text=True)
        if r.returncode != 0 and "filter_complex_script" in r.stderr:
            r = subprocess.run(base + ["-/filter_complex", script] + tail, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg failed:\n" + r.stderr[-2000:])
    finally:
        os.unlink(script)
