"""Command line: python -m episode_builder <command> <episode folder>."""
import argparse
import json
import subprocess
import sys
from pathlib import Path

# exit status when Resolve refuses to start a render, which a new process may get past
RENDER_REFUSED = 3
RENDER_TRIES = 3
# exit status when the audio passes but a take does not match its line in the dialogue stem
NEEDS_REVIEW = 4


def _build_options(p):
    p.add_argument("--lut", metavar="NAME", help="set this LUT on every V1 clip: a path relative to Resolve's LUT "
                   "folder (default: no LUT)")
    m = p.add_mutually_exclusive_group()
    m.add_argument("--markers-drp", metavar="DRP", help="carry the timeline markers over from this .drp (default: the "
                   "episode's own .drp if it has one, else markers written from timeline.json)")
    m.add_argument("--no-drp-markers", action="store_true", help="write all markers from timeline.json")
    p.add_argument("--replace-own", action="store_true", help="export, then replace, a same-named Resolve project that "
                   "this builder made earlier today (default: never delete; use a numbered name)")


def parser():
    ap = argparse.ArgumentParser(prog="python -m episode_builder", description="Build a DaVinci Resolve project whose "
                                 "audio matches a delivered master, and verify it.")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def command(name, text, needs_folder=True):
        p = sub.add_parser(name, help=text, description=text)
        if needs_folder:
            p.add_argument("folder", help="episode folder (relative or absolute path)")
            p.add_argument("--release", help="master's file name without .mp4, when outputs/ holds more than one")
        return p

    command("stems", "Audio only: check the master, gain-match the stems, null-test them, cut one wav per line.")
    command("simulate", "Audio only: sum a .drp's enabled audio and null it against the master.").add_argument(
        "--drp", help="the .drp to read (default: the episode's outputs/RELEASE.drp)")
    _build_options(command("build", "Resolve: create the project, export the .drp, read it back and frame-match it."))
    command("render", "Resolve: render the built project's audio and null it against the master.").add_argument(
        "--project", help="Resolve project name (default: the one the last build made)")
    command("readback", "No Resolve: read the exported .drp back and frame-match V1.")
    command("nullrender", "No Resolve: repeat the null test of the last Resolve audio render.")
    command("load", "Resolve: open the built project and save its render settings (used by render).").add_argument(
        "--project", help="Resolve project name")
    _build_options(command("full", "Resolve: run stems, build and render in order, each in its own process."))
    p = command("inspect", "No Resolve: print a .drp's sequences and tracks.", needs_folder=False)
    p.add_argument("drp", help="a DaVinci Resolve project file")
    p.add_argument("--json", metavar="OUT", help="also write the full reading as JSON")
    return ap


def review_note(ep):
    return "NEEDS REVIEW: these takes do not match the dialogue stem: " + ", ".join(
        ep.report()["stems"]["takes_not_reproducing_stem"])


def full(ep, a):
    """Each step in a new process: Resolve renders only after the building session has ended. A take that needs review
    does not stop the build; the run finishes and ends with that status."""
    opts = []
    if a.lut:
        opts += ["--lut", a.lut]
    if a.markers_drp:
        opts += ["--markers-drp", str(Path(a.markers_drp).resolve())]
    if a.no_drp_markers:
        opts.append("--no-drp-markers")
    if a.replace_own:
        opts.append("--replace-own")
    root = Path(__file__).resolve().parent.parent

    def step(cmd, extra=()):
        print(f"== {cmd}", flush=True)
        return subprocess.run([sys.executable, "-u", "-m", "episode_builder", cmd, str(ep.dir), "--release",
                               ep.release, *extra], cwd=str(root),
                              check=False).returncode

    review = False
    for cmd, extra in (("stems", ()), ("build", opts)):
        code = step(cmd, extra)
        if cmd == "stems" and code == NEEDS_REVIEW:
            review = True
        elif code:
            return code
    for _ in range(RENDER_TRIES):
        code = step("render")
        if code != RENDER_REFUSED:
            break
    if review and not code:
        print(f"full: {review_note(ep)}", file=sys.stderr)
        return NEEDS_REVIEW
    return code


def inspect(a):
    from . import drp
    for s in drp.summary(a.drp):
        print("sequence", s["entry"], "span", s["span"], "video", s["video"])
        for t in s["audio"]:
            print(f"  {t['track']} {t['name']!r:<30} on={t['enabled']} clips={t['clips']} fx={t['effects']} "
                  f"blobs={t['blobs']} {t['media']}")
    if a.json:
        Path(a.json).write_text(json.dumps(drp.read(a.drp), indent=1), encoding="utf-8")


def main(argv=None):
    a = parser().parse_args(argv)
    # the modules are imported after parsing, so that --help works before the requirements are installed
    if a.cmd == "inspect":
        return inspect(a)
    from .episode import Episode
    ep = Episode(a.folder, a.release)
    ok = True
    if a.cmd == "stems":
        from .stems import stems
        rep = stems(ep)
        if rep["status"] == "needs review":
            print(f"stems: {review_note(ep)}", file=sys.stderr)
            sys.exit(NEEDS_REVIEW)
        ok = rep["pass"]
    elif a.cmd == "simulate":
        from .stems import simulate
        ok = simulate(ep, a.drp)["pass"]
    elif a.cmd == "readback":
        from .verify import readback
        rep = readback(ep)
        ok = rep["pass"] and rep["framematch"]["pass"]
    elif a.cmd == "full":
        sys.exit(full(ep, a))
    else:
        from . import resolve_build as rb
        if a.cmd == "build":
            rep = rb.build(ep, lut=a.lut, markers_drp=a.markers_drp, drp_markers=not a.no_drp_markers,
                           replace_own=a.replace_own)
            ok = rep["pass"] and rep["framematch"]["pass"]
        elif a.cmd == "render":
            try:
                ok = rb.render(ep, a.project)["pass"]
            except rb.RenderRefused as e:
                print(f"no render: {e}", file=sys.stderr)
                sys.exit(RENDER_REFUSED)
        elif a.cmd == "nullrender":
            ok = rb.nullrender(ep)["pass"]
        else:
            rb.load(ep, a.project)
    if not ok:
        print(f"{a.cmd}: FAILED", file=sys.stderr)
        sys.exit(1)
