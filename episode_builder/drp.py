"""A DaVinci Resolve project file (.drp) read as the file it is: its sequences, and per sequence the video tracks' clips
and each audio track's name, flags (2 = disabled), clips (name, start, duration, media in), field blobs (a level or a
fade changes the blob) and effects. Needs no Resolve."""
import re
import zipfile


def _clips(blk, tag):
    out = []
    for c in re.split(rf"<{tag} ", blk)[1:]:
        def g(t, clip=c):
            return (re.search(rf"<{t}>([^<]*)</{t}>", clip) or [None, None])[1]

        fx = re.search(r"<EffectFiltersBA>([^<]*)</EffectFiltersBA>", c)
        out.append({"name": g("Name"), "start": int(g("Start")) if (g("Start") or "").isdigit() else g("Start"),
                    "dur": int(g("Duration")) if (g("Duration") or "").isdigit() else g("Duration"), "in": g("In"),
                    "blob": g("FieldsBlob"), "effects": bool(fx and fx.group(1).strip())})
    return out


def _tracks(part, clip_tag):
    out = []
    for k, blk in enumerate(re.split(r"<Sm2TiTrack ", part)[1:]):
        head = blk.split("<Items>")[0]
        tail = blk.split("</Items>")[-1]
        flags = re.search(r"<Flags>(\d+)</Flags>", head)
        name = re.search(r"<UserDefinedName>([^<]*)</UserDefinedName>", tail) or re.search(
            r"<UserDefinedName>([^<]*)</UserDefinedName>", blk)
        clips = _clips(blk, clip_tag)
        out.append({"index": k + 1, "name": name.group(1) if name else "",
                    "flags": int(flags.group(1)) if flags else None,
                    "enabled": (not (int(flags.group(1)) & 2)) if flags else None, "clips": clips,
                    "effects": any(c["effects"] for c in clips), "blobs": sorted({c["blob"] for c in clips if c["blob"]})})
    return out


def read(drp):
    z = zipfile.ZipFile(drp)
    seqs = [n for n in z.namelist() if n.startswith("SeqContainer/")]
    out = []
    for s in seqs:
        t = z.read(s).decode("utf-8", "ignore")
        i = t.find("<AudioTrackVec>")
        vpart = t[:i] if i >= 0 else t
        apart = t[i:] if i >= 0 else ""
        video = _tracks(vpart, "Sm2TiVideoClip")
        if not any(tr["clips"] for tr in video):
            names = re.findall(r"<Name>([^<]+\.(?:mp4|mov|mxf))</Name>", vpart)
            video = [{"index": 1, "name": "", "clips": [{"name": n} for n in names]}]
        audio = _tracks(apart, "Sm2TiAudioClip")
        se = [(int(a), int(b)) for a, b in re.findall(r"<Start>(\d+)</Start>\s*<Duration>(\d+)</Duration>", t)]
        span = (max(a + b for a, b in se) - min(a for a, _ in se)) if se else None
        out.append({"entry": s, "video": video, "audio": audio, "span": span})
    return out


def summary(drp):
    rows = []
    for s in read(drp):
        rows.append({"entry": s["entry"], "span": s["span"],
                     "video": [{"track": f"V{v['index']}", "clips": len(v["clips"])} for v in s["video"]],
                     "audio": [{"track": f"A{a['index']}", "name": a["name"], "enabled": a["enabled"],
                                "clips": len(a["clips"]), "effects": a["effects"], "blobs": len(a["blobs"]),
                                "media": sorted({c["name"] for c in a["clips"]})[:4]} for a in s["audio"]]})
    return rows
