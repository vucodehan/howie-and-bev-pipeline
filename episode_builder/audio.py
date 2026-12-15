"""Decoding, loudness, alignment, the master's gain over time against the sum of an episode's stems, the null test and
wav writing. Every signal is float64 at 48 kHz."""
import json
import re
import subprocess
import tempfile
from pathlib import Path

import numpy as np
from scipy.signal import oaconvolve

from .tools import ffmpeg, ffprobe

SR = 48000
FPS = 24
SPF = SR // FPS
# the gain fit's window: 5 ms
WIN = 240
# the null test's limits: integrated loudness difference (LU) and residual under the reference (dB)
NULL_MAX_LUFS_DIFF = 0.3
NULL_MAX_RESIDUAL_DB = -30.0


def read(path, ch=2):
    raw = subprocess.run([ffmpeg(), "-v", "error", "-i", str(path), "-ac", str(ch), "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.float32).astype(np.float64)
    return x.reshape(-1, ch) if ch > 1 else x


def read_take(path, start, dur):
    """A take's audio as the cut reads it (input seek, mono, 16-bit), padded to the span."""
    with tempfile.TemporaryDirectory() as d:
        raw = Path(d) / "a.raw"
        subprocess.run([ffmpeg(), "-v", "error", "-y", "-ss", f"{max(0, start):.3f}", "-t", f"{dur:.3f}", "-i",
                        str(path), "-ac", "1", "-ar", str(SR), "-f", "s16le", str(raw)], check=True)
        x = np.frombuffer(raw.read_bytes(), dtype=np.int16).astype(np.float64) / 32768.0
    n = round(dur * SR)
    return np.pad(x, (0, max(0, n - len(x))))[:n]


def write_wav(path, x, bits=24):
    """Stereo (a mono signal is doubled) 48 kHz PCM wav."""
    x = np.asarray(x, np.float64)
    if x.ndim == 1:
        x = np.stack([x, x], 1)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as d:
        raw = Path(d) / "x.raw"
        x.astype(np.float32).tofile(raw)
        subprocess.run([ffmpeg(), "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", str(raw),
                        "-c:a", f"pcm_s{bits}le", str(path)], check=True)
    return path


def lufs(x):
    """(integrated loudness in LUFS, peak in dBFS) by ffmpeg's ebur128."""
    x = np.asarray(x, np.float64)
    if x.ndim == 1:
        x = np.stack([x, x], 1)
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "x.raw"
        x.astype(np.float32).tofile(p)
        err = subprocess.run([ffmpeg(), "-hide_banner", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", str(p), "-af",
                              "ebur128=peak=true", "-f", "null", "-"], capture_output=True, text=True, check=True).stderr
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", err)[-1]), float(re.findall(r"Peak:\s+(-?[\d.]+) dBFS", err)[-1])


def lag(a, b, span=4096):
    """The shift of b against a (samples) that best lines them up, from the loudest second of a's mono sum."""
    ma = a.mean(1) if a.ndim > 1 else a
    mb = b.mean(1) if b.ndim > 1 else b
    n = min(len(ma), len(mb))
    w = SR
    c = np.concatenate([[0.0], np.cumsum(ma[:n] ** 2)])
    e = (c[w:] - c[:-w])[::w // 4]
    s = int(np.argmax(e)) * (w // 4)
    s = min(max(s, span), n - w - span)
    seg = ma[s:s + w]
    xc = oaconvolve(mb[s - span:s + w + span], seg[::-1], mode="valid")
    return int(np.argmax(xc)) - span


def shift(b, k, n):
    """b moved so that its sample k + i sits at i, cut or zero-padded to n samples."""
    out = np.zeros((n,) + b.shape[1:], b.dtype)
    if k >= 0:
        m = min(n, len(b) - k)
        if m > 0:
            out[:m] = b[k:k + m]
    else:
        m = min(n + k, len(b))
        if m > 0:
            out[-k:-k + m] = b[:m]
    return out


def gain_envelope(y, x, win=WIN):
    """The gain the master applied at each sample: over a Hann window, the least-squares fit of the master (y) to the
    mix before it (x); where the mix is near silent the gain is carried across from its neighbours."""
    n = min(len(x), len(y))
    x, y = x[:n].astype(np.float64), y[:n].astype(np.float64)
    w = np.hanning(win)
    num = oaconvolve(y * x, w, mode="same")
    den = oaconvolve(x * x, w, mode="same")
    ok = den > 1e-7 * (den.max() + 1e-12)
    idx = np.arange(n)
    g = np.interp(idx, idx[ok], num[ok] / den[ok]) if ok.any() else np.ones(n)
    return np.clip(g, 1e-3, 100.0)


def compare(s, r):
    """The null test of the sum s against the reference r: aligned to the sample, integrated loudness of each, the
    residual in dB under the reference, and the gain that would best fit s to r."""
    k = lag(s, r)
    n = min(len(s), len(r) - k) if k >= 0 else min(len(s) + k, len(r))
    r2 = r[k:k + n] if k >= 0 else r[:n]
    s2 = s[:n] if k >= 0 else s[-k:-k + n]
    res = s2 - r2
    db_res = 20 * np.log10(np.sqrt(np.mean(res ** 2)) / (np.sqrt(np.mean(r2 ** 2)) + 1e-12) + 1e-12)
    (ls, ps), (lr, pr) = lufs(s2), lufs(r2)
    g = float(np.dot(s2.ravel(), r2.ravel()) / (np.dot(s2.ravel(), s2.ravel()) + 1e-12))
    return {"lag_samples": int(k), "seconds_compared": round(n / SR, 2), "lufs_sum": ls, "lufs_ref": lr,
            "lufs_diff": round(ls - lr, 2), "peak_sum_dbfs": ps, "peak_ref_dbfs": pr,
            "residual_db": round(float(db_res), 1), "best_fit_gain": round(g, 4),
            "pass": bool(abs(ls - lr) <= NULL_MAX_LUFS_DIFF and db_res <= NULL_MAX_RESIDUAL_DB)}


def span_residual(s, r, k, a, b):
    """The residual over samples [a, b) of s against r (r shifted by k), in dB under r's level there."""
    a, b = max(0, a), min(len(s), b)
    if b <= a:
        return None
    ra, rb = a + k, b + k
    if ra < 0 or rb > len(r):
        return None
    d = s[a:b] - r[ra:rb]
    ref = np.sqrt(np.mean(r[ra:rb] ** 2)) + 1e-12
    return round(float(20 * np.log10(np.sqrt(np.mean(d ** 2)) / ref + 1e-12)), 1)


def probe(path):
    r = subprocess.run([ffprobe(), "-v", "error", "-count_packets", "-show_entries",
                        "stream=codec_type,codec_name,bit_rate,nb_read_packets,width,height:format=duration,size",
                        "-of", "json", str(path)], capture_output=True, text=True, check=True)
    j = json.loads(r.stdout or "{}")
    st = {s["codec_type"]: s for s in j.get("streams", [])}
    return {"video_codec": st.get("video", {}).get("codec_name"), "frames": int(st.get("video", {}).get(
        "nb_read_packets") or 0), "width": st.get("video", {}).get("width"), "height": st.get("video", {}).get("height"),
            "audio_codec": st.get("audio", {}).get("codec_name"), "audio_bit_rate": int(st.get("audio", {}).get(
            "bit_rate") or 0), "duration": float(j.get("format", {}).get("duration") or 0),
            "bytes": int(j.get("format", {}).get("size") or 0)}
