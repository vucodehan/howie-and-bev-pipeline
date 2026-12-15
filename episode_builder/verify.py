"""Picture checks and the read-back of an exported .drp: frame matching against the master, clip framing, and the
project file's sequence, tracks and transforms. Needs no Resolve."""
import filecmp
import json
import re
import shutil
import struct
import subprocess
import zipfile

import numpy as np

from . import drp as drpfile
from .audio import FPS
from .episode import ENABLED, TIMELINE_START, TRACKS
from .tools import ffmpeg


def staged(ep, src, sid):
    """The copy of a source that the project plays: one already in outputs/resolve/media (same size, a name starting
    with the shot), else a copy in outputs/resolve/mixed/media named {sid}-{stem}{suffix}."""
    p = ep.source(src)
    if p.resolve().parent == ep.media.resolve():
        return p
    size = p.stat().st_size
    pats = [f"{sid}-{p.stem}{p.suffix}", f"{sid}-{p.stem}.mp4"]
    cands = [q for q in ep.media.iterdir() if q.is_file() and q.stat().st_size == size] if ep.media.exists() else []
    for name in pats:
        for q in cands:
            if q.name == name:
                return q
    for q in cands:
        if q.name.startswith(sid + "-"):
            return q
    dst = ep.mixed / "media" / pats[0]
    # an earlier copy is reused only while its bytes match the source: a take re-rendered since is copied again
    if not (dst.exists() and filecmp.cmp(p, dst, shallow=False)):
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
    return dst


def clip_transform(c):
    """A picture segment's framing as the cut played it, from its timeline.json entry: 'reframe' (a zoom whose window is
    anchored to one edge; its Resolve zoom and Pan in timeline pixels, and its window in the source's pixels) or a
    centred 'zoom'; None when the segment plays whole."""
    rf = c.get("reframe")
    if rf:
        return {"zoom": float(rf["resolve_zoom"]), "pan": float(rf["resolve_pan_px"]),
                "tilt": float(rf.get("resolve_tilt_px", 0.0)), "window_px": rf.get("window_px"),
                "source_px": rf.get("source_px")}
    z = float(c.get("zoom") or 1.0)
    if abs(z - 1.0) > 1e-6:
        return {"zoom": z, "pan": 0.0, "tilt": 0.0, "window_px": None, "source_px": None}
    return None


def transform_vf(t):
    """The ffmpeg crop that shows a source as a clip transform frames it: the anchored window in the source's pixels, or
    a centred zoom; '' for a whole picture."""
    if not t:
        return ""
    if t.get("window_px"):
        x, y, w, h = t["window_px"]
        sw, sh = t.get("source_px") or (None, None)
        if sw and sh:
            return (f"crop=iw*{int(w)}/{int(sw)}:ih*{int(h)}/{int(sh)}:"
                    f"iw*{int(x)}/{int(sw)}:ih*{int(y)}/{int(sh)},")
        return f"crop={int(w)}:{int(h)}:{int(x)}:{int(y)},"
    z = t["zoom"]
    return f"crop=iw/{z:.6f}:ih/{z:.6f},"


def gray_frames(path, w=96, h=54, t=None):
    """Every frame as a small zero-mean, unit-norm grey image, so that a dot product is a normalized correlation."""
    raw = subprocess.run([ffmpeg(), "-v", "error", "-i", str(path), "-vf",
                          f"{transform_vf(t)}scale={w}:{h},format=gray", "-f",
                          "rawvideo", "-"], capture_output=True, check=True).stdout
    a = np.frombuffer(raw, np.uint8).reshape(-1, h, w).astype(np.float32)
    a = a - a.mean(axis=(1, 2), keepdims=True)
    return a / (np.sqrt((a ** 2).sum(axis=(1, 2), keepdims=True)) + 1e-6)


def master_first_frame(ep, src, in_s, cache):
    """The take frame the master's own render starts a segment on: the cut seeks with -ss {in:.3f} before the input, so
    the first frame is the first decoded after the seek, which is round(in * 24) only when the in-point's fraction of a
    frame is half or more."""
    p = ep.source(src)
    key = (str(p), f"{in_s:.3f}")
    if key not in cache:
        err = subprocess.run([ffmpeg(), "-hide_banner", "-ss", f"{in_s:.3f}", "-i", str(p), "-vf", "showinfo",
                              "-frames:v", "1", "-an", "-f", "null", "-"], capture_output=True, text=True, check=True).stderr
        pts = re.findall(r"pts_time:\s*([-\d.]+)", err)
        cache[key] = round((float(f"{in_s:.3f}") + float(pts[0])) * FPS) if pts else round(in_s * FPS)
    return cache[key]


def matched_in(master_g, cache, media, s, n, r0, span=2, margin=0.0003, t=None):
    """A segment's in-point checked against the master's own frames: the offset from s (-span..span) whose source
    frames best match the master's frames r0..r0+n, averaged over the whole segment; kept at s unless another offset
    matches clearly better (a held picture matches every offset alike). t: the segment's framing (clip_transform), the
    source framed the same way first."""
    key = (media, json.dumps(t, sort_keys=True) if t else "")
    if key not in cache:
        cache[key] = gray_frames(media, t=t)
    src = cache[key]

    def score(off):
        ks = [k for k in range(n) if r0 + k < len(master_g) and 0 <= s + off + k < len(src)]
        return float(np.mean([(master_g[r0 + k] * src[s + off + k]).sum() for k in ks])) if ks else -1.0

    sc = {off: score(off) for off in range(-span, span + 1)}
    best = max(sc, key=sc.get)
    if best != 0 and sc[best] - sc[0] > margin:
        return s + best, f"frame match ({best:+d}, {sc[best]:.4f} against {sc[0]:.4f})"
    return s, "the cut's seek"


def framematch(ep, seq):
    """V1's clip ranges in the .drp against the master: for the first, middle and last frame of each clip, the source
    frame of its media that best matches the master's frame at that record frame (normalized correlation on small grey
    frames, so a grade does not decide it), as an offset from the frame the clip range names."""
    master = gray_frames(ep.master)
    cache = {}
    rows = []
    # each clip's framing from the cut (the clips are in the cut's order: readback's video_order), the source framed
    # the same way before it is matched
    tl_pics = ep.tl["pic"]
    for i, c in enumerate(seq["video"][0]["clips"]):
        f = None
        for d in (ep.media, ep.mixed / "media"):
            if (d / c["name"]).exists():
                f = d / c["name"]
        if f is None:
            rows.append({"clip": c["name"], "error": "media not found"})
            continue
        t = clip_transform(tl_pics[i]) if i < len(tl_pics) else None
        key = (f, json.dumps(t, sort_keys=True) if t else "")
        if key not in cache:
            cache[key] = gray_frames(f, t=t)
        src = cache[key]
        a_in = int(c["in"] or 0)
        rec0 = c["start"] - TIMELINE_START
        out = []
        for kk in sorted({0, c["dur"] // 2, c["dur"] - 1}):
            mf = master[rec0 + kk] if rec0 + kk < len(master) else None
            want = a_in + kk
            if mf is None or want >= len(src):
                continue
            lo, hi = max(0, want - 3), min(len(src), want + 4)
            sims = [float((mf * src[j]).sum()) for j in range(lo, hi)]
            j = int(np.argmax(sims))
            out.append({"k": kk, "offset": lo + j - want, "score": round(sims[j], 4),
                        "score_at_range": round(sims[want - lo], 4)})
        rows.append({"clip": c["name"], "start": rec0, "dur": c["dur"], "in": a_in, "frames": out,
                     **({"framing": t} if t else {})})
    frs = [fr for r in rows for fr in r.get("frames", [])]
    # a held frame matches its neighbours as well as itself: the named frame passes when it matches the master's frame
    # as well as the best of its neighbours does, within the noise of a still picture
    for fr in frs:
        fr["as_good_as_best"] = fr["score_at_range"] >= fr["score"] - 0.0005
    exact = sum(1 for fr in frs if fr["offset"] == 0)
    good = sum(1 for fr in frs if fr["as_good_as_best"])
    return {"frames_checked": len(frs), "best_at_named_frame": exact, "named_frame_as_good_as_best": good,
            "min_score_at_range": min((fr["score_at_range"] for fr in frs), default=None),
            "missing_media": [r["clip"] for r in rows if r.get("error")],
            "clips": rows, "pass": bool(frs) and good == len(frs) and not any(r.get("error") for r in rows)}


def drp_clip_transforms(drp):
    """Each V1 video clip's stored transform values as the .drp file holds them: Resolve keeps a clip's zoom and
    position in its EffectFiltersBA (protobuf; each value a little-endian double after the tag byte 0x11), so the
    doubles found there by clip name, in the file's order."""
    z = zipfile.ZipFile(drp)
    out = []
    for s in [x for x in z.namelist() if x.startswith("SeqContainer/")]:
        t = z.read(s).decode("utf-8", "ignore")
        i = t.find("<AudioTrackVec>")
        vpart = t[:i] if i >= 0 else t
        for c in re.split(r"<Sm2TiVideoClip ", vpart)[1:]:
            nm = re.search(r"<Name>([^<]*)</Name>", c)
            fx = re.search(r"<EffectFiltersBA>([0-9a-fA-F]*)</EffectFiltersBA>", c)
            vals = []
            if fx and fx.group(1):
                b = bytes.fromhex(fx.group(1))
                # an 8-byte header, then a flag byte: 0x80 the protobuf as it is, 0x81 the protobuf zstd-compressed
                # (the Pan is stored as a share of the frame's width, -192 px as -0.1)
                if len(b) > 9 and b[8] == 0x81:
                    try:
                        import zstandard
                    except ImportError:
                        raise SystemExit("reading this .drp's clip transforms needs the zstandard package "
                                         "(pip install -r requirements.txt)")
                    try:
                        b = zstandard.ZstdDecompressor().decompress(b[9:], max_output_size=1 << 20)
                    except zstandard.ZstdError:
                        # unreadable is not a transform
                        b = b""
                elif len(b) > 9 and b[8] == 0x80:
                    b = b[9:]
                for m in re.finditer(rb"\x11", b):
                    k = m.start() + 1
                    if k + 8 <= len(b):
                        v = struct.unpack("<d", b[k:k + 8])[0]
                        # NaN and infinity fail this comparison too
                        if abs(v) < 1e5:
                            vals.append(round(v, 4))
            out.append({"clip": nm.group(1) if nm else "", "values": vals})
    return out


def drp_transforms(drp):
    """The number of V1 video clips in a .drp whose stored transform is not the identity (a value other than 0 and 1)."""
    return sum(1 for c in drp_clip_transforms(drp) if any(v not in (0.0, 1.0) for v in c["values"]))


def readback(ep):
    """The exported .drp read as the file it is: one sequence, V1 in the cut's order, each audio track's name, enabled
    flag and clip count, no effects and default levels, the frames equal to the master's, and V1 frame-matched."""
    if not ep.drp.exists():
        raise SystemExit(f"{ep.name}: outputs/{ep.release}.drp is missing (run `build` first)")
    gain_path = ep.mixed / "gain.json"
    if not gain_path.exists():
        raise SystemExit(f"{ep.name}: run `stems` first (gain.json is missing)")
    seqs = drpfile.read(ep.drp)
    s = seqs[0]
    gain = json.loads(gain_path.read_text(encoding="utf-8"))
    video = [c["name"] for c in s["video"][0]["clips"]]
    want = [staged(ep, c["src"], c["sid"]).name for c in ep.tl["pic"]]
    tracks = s["audio"]
    want_names = [TRACKS[i] for i in range(1, len(tracks) + 1)]
    lines = [r["file"].rsplit("/", 1)[-1] for r in gain["lines"]]
    blobs = {b for tr in tracks for b in tr["blobs"]}
    checks = {"one_sequence": len(seqs) == 1, "video_order": video == want, "frames": s["span"] == ep.total,
              "track_names": [tr["name"] for tr in tracks] == want_names,
              "enabled_as_laid_out": [tr["enabled"] for tr in tracks] == [ENABLED[i] for i in
                                                                          range(1, len(tracks) + 1)],
              "A1_one_clip_per_line": [c["name"] for c in tracks[0]["clips"]] == lines,
              "A2_A3_one_stem_each": all(len(tracks[i]["clips"]) == 1 for i in (1, 2)),
              "A4_take_audio": len(tracks[3]["clips"]) == len(gain["lines"]),
              "no_effects": not any(tr["effects"] for tr in tracks),
              "one_field_blob": len(blobs) == 1}
    # reframed or zoomed segments: their clips carry the framing, as set and read back from the items by the build, and
    # the .drp file holds a transform on as many V1 clips
    want_t = [c["sid"] for c in ep.tl["pic"] if clip_transform(c)]
    got_t = (ep.report().get("build") or {}).get("transforms") or []
    if want_t:
        checks["transforms_on_clips"] = (sorted(x.get("sid") for x in got_t) == sorted(want_t) and
                                         all(x.get("set") and x.get("read_ok") for x in got_t))
        checks["transforms_in_drp"] = drp_transforms(ep.drp) >= len(want_t)
    fm = framematch(ep, s)
    rep = {"drp": ep.rel(ep.drp), "sequences": len(seqs), "video_clips": len(video), "timeline_frames": s["span"],
           "master_frames": ep.total,
           "audio_tracks": [{"track": f"A{tr['index']}", "name": tr["name"], "enabled": tr["enabled"],
                             "clips": len(tr["clips"]), "effects": tr["effects"]} for tr in tracks],
           "checks": checks, "framematch": {k: v for k, v in fm.items() if k != "clips"},
           "transforms_in_drp": [c for c in drp_clip_transforms(ep.drp) if c["values"]] if want_t else [],
           "pass": all(checks.values())}
    ep.record("readback", rep)
    (ep.reports / "framematch.json").write_text(json.dumps(fm, indent=1), encoding="utf-8")
    print(json.dumps(rep, indent=1))
    return rep
