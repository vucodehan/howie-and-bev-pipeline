"""The Resolve path: the project in the mixed layout, Resolve's own audio render nulled against the master, and the .drp
exported and read back from the file.

The layout, every clip and track at 0 dB with no effects:
  V1  every picture segment of shots/timeline.json, with a marker per segment
  A1  "Dialogue (mixed)": the gain-matched dialogue stem cut into one clip per line, enabled
  A2  "Laughs (mixed)", A3 "Bed (mixed)": the gain-matched stems, enabled
  A4  "Dialogue raw (reference)": each line's take audio as the cut read it, disabled
  A5  "Effects (mixed)" where the episode has an sfx stem, gain-matched, enabled

An existing Resolve project is never overwritten: a taken name gets a number."""
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import audio as ma
from .audio import FPS
from .episode import ENABLED, TRACKS
from .resolve_env import lut_dir, resolve_app, wait_for_resolve_free
from .verify import (
    clip_transform,
    gray_frames,
    master_first_frame,
    matched_in,
    readback,
    staged,
)

# the folder that holds the package: subprocesses run `-m episode_builder` from it
ROOT = Path(__file__).resolve().parent.parent
RENDER_TAG = "mixed-audio"


class RenderRefused(Exception):
    pass


def sha1(p):
    return hashlib.sha1(Path(p).read_bytes()).hexdigest()


def current_timeline(proj):
    for _ in range(10):
        tl = proj.GetCurrentTimeline() or proj.GetTimelineByIndex(1)
        if tl is not None and tl.GetEndFrame() is not None:
            return tl
        time.sleep(1.0)
    return proj.GetCurrentTimeline()


# ---------------------------------------------------------------- markers


def read_markers(pm, ep, drp):
    """The timeline markers of an earlier project of this episode, read from its .drp imported as a scratch project
    (deleted after): a project already in the database is never opened for this."""
    tmp = ep.release + " (marker read)"
    taken = set(pm.GetProjectListInCurrentFolder() or [])
    k = 2
    while tmp in taken:
        tmp, k = f"{ep.release} (marker read {k})", k + 1
    if not pm.ImportProject(str(Path(drp).resolve()), tmp):
        return None, "ImportProject refused"
    proj = pm.LoadProject(tmp)
    markers, names = {}, []
    if proj is not None:
        tl = current_timeline(proj)
        if tl is not None:
            markers = tl.GetMarkers() or {}
            names = [it.GetName() for it in (tl.GetItemListInTrack("video", 1) or [])]
    return {"project": tmp, "markers": markers, "v1": names}, None


def new_markers(ep, old):
    """Each picture segment's marker: the old marker of the same name in the same order (its colour, name, note and
    duration), its take version updated when the clip's version changed; one written from timeline.json otherwise."""
    by_name = {}
    for f in sorted(old, key=lambda x: int(float(x))):
        by_name.setdefault(old[f]["name"], []).append(old[f])
    seen = {}
    out = []
    for c in ep.tl["pic"]:
        name = c["sid"] + (f" piece {c['piece']}" if c.get("piece") else "")
        i = seen.get(name, 0)
        seen[name] = i + 1
        lst = by_name.get(name) or by_name.get(c["sid"]) or []
        frame = round(c["at"] * FPS)
        if i < len(lst):
            m = dict(lst[i])
            note = m.get("note", "")
            w = note.split(" ", 1)
            if w and re.match(r"v\d+$", w[0]) and w[0] != c["ver"] and re.match(r"v\d+$", str(c["ver"])):
                note = c["ver"] + (" " + w[1] if len(w) > 1 else "")
            out.append({"frame": frame, "color": m.get("color", "Blue"), "name": m.get("name", name), "note": note,
                        "duration": int(m.get("duration", 1)) or 1, "customData": m.get("customData", "")})
        else:
            out.append({"frame": frame, "color": "Blue", "name": name, "note": "{} {}".format(c["ver"], c["sid"]),
                        "duration": 1, "customData": ""})
    return out


# ---------------------------------------------------------------- timeline pieces


def apply_transforms(tl, pics):
    """Each V1 clip whose segment the cut played reframed or zoomed carries the same framing (ZoomX, ZoomY, Pan, Tilt),
    so the timeline shows the master's frame; read back from the item."""
    items = tl.GetItemListInTrack("video", 1) or []
    out = []
    if len(items) != len(pics):
        return [{"error": f"V1 holds {len(items)} clips for {len(pics)} segments"}]
    for it, (_, c) in zip(items, pics):
        t = clip_transform(c)
        if not t:
            continue
        sets = {k: bool(it.SetProperty(k, v)) for k, v in (("ZoomX", t["zoom"]), ("ZoomY", t["zoom"]),
                                                            ("Pan", t["pan"]), ("Tilt", t["tilt"]))}
        read = {k: it.GetProperty(k) for k in ("ZoomX", "ZoomY", "Pan", "Tilt")}
        out.append({"sid": c["sid"], "clip": it.GetName(), "zoom": t["zoom"], "pan": t["pan"], "tilt": t["tilt"],
                    "set": all(sets.values()), "read": read,
                    "read_ok": all(abs(float(read[k] or 0) - v) < 1e-3 for k, v in
                                   (("ZoomX", t["zoom"]), ("ZoomY", t["zoom"]), ("Pan", t["pan"]),
                                    ("Tilt", t["tilt"])))})
    return out


def ensure_stems(proj, tl, total, stem_files, stem_track):
    """Each stem track holds its stem from frame 0; an empty one is placed again, trimmed to the clip's own length when
    the stem is a frame short of the timeline."""
    mp = proj.GetMediaPool()
    bins = [f for f in (mp.GetRootFolder().GetSubFolderList() or []) if f.GetName() == "Stems (mixed)"]
    items = {it.GetName(): it for it in (bins[0].GetClipList() if bins else []) or []}
    note = {}
    t0 = tl.GetStartFrame()
    for key, f in stem_files.items():
        tr = stem_track[key]
        if tl.GetItemListInTrack("audio", tr):
            note[key] = f"on A{tr}"
            continue
        it = items.get(Path(f).name)
        if it is None:
            note[key] = "not in the bin"
            continue
        fr = it.GetClipProperty("Frames")
        n = min(total, int(fr)) if str(fr).isdigit() else total
        got, end = None, n
        for end in (n, n - 1):
            got = mp.AppendToTimeline([{"mediaPoolItem": it, "startFrame": 0, "endFrame": end, "trackIndex": tr,
                                        "recordFrame": t0, "mediaType": 2}])
            if got and got[0]:
                break
        note[key] = f"placed on A{tr} ({end} frames, clip {fr})" if got and got[0] else "append failed"
    return note


# ---------------------------------------------------------------- build


def build(ep, lut=None, markers_drp=None, drp_markers=True, replace_own=False):
    """Create the project, place the timeline, export the .drp and read it back. Returns the read-back report.

    lut: a LUT installed under Resolve's LUT folder (its path relative to that folder), set on node 1 of every V1 clip.
    markers_drp: the .drp whose markers to carry over (default: the episode's own, if it has one).
    replace_own: export and then replace a project of the same name that this builder made earlier today."""
    if lut and not (lut_dir() / lut).is_file():
        raise SystemExit(f"LUT {lut} is not under Resolve's LUT folder {lut_dir()}")
    if markers_drp and not Path(markers_drp).is_file():
        raise SystemExit(f"no such .drp for markers: {markers_drp}")
    stems_rec = ep.report().get("stems")
    if not stems_rec or not stems_rec["null_files"]["pass"]:
        raise SystemExit(f"{ep.name}: run the stems step first (its null test must pass)")
    gain = json.loads((ep.mixed / "gain.json").read_text(encoding="utf-8"))
    t_start = time.time()
    free = wait_for_resolve_free()
    # the .drp already in outputs/, kept before anything is exported over it
    backups = ep.backups
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    backup = None
    prior_build = ep.report().get("build") or {}
    if ep.drp.exists():
        mine = prior_build.get("drp_sha1") == sha1(ep.drp)
        backup = backups / ("{}.{}-{}.drp".format(ep.release, "mixed-previous" if mine else "before-mixed", stamp))
        shutil.copy2(ep.drp, backup)
        assert sha1(backup) == sha1(ep.drp)
    resolve = resolve_app()
    pm = resolve.GetProjectManager()
    prev = pm.GetCurrentProject()
    prev_name = prev.GetName() if prev else None
    prev_page = resolve.GetCurrentPage()
    if prev is not None and prev_name and not prev_name.startswith("Untitled Project"):
        pm.SaveProject()
    noted = {"project": prev_name, "page": prev_page}
    # a database project with the release's own name is exported as it is (it is not opened)
    db_backup = None
    if ep.release in (pm.GetProjectListInCurrentFolder() or []):
        dst = backups / (f"{ep.release}.resolve-db-{stamp}.drp")
        if pm.ExportProject(ep.release, str(dst), True) and dst.exists():
            db_backup = {"project": ep.release, "drp": ep.rel(dst), "bytes": dst.stat().st_size}
    # markers: from the named .drp, else from the episode's own, the last one before this builder first exported over it
    mk, err = None, "not requested"
    if drp_markers:
        firsts = sorted(p for p in backups.iterdir() if p.name.startswith(ep.release + ".before-mixed-"))
        marker_src = Path(markers_drp) if markers_drp else (firsts[0] if firsts else ep.drp)
        mk, err = read_markers(pm, ep, marker_src) if marker_src.exists() else (None, "no .drp")
    taken = set(pm.GetProjectListInCurrentFolder() or [])
    base = ep.project
    replaced = None
    if replace_own and base in taken:
        dst = backups / (f"{ep.release}.mixed-db-{stamp}.drp")
        exported = pm.ExportProject(base, str(dst), True) and dst.exists()
        own = prior_build.get("project") == base and str(prior_build.get("built_at", "")).startswith(stamp[:8])
        if own and exported and pm.DeleteProject(base):
            replaced = {"project": base, "exported_to": ep.rel(dst)}
            taken.discard(base)
    pname, k = base, 2
    while pname in taken:
        pname, k = f"{base} ({k})", k + 1
    proj = pm.CreateProject(pname)
    if not proj:
        raise SystemExit("CreateProject returned None: a dialog in Resolve may be waiting")
    if mk:
        pm.DeleteProject(mk["project"])
    for key, val in (("timelineFrameRate", "24"), ("timelinePlaybackFrameRate", "24"),
                     ("timelineResolutionWidth", "1920"), ("timelineResolutionHeight", "1080"),
                     ("timelineInputResMismatchBehavior", "scaleToCrop")):
        proj.SetSetting(key, val)
    mp = proj.GetMediaPool()
    root = mp.GetRootFolder()
    total = ep.total
    pics = [(staged(ep, c["src"], c["sid"]), c) for c in ep.tl["pic"]]
    lines = gain["lines"]
    refs = [(staged(ep, r["src"], r["sid"]), r) for r in lines]
    line_files = [ep.dir / r["file"] for r in lines]
    stem_files = {k2: ep.dir / v for k2, v in gain["stems"].items() if k2 != "dialogue"}
    pool = {}
    for folder, files in (("Shots", sorted({str(p) for p, _ in pics} | {str(p) for p, _ in refs})),
                          ("Dialogue (mixed)", [str(p) for p in line_files]),
                          ("Stems (mixed)", [str(p) for p in stem_files.values()])):
        f = mp.AddSubFolder(root, folder)
        mp.SetCurrentFolder(f)
        for it in mp.ImportMedia([str(Path(p).resolve()) for p in files]) or []:
            pool[it.GetName()] = it
    mp.SetCurrentFolder(root)
    tl = mp.CreateEmptyTimeline(ep.release)
    proj.SetCurrentTimeline(tl)
    n_audio = 5 if "sfx" in stem_files else 4
    while tl.GetTrackCount("audio") < n_audio:
        tl.AddTrack("audio", "stereo")
    t0 = tl.GetStartFrame()

    def place(items, track, kind):
        infos = [{"mediaPoolItem": pool[Path(p).name], "startFrame": s, "endFrame": e, "trackIndex": track,
                  "recordFrame": t0 + r, "mediaType": kind} for p, s, e, r in items if Path(p).name in pool]
        got = mp.AppendToTimeline(infos) or []
        return len([g for g in got if g])

    def frames(at, dur, src_in):
        r0 = round(at * FPS)
        n = round((at + dur) * FPS) - r0
        s = round(src_in * FPS)
        return s, s + n, r0

    v1, seek_moved = [], []
    master_g = gray_frames(ep.master)
    seek_cache, gray_cache = {}, {}
    for p, c in pics:
        s, e, r0 = frames(c["at"], c["dur"], c["in"])
        s2 = master_first_frame(ep, c["src"], c["in"], seek_cache)
        s3, how = matched_in(master_g, gray_cache, p, s2, e - s, r0, t=clip_transform(c))
        if s3 != s:
            seek_moved.append({"sid": c["sid"], "in_s": c["in"], "rounded": s, "seek": s2, "placed": s3, "by": how})
        v1.append((p, s3, s3 + (e - s), r0))
    a1 = [(ep.dir / r["file"], 0, r["end_frame"] - r["start_frame"], r["start_frame"]) for r in lines]
    a4 = sorted([(p,) + frames(r["audio_at_s"], r["take_out_s"] - r["take_in_s"], r["take_in_s"]) for p, r in refs],
                key=lambda x: x[3])
    placed = {"V1": place(v1, 1, 1), "A1": place(a1, 1, 2), "A4": place(a4, 4, 2)}
    stem_track = {"laughs": 2, "bed": 3, "sfx": 5}
    for key, f in stem_files.items():
        placed[f"A{stem_track[key]}"] = place([(f, 0, total, 0)], stem_track[key], 2)
    tl.SetTrackName("video", 1, "Shots")
    for i in range(1, n_audio + 1):
        tl.SetTrackName("audio", i, TRACKS[i])
        tl.SetTrackEnable("audio", i, ENABLED[i])
    marks = new_markers(ep, (mk or {}).get("markers") or {})
    m_ok = sum(bool(tl.AddMarker(m["frame"], m["color"], m["name"], m["note"], m["duration"], m["customData"]))
               for m in marks)
    tl = current_timeline(proj)
    # a segment the cut played reframed or zoomed carries that framing on its clip
    transforms = apply_transforms(tl, pics)
    tl = current_timeline(proj)
    lut_note, lut_ok = None, True
    if lut:
        proj.RefreshLUTList()
        res = [bool(it.SetLUT(1, lut)) for it in (tl.GetItemListInTrack("video", 1) or [])]
        lut_note, lut_ok = f"{sum(res)} of {len(res)} clips", all(res)
    tl = current_timeline(proj)
    stems_note = ensure_stems(proj, tl, total, stem_files, stem_track)
    tl = current_timeline(proj)
    counts = {"V1": len(tl.GetItemListInTrack("video", 1) or [])}
    counts.update({f"A{i}": len(tl.GetItemListInTrack("audio", i) or []) for i in range(1, n_audio + 1)})
    enabled = {f"A{i}": bool(tl.GetIsTrackEnabled("audio", i)) for i in range(1, n_audio + 1)}
    length = tl.GetEndFrame() - tl.GetStartFrame()
    tl_name = tl.GetName()
    pm.SaveProject()
    # the audio render is a step of its own (`render`, after this process ends): while the scripting session that built
    # the project is connected, StartRendering answers False
    ep.record("render", {})
    ok = pm.ExportProject(pname, str(ep.drp), True)
    reopened = None
    if prev_name and not prev_name.startswith("Untitled Project"):
        pm.LoadProject(prev_name)
        if prev_page:
            resolve.OpenPage(prev_page)
        cur = pm.GetCurrentProject()
        reopened = {"project": cur.GetName() if cur else None, "page": resolve.GetCurrentPage()}
    rep = {"project": pname, "built_at": datetime.now().strftime("%Y%m%d-%H%M%S"), "replaced_own": replaced,
           "v1_in_points_at_master_seek": {"moved": len(seek_moved), "of": len(v1), "segments": seek_moved},
           "timeline": tl_name, "noted_before": noted, "resolve_free": free, "placed": placed,
           "on_tracks": counts, "enabled": enabled, "timeline_frames": length, "master_frames": total, "lut": lut_note,
           "transforms": transforms,
           "markers": {"placed": m_ok, "of": len(marks), "from_old_drp": bool(mk), "error": err},
           "stems": stems_note, "drp": ep.rel(ep.drp), "exported": bool(ok),
           "drp_sha1": sha1(ep.drp) if ok and ep.drp.exists() else None,
           "backup_drp": ep.rel(backup) if backup else None, "backup_db_project": db_backup,
           "reopened": reopened, "seconds": round(time.time() - t_start)}
    ep.record("build", rep)
    print(json.dumps(rep, indent=1, default=str))
    rb = readback(ep)
    if abs(length - total) > 1 or not ok:
        raise SystemExit(f"resolve project incomplete: frames {length} of {total}, exported {ok}")
    if not lut_ok:
        raise SystemExit(f"the LUT was not set on every clip: {lut_note}")
    return rb


# ---------------------------------------------------------------- the audio render


def render_settings(target_dir):
    """An audio-only QuickTime of 24-bit PCM (Resolve lists Wave with no codec)."""
    return {"SelectAllFrames": True, "TargetDir": str(target_dir), "CustomName": RENDER_TAG, "ExportVideo": False,
            "ExportAudio": True, "AudioCodec": "lpcm", "AudioSampleRate": 48000, "AudioBitDepth": 24}


def render_audio(proj, target_dir):
    """The timeline's audio by its own render job, deleted after."""
    if not proj.SetCurrentRenderFormatAndCodec("mov", "ProRes422"):
        return None, "SetCurrentRenderFormatAndCodec(mov, ProRes422) refused"
    target_dir.mkdir(parents=True, exist_ok=True)
    for old in target_dir.glob(f"{RENDER_TAG}.*"):
        old.unlink()
    if not proj.SetRenderSettings(render_settings(target_dir)):
        return None, "SetRenderSettings refused"
    jid = proj.AddRenderJob()
    if not jid:
        return None, "AddRenderJob refused"
    st = {}
    tries = []

    def started():
        return proj.IsRenderingInProgress() or (proj.GetRenderJobStatus(jid) or {}).get("JobStatus") not in (None,
                                                                                                         "Ready")

    try:
        t0 = time.time()
        # StartRendering(jobId) can answer False for a while after a project is built, and the list form leaves the job
        # at Ready, so the single-job call is retried every 15 s
        while time.time() - t0 < 45:
            tries.append(bool(proj.StartRendering(jid)))
            t1 = time.time()
            while time.time() - t1 < 15 and not started():
                time.sleep(0.5)
            if started():
                break
        while started() and time.time() - t0 < 900:
            st = proj.GetRenderJobStatus(jid) or {}
            if not proj.IsRenderingInProgress() and st.get("JobStatus") not in (None, "Ready", "Rendering"):
                break
            time.sleep(1.0)
        st = proj.GetRenderJobStatus(jid) or {}
    finally:
        proj.DeleteRenderJob(jid)
    out = next(iter(target_dir.glob(f"{RENDER_TAG}.*")), None)
    if out is None:
        return None, f"render ended {st} with no file (start calls {tries})"
    return out, (f"rendered ({st.get('JobStatus')}, {st.get('TimeTakenToRenderInMs')} ms, {len(tries)} start calls, "
                 f"{time.time() - t0:.0f} s)")


def render(ep, pname=None):
    """Resolve's own audio render of the built project, in a scripting session of its own after the build's has ended:
    the open project is noted (and saved), the built project loaded, its timeline's audio rendered, the project saved,
    and the noted project reopened on its page; then the null test. Returns the null test's result."""
    pname = pname or (ep.report().get("build") or {}).get("project") or ep.project
    wait_for_resolve_free()
    resolve = resolve_app(launch=False)
    pm = resolve.GetProjectManager()
    cur = pm.GetCurrentProject()
    noted = {"project": cur.GetName() if cur else None, "page": resolve.GetCurrentPage()}
    # StartRendering answers False on a project's first render, and starts at once in a later scripting session once
    # the project was saved with its render settings: a short process of its own loads the project, sets them and saves,
    # and the render runs here after it has ended (`full` tries again in a new process when it is still refused)
    sub = subprocess.run([sys.executable, "-u", "-m", "episode_builder", "load", str(ep.dir), "--release", ep.release,
                          "--project", pname], cwd=str(ROOT), capture_output=True, text=True, timeout=300, check=False)
    if sub.returncode:
        raise SystemExit(f"could not load {pname!r}: {(sub.stderr or sub.stdout)[-300:]}")
    proj = pm.GetCurrentProject()
    if proj is None or proj.GetName() != pname:
        raise SystemExit(f"the open project is {proj.GetName() if proj else None!r}, not {pname!r}")
    for jid in [j.get("JobId") for j in (proj.GetRenderJobList() or [])]:
        proj.DeleteRenderJob(jid)
    out, note = render_audio(proj, ep.render_dir)
    rep = {"project": pname, "file": ep.rel(out) if out else None, "note": note,
           "jobs_left_in_project": len(proj.GetRenderJobList() or []), "noted_before": noted}
    pm.SaveProject()
    if noted["project"] and noted["project"] != pname and not noted["project"].startswith("Untitled Project"):
        pm.LoadProject(noted["project"])
        if noted["page"]:
            resolve.OpenPage(noted["page"])
    c = pm.GetCurrentProject()
    rep["reopened"] = {"project": c.GetName() if c else None, "page": resolve.GetCurrentPage()}
    ep.record("render", rep)
    print(json.dumps(rep, indent=1))
    if not out:
        raise RenderRefused(note)
    return nullrender(ep)


def load(ep, pname=None):
    """Make the built project the open one (the outgoing project saved first), in a process that then ends."""
    pname = pname or ep.project
    resolve = resolve_app(launch=False)
    pm = resolve.GetProjectManager()
    cur = pm.GetCurrentProject()
    if cur is None or cur.GetName() != pname:
        if cur is not None and not cur.GetName().startswith("Untitled Project"):
            pm.SaveProject()
        cur = pm.LoadProject(pname)
        if cur is None:
            raise SystemExit(f"LoadProject({pname!r}) failed")
    ep.render_dir.mkdir(parents=True, exist_ok=True)
    resolve.OpenPage("deliver")
    cur.SetCurrentRenderFormatAndCodec("mov", "ProRes422")
    cur.SetRenderSettings(render_settings(ep.render_dir))
    pm.SaveProject()
    print("loaded", pname, "with its render settings saved")


def nullrender(ep):
    """The rendered file nulled against the decoded master (and the mix before AAC where one was kept)."""
    b = ep.report().get("build") or {}
    rnd = ep.report().get("render") or {}
    if not rnd.get("file"):
        raise SystemExit(f"{ep.name}: no render recorded (run `render` first)")
    x, y = ma.read(ep.dir / rnd["file"]), ma.read(ep.master)
    b["audio_render"] = {"file": rnd["file"], "note": rnd.get("note"),
                         "jobs_left_in_project": rnd.get("jobs_left_in_project")}
    b["null_render_vs_master"] = ma.compare(x, y)
    if ep.premaster.exists():
        b["null_render_vs_master_before_aac"] = ma.compare(x, ma.read(ep.premaster))
    ep.record("build", b)
    print(json.dumps({k: b.get(k) for k in ("audio_render", "null_render_vs_master",
                                            "null_render_vs_master_before_aac")}, indent=1))
    return b["null_render_vs_master"]
