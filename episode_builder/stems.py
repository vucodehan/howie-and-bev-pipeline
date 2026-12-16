"""The audio path (no Resolve): the master checked against its records, the stems gain-matched to it and null-tested,
one wav per dialogue line, and gain.json. Also `simulate`: an exported .drp's enabled audio summed and nulled."""
import glob
import json
import math
import time
from pathlib import Path

import numpy as np

from . import audio as ma
from . import drp as drpfile
from .audio import FPS, SPF, SR
from .episode import REQUIRED_STEMS, STEM_KEYS, TIMELINE_START


def verify_master(ep):
    """The master against its .check.json (frames, duration), its delivery encoding (H.264 with AAC at about 192k,
    1920x1080, under 250 MB, so that a Resolve render cannot stand in for it) and timeline.json's total."""
    pr = ma.probe(ep.master)
    chk_path = ep.master.with_suffix(".check.json")
    chk = json.loads(chk_path.read_text(encoding="utf-8")) if chk_path.exists() else None
    checks = {"h264": pr["video_codec"] == "h264", "aac": pr["audio_codec"] == "aac",
              "aac_bitrate": 150_000 <= pr["audio_bit_rate"] <= 260_000,
              "size": pr["bytes"] < 250e6, "1920x1080": (pr["width"], pr["height"]) == (1920, 1080),
              "timeline_total": abs(pr["frames"] - ep.total) <= 1}
    if chk is not None:
        if chk.get("frames") is not None:
            checks["check_frames"] = int(chk["frames"]) == pr["frames"]
            checks["check_planned"] = abs(int(chk.get("planned_frames", chk["frames"])) - ep.total) <= 1
        dur = chk.get("duration", chk.get("duration_s"))
        if dur is not None:
            checks["check_duration"] = abs(float(dur) - pr["duration"]) <= 0.06
        if chk.get("pass") is not None:
            checks["check_pass"] = bool(chk["pass"])
    rep = {"master": ep.rel(ep.master), "probe": pr, "check_json": ep.rel(chk_path) if chk else None,
           "check": {k: chk.get(k) for k in ("duration", "frames", "planned_frames", "lufs", "true_peak", "pass")}
           if chk else None, "timeline_frames": ep.total, "checks": checks}
    if chk is None:
        rep["note"] = "no .check.json beside this master"
    rep["pass"] = all(checks.values())
    return rep


def stem_sets(ep):
    """Each folder under outputs/resolve that holds the release's dialogue, laughs and bed stems (outputs/resolve itself,
    and any subfolder), never a folder the builder writes."""
    base = ep.out / "resolve"
    if not base.is_dir():
        return []
    skip = ("media", "mixed", "render", "audio")
    sets = []
    for d in [base] + sorted(p for p in base.iterdir() if p.is_dir() and p.name not in skip):
        have = {k: d / (f"{ep.release}-{k}.wav") for k in STEM_KEYS}
        have = {k: f for k, f in have.items() if f.exists()}
        if set(REQUIRED_STEMS) <= set(have):
            sets.append((d, have))
    return sets


def line_spans(ep):
    """One entry per dialogue line in timeline order: its own span on the 24 fps grid, from its first frame (floored) to
    its last (ceiled), ending where the next line's begins, with the take that speaks it."""
    tl = ep.tl
    man = ep.manifest()
    pics = tl["pic"]

    def norm(s):
        return str(s).replace("\\", "/").lower()

    rows = []
    for k, (at, src, a_in, dur, fifth) in enumerate(tl["dia"]):
        p = Path(str(src).replace("\\", "/"))
        same = [c for c in pics if norm(c["src"]) == norm(src)]
        if same:
            sid, ver = same[0]["sid"], same[0]["ver"]
        elif len(p.parts) >= 4 and p.parts[0] == "shots" and p.parts[1] == "takes":
            sid, ver = p.parts[2], p.stem
        elif isinstance(fifth, str):
            sid, ver = fifth, man.get(fifth, "v0")
        else:
            sid, ver = p.stem, "v0"
        filtered = None
        if isinstance(fifth, bool) and fifth:
            filtered = "filtered"
        elif p.suffix.lower() == ".wav" and "phone" in p.stem:
            filtered = "-".join(p.stem.split("-")[-2:])
        # a J-cut: a picture segment of the same take that starts after the line's audio by as much as its in-point
        lead = 0.0
        for c in pics:
            if norm(c["src"]) != norm(src):
                continue
            d_at, d_in = c["at"] - at, c["in"] - a_in
            if -1e-3 <= d_at < dur and abs(d_at - d_in) < 2e-3:
                lead = round(d_at, 4)
                break
        rows.append({"k": k, "sid": sid, "version": ver, "at": at, "src": str(src), "take_in": a_in, "dur": dur,
                     "filtered": filtered, "jcut_lead": lead})
    rows.sort(key=lambda r: (r["at"], r["k"]))
    starts = [max(0, math.floor(r["at"] * FPS + 1e-6)) for r in rows]
    names = {}
    for i, r in enumerate(rows):
        e = min(ep.total, math.ceil((r["at"] + r["dur"]) * FPS - 1e-6))
        if i + 1 < len(rows):
            e = min(e, starts[i + 1])
        r["start_frame"], r["end_frame"] = starts[i], e
        key = "{}-{}".format(r["sid"], r["version"])
        names[key] = names.get(key, 0) + 1
        r["part"] = names[key]
        r["file"] = f"{key}.line.wav" if names[key] == 1 else f"{key}.line-{names[key]}.wav"
    return rows


def filter_chain(ep, filtered):
    """The ffmpeg filter chain recorded for a filtered line: audio.perspective.<name> in shots/constants.json."""
    if not filtered:
        return None
    c = ep.dir / "shots" / "constants.json"
    try:
        return json.loads(c.read_text(encoding="utf-8"))["audio"]["perspective"][filtered]
    except (OSError, KeyError, ValueError):
        return None


def stems(ep):
    """Gain-match the stems to the master, null-test them, and cut the dialogue into one wav per line."""
    out_dir = ep.mixed
    t0 = time.time()
    # an earlier result must not let a later build run if this one stops early
    ep.record("stems", None)
    master = verify_master(ep)
    ep.record("master", master)
    if not master["pass"]:
        raise SystemExit("{}: the master does not match its records: {}".format(ep.name, master["checks"]))
    y = ma.read(ep.master)
    tries = []
    best = None
    for d, files in stem_sets(ep):
        parts = {k: ma.read(f) for k, f in files.items()}
        n = max(len(v) for v in parts.values())
        parts = {k: np.pad(v, ((0, n - len(v)), (0, 0))) for k, v in parts.items()}
        s = sum(parts.values())
        before = ma.compare(s, y)
        k = before["lag_samples"]
        y_al = ma.shift(y, k, n)
        env = ma.gain_envelope(y_al.mean(1), s.mean(1))
        after = ma.compare(s * env[:, None], y)
        # stems that already sum to the master (a linear loudness normalization) are kept as they are: a fit to the
        # decoded master would add AAC's noise to their gain
        as_is = before["pass"] and before["residual_db"] <= after["residual_db"] + 1.0
        tries.append({"stems": ep.rel(d), "one_average_gain": before, "gain_over_time": after, "kept_as_is": as_is})
        score = before["residual_db"] - 1.0 if as_is else after["residual_db"]
        if best is None or score < best[5]:
            best = (d, parts, np.ones(n) if as_is else env, before if as_is else after, k, score, as_is)
    if best is None:
        raise SystemExit(f"{ep.name}: no dialogue, laughs and bed stems of {ep.release} under outputs/resolve")
    d, parts, env, after, k, _, as_is = best
    n = len(env)
    # the gain from a take's raw audio (mono, as the cut reads it) to the old stems: one average gain, or (stems that
    # already carry the master's gain) their own gain over time
    rows = line_spans(ep)
    old_dia = parts["dialogue"].mean(1)
    raw = np.zeros(n)
    mask = np.zeros(n, bool)
    recon_lines = []
    cover = np.zeros(n, np.int16)
    for r in rows:
        a = round(r["at"] * SR)
        cover[a:min(n, a + round(r["dur"] * SR))] += 1
    for r in rows:
        if r["filtered"] or not r["src"].replace("\\", "/").startswith("shots/takes/"):
            continue
        x = ma.read_take(ep.source(r["src"]), r["take_in"], r["dur"])
        a = round(r["at"] * SR)
        b = min(n, a + len(x))
        x = x[:b - a]
        # judged where no other line overlaps it (a J-cut's lead under the line before)
        alone = cover[a:b] == 1
        y_line = old_dia[a:b]
        xa, ya = (x[alone], y_line[alone]) if alone.sum() > SR // 10 else (x, y_line)
        g_line = float(np.dot(ya, xa) / (np.dot(xa, xa) + 1e-12))
        res_line = float(20 * np.log10(np.sqrt(np.mean((ya - g_line * xa) ** 2)) /
                                       (np.sqrt(np.mean(ya ** 2)) + 1e-12) + 1e-12))
        good = res_line <= -40.0
        recon_lines.append({"sid": r["sid"], "version": r["version"],
                            "gain_db": round(20 * math.log10(abs(g_line) + 1e-12), 3),
                            "residual_db": round(res_line, 1), "reproduces_stem": good,
                            "span": (a, b), "alone": alone})
        raw[a:b] += x
        mask[a:b] |= alone
    good_g = [10 ** (c["gain_db"] / 20) for c in recon_lines if c["reproduces_stem"]]
    spread = 20 * math.log10(max(good_g) / min(good_g)) if good_g else 99.0
    # one gain only when it explains every line; a gain that changes over time is fitted otherwise
    if good_g and spread <= 0.3 and all(c["reproduces_stem"] for c in recon_lines):
        g_old = float(np.median(good_g))
        g_stem, stem_gain_kind = np.full(n, g_old), "one average gain"
    else:
        # stems already through a gain over time: that gain, fitted where one line plays
        g_stem, stem_gain_kind = ma.gain_envelope(old_dia * mask, raw * mask), "their own gain over time"
        g_old = float(np.median(g_stem[mask])) if mask.any() else 1.0
        for c in recon_lines:
            a, b = c["span"]
            al = c["alone"]
            ya, fa = old_dia[a:b][al], (g_stem[a:b] * raw[a:b])[al]
            res = 20 * np.log10(np.sqrt(np.mean((ya - fa) ** 2)) / (np.sqrt(np.mean(ya ** 2)) + 1e-12) + 1e-12)
            c["residual_db"], c["reproduces_stem"] = round(float(res), 1), bool(res <= -40.0)
    for c in recon_lines:
        c.pop("span", None)
        c.pop("alone", None)
    goods = [c["residual_db"] for c in recon_lines if c["reproduces_stem"]]
    if not goods:
        raise SystemExit(f"{ep.name}: no line of timeline.json reproduces the dialogue stem from its take")
    recon_db = float(np.median(goods))
    env_abs = env * g_stem
    loud = np.abs(raw) > 0.01
    env_db = 20 * np.log10(env_abs[loud]) if loud.any() else np.zeros(1)
    # the gain-matched stems, each the length of the old stems, 24-bit
    out_dir.mkdir(parents=True, exist_ok=True)
    written = {}
    new = {}
    for key, x in parts.items():
        new[key] = x * env[:, None]
        written[key] = ma.write_wav(out_dir / (f"{ep.release}-{key}.wav"), new[key])
    # the null of the files as written, against the decoded master (and the mix before AAC where one was kept)
    back = sum(ma.read(f) for f in written.values())
    null_files = ma.compare(back, y)
    null_pre = ma.compare(back, ma.read(ep.premaster)) if ep.premaster.exists() else None
    # one wav per line from the gain-matched dialogue stem
    dia = new["dialogue"]
    per_line = []
    for r in rows:
        a, b = r["start_frame"] * SPF, r["end_frame"] * SPF
        if b <= a:
            r["merged_into_next"] = True
            continue
        ma.write_wav(out_dir / r["file"], dia[a:b])
        s0, s1 = round(r["at"] * SR), round((r["at"] + r["dur"]) * SR)
        g = env_abs[max(0, s0):min(n, s1)]
        r["median_gain_db"] = round(float(np.median(20 * np.log10(g))), 2) if len(g) else None
        r["residual_db"] = ma.span_residual(back.mean(1), y.mean(1), k, a, b)
        per_line.append(r)
    # the gain record
    step = int(0.05 * SR)
    blocks = n // step
    curve = 20 * np.log10(env_abs[:blocks * step].reshape(blocks, step).mean(1))
    gain = {"release": ep.release, "episode": ep.name, "master": ep.rel(ep.master), "fps": FPS, "sr": SR,
            "stems_from": ep.rel(d), "stems": {k: ep.rel(f) for k, f in written.items()},
            "stems_kept_as_is": bool(as_is),
            "old_stem_gain": stem_gain_kind, "old_stem_gain_db": round(20 * math.log10(g_old), 3),
            "old_stem_reconstruction_db": round(recon_db, 1),
            "takes_not_reproducing_stem": [c for c in recon_lines if not c["reproduces_stem"]],
            "master_gain_on_dialogue_db": {"p1": round(float(np.percentile(env_db, 1)), 2),
                                           "median": round(float(np.median(env_db)), 2),
                                           "p99": round(float(np.percentile(env_db, 99)), 2)},
            "loudnorm": "dynamic" if float(np.percentile(env_db, 99) - np.percentile(env_db, 1)) > 0.5 else "linear",
            "curve": {"of": "the master's gain on a take's raw audio (mono, as the cut reads it), in dB",
                      "step_s": 0.05, "t0_s": 0.025, "gain_db": [round(float(v), 2) for v in curve]},
            "lines": [{"sid": r["sid"], "version": r["version"], "part": r["part"],
                       "file": ep.rel(out_dir / r["file"]), "timeline_start_s": round(r["start_frame"] / FPS, 4),
                       "timeline_end_s": round(r["end_frame"] / FPS, 4), "start_frame": r["start_frame"],
                       "end_frame": r["end_frame"], "audio_at_s": round(r["at"], 4),
                       "take_in_s": round(r["take_in"], 4), "take_out_s": round(r["take_in"] + r["dur"], 4),
                       "jcut_lead_s": r["jcut_lead"], "picture_in_s": round(r["take_in"] + r["jcut_lead"], 4),
                       "median_gain_db": r["median_gain_db"], "filtered": r["filtered"],
                       "filter_chain": filter_chain(ep, r["filtered"]), "src": r["src"].replace("\\", "/"),
                       "residual_db": r["residual_db"]} for r in per_line],
            "null": {"stem_files_vs_master": null_files, "stem_files_vs_master_before_aac": null_pre}}
    (out_dir / "gain.json").write_text(json.dumps(gain, indent=1), encoding="utf-8")
    worst = max((r["residual_db"] for r in per_line if r["residual_db"] is not None), default=None)
    doubtful = ["{} {} ({:.1f} dB)".format(c["sid"], c["version"], c["residual_db"])
                for c in recon_lines if not c["reproduces_stem"]]
    audio_ok = bool(null_files["pass"] and (worst is None or worst <= -20.0) and recon_db <= -40.0)
    # the null test compares the stems with the master, so it cannot see a wrong take: that is a person's call
    status = "failed" if not audio_ok else "needs review" if doubtful else "pass"
    rep = {"stems_from": ep.rel(d), "kept_as_is": bool(as_is), "tries": tries, "lag_samples": k,
           "old_stem_gain": stem_gain_kind, "old_stem_gain_db": gain["old_stem_gain_db"],
           "old_stem_reconstruction_db": round(recon_db, 1), "recon_lines": recon_lines,
           "takes_not_reproducing_stem": doubtful,
           "master_gain_on_dialogue_db": gain["master_gain_on_dialogue_db"],
           "loudnorm": gain["loudnorm"], "written": {k2: ep.rel(f) for k2, f in written.items()},
           "lines": len(per_line), "worst_line_residual_db": worst, "null_files": null_files, "null_pre_aac": null_pre,
           "gain_json": ep.rel(out_dir / "gain.json"), "seconds": round(time.time() - t0, 1),
           "status": status, "pass": status == "pass"}
    ep.record("stems", rep)
    print(json.dumps({k2: v for k2, v in rep.items() if k2 not in ("tries", "recon_lines")}, indent=1))
    for t in tries:
        print("  tried {}: one gain {:.1f} dB / {:.2f} LU, over time {:.1f} dB / {:.2f} LU, kept as is {}".format(
            t["stems"], t["one_average_gain"]["residual_db"], t["one_average_gain"]["lufs_diff"],
            t["gain_over_time"]["residual_db"], t["gain_over_time"]["lufs_diff"], t["kept_as_is"]))
    return rep


# ---------------------------------------------------------------- simulate: a .drp's enabled audio, read only


def find_media(ep, name):
    for d in (ep.mixed, ep.mixed / "media", ep.out / "resolve", ep.media):
        if (d / name).exists():
            return d / name
    hits = list((ep.out / "resolve").rglob(glob.escape(name)))
    return hits[0] if hits else None


def simulate(ep, drp=None):
    """A .drp's enabled audio tracks, each clip read from its media at its In for its Duration and placed at its Start
    at 0 dB (no level or fade is read from the file), summed and nulled against the master."""
    drp = Path(drp).resolve() if drp else ep.drp
    if not drp.exists():
        raise SystemExit(f"{ep.name}: no .drp to simulate (run `build` first, or pass --drp)")
    s = drpfile.read(drp)[0]
    total = s["span"]
    n = total * SPF
    mix = np.zeros((n, 2))
    used, missing = [], []
    for tr in s["audio"]:
        if not tr["enabled"]:
            continue
        for c in tr["clips"]:
            f = find_media(ep, c["name"])
            if f is None:
                missing.append(c["name"])
                continue
            a_in = int(c["in"] or 0)
            x = ma.read(f)
            seg = x[a_in * SPF:(a_in + c["dur"]) * SPF]
            r0 = (c["start"] - TIMELINE_START) * SPF
            b = min(n, r0 + len(seg))
            mix[r0:b] += seg[:b - r0]
        used.append({"track": f"A{tr['index']}", "name": tr["name"], "clips": len(tr["clips"]),
                     "blobs": tr["blobs"], "effects": tr["effects"]})
    null = ma.compare(mix, ma.read(ep.master))
    rep = {"drp": ep.rel(drp), "enabled_tracks": used, "missing_media": missing, "null_vs_master": null,
           "frames": total, "pass": bool(null["pass"] and not missing)}
    ep.record("simulate", rep)
    print(json.dumps(rep, indent=1))
    return rep
