import json
import subprocess

import numpy as np

SR = 16000


def _run(cmd, **kw):
    try:
        return subprocess.run(cmd, check=True, **kw)
    except FileNotFoundError:
        raise RuntimeError(f"{cmd[0]} not found. Install ffmpeg and make sure it is on your PATH.") from None
    except subprocess.CalledProcessError as e:
        detail = (e.stderr if isinstance(e.stderr, str) else (e.stderr or b"").decode("utf-8", "replace")).strip().splitlines()
        raise RuntimeError(f"{cmd[0]} could not read this file as media" + (f": {detail[-1]}" if detail else "")) from None


def probe(path):
    out = _run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
               capture_output=True, text=True).stdout
    j = json.loads(out)
    info = {
        "duration": float(j["format"]["duration"]),
        "has_video": False, "has_audio": False,
        "fps": None, "vfr": False, "width": None, "height": None,
        "audio_rate": 48000, "audio_channels": 2,
    }

    def rate(s):
        try:
            n, d = s.split("/")
            return float(n) / float(d) if float(d) else 0.0
        except Exception:
            return 0.0

    for s in j["streams"]:
        if s["codec_type"] == "video" and not info["has_video"] and not s.get("disposition", {}).get("attached_pic"):
            info["has_video"] = True
            avg, base = rate(s.get("avg_frame_rate", "0/1")), rate(s.get("r_frame_rate", "0/1"))
            info["fps"] = base or avg
            info["vfr"] = bool(avg and base and abs(avg - base) / base > 0.01)
            info["width"], info["height"] = s.get("width"), s.get("height")
        elif s["codec_type"] == "audio" and not info["has_audio"]:
            info["has_audio"] = True
            info["audio_rate"] = int(s.get("sample_rate", 48000))
            info["audio_channels"] = int(s.get("channels", 2))
    if not info["has_audio"]:
        raise RuntimeError("input has no audio stream")
    return info


def load_audio(path, sr=SR):
    raw = _run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
               capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


class Envelope:
    """Short-time energy in dB (25 ms window, 10 ms hop), a matching PEAK envelope, and adaptive
    thresholds for both.

    The peak series exists because mean energy over 25 ms smooths straight over a consonant burst:
    a /t/ or /k/ release can sit 20 dB above the noise floor for 5 ms and still leave the window's
    average looking like silence. A cut edge placed there clips the word. Energy decides where
    speech *is*; the peak decides whether a given instant is safe to cut on.
    """

    def __init__(self, audio, sr=SR, hop_ms=10, win_ms=25):
        hop, win = int(sr * hop_ms / 1000), int(sr * win_ms / 1000)
        self.sr, self.duration, self.audio = sr, len(audio) / sr, audio
        n = 1 + max(0, (len(audio) - win) // hop)
        cs = np.concatenate([[0.0], np.cumsum(audio.astype(np.float64) ** 2)])
        idx = np.arange(n) * hop
        self.db = 10 * np.log10((cs[np.minimum(idx + win, len(audio))] - cs[idx]) / win + 1e-10)
        self.hop, self.center = hop / sr, win / 2 / sr
        self.floor = float(np.percentile(self.db, 5))
        self.peak = float(np.percentile(self.db, 95))
        # "above the noise floor": at least 6 dB, or a quarter of the dynamic range
        self.thr = self.floor + max(6.0, 0.25 * (self.peak - self.floor))

        # Peak of |sample| over the same windows: block maxima, then a rolling max across the
        # blocks each window spans. Same length and indexing as self.db, so frame_at works for both.
        blocks = max(1, int(np.ceil(win / hop)))
        nb = len(audio) // hop
        bmax = np.abs(audio[:nb * hop].astype(np.float64)).reshape(nb, hop).max(axis=1) if nb else np.zeros(1)
        if len(bmax) < n + blocks:
            bmax = np.concatenate([bmax, np.zeros(n + blocks - len(bmax))])
        rolling = bmax[:n].copy()
        for k in range(1, blocks):
            rolling = np.maximum(rolling, bmax[k:n + k])
        self.pk = 20 * np.log10(rolling + 1e-10)
        self.pk_floor = float(np.percentile(self.pk, 5))
        self.pk_peak = float(np.percentile(self.pk, 95))
        self.pk_thr = self.pk_floor + max(6.0, 0.25 * (self.pk_peak - self.pk_floor))

    def peak_db(self, a, b):
        """Loudest single moment in [a, b] — catches the transient that mean_db averages away."""
        i, j = self.frame_at(a), self.frame_at(b)
        return float(np.max(self.pk[i:max(j, i) + 1]))

    def sample_peak_db(self, a, b):
        """Loudest sample in [a, b], for a stretch too short to read off the 25 ms windows."""
        i, j = max(0, int(a * self.sr)), min(len(self.audio), int(b * self.sr))
        return float(20 * np.log10(np.abs(self.audio[i:j]).max() + 1e-10)) if j > i else -200.0

    def frame_at(self, t):
        return int(min(max(round((t - self.center) / self.hop), 0), len(self.db) - 1))

    def time_of(self, i):
        return i * self.hop + self.center

    def mean_db(self, a, b):
        i, j = self.frame_at(a), self.frame_at(b)
        return float(np.mean(self.db[i:max(j, i) + 1]))


def speech_intervals(audio, sr=SR, threshold=0.35):
    """Silero VAD (bundled with faster-whisper, runs on onnxruntime, no torch)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    opts = VadOptions(threshold=threshold, min_speech_duration_ms=60,
                      min_silence_duration_ms=80, speech_pad_ms=0)
    ts = get_speech_timestamps(audio, opts, sampling_rate=sr)
    return [(d["start"] / sr, d["end"] / sr) for d in ts]
