"""Connecting to DaVinci Resolve Studio's scripting API on Windows. The defaults are Resolve's standard install
locations; RESOLVE_EXE, RESOLVE_SCRIPT_API, RESOLVE_SCRIPT_LIB and RESOLVE_LUT_DIR override them."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

RESOLVE_EXE = r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe"
SCRIPT_API = r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting"
SCRIPT_LIB = r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll"
LUT_DIR = r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\LUT"
# command lines of other copies of this builder that drive Resolve
DRIVER = re.compile(r"episode_builder\b.*?\s(build|render|load|full)\b")


def lut_dir():
    return Path(os.environ.get("RESOLVE_LUT_DIR", LUT_DIR))


def resolve_app(launch=True, wait_s=180):
    """The running Resolve (started headless if there is none and launch is set)."""
    if sys.platform != "win32":
        raise SystemExit("this step needs DaVinci Resolve Studio on Windows")
    os.environ.setdefault("RESOLVE_SCRIPT_API", SCRIPT_API)
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", SCRIPT_LIB)
    sys.path.append(os.path.join(os.environ["RESOLVE_SCRIPT_API"], "Modules"))
    try:
        import DaVinciResolveScript as dvr
    except ImportError as e:
        raise SystemExit(f"DaVinci Resolve's scripting module could not be loaded ({e}); install Resolve Studio or set "
                         "RESOLVE_SCRIPT_API and RESOLVE_SCRIPT_LIB")
    r = dvr.scriptapp("Resolve")
    if r is None and launch:
        running = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Resolve.exe"], capture_output=True, text=True,
                                 check=True).stdout
        if "Resolve.exe" not in running:
            # headless: a modal dialog on a GUI start can block scripting
            exe = os.environ.get("RESOLVE_EXE", RESOLVE_EXE)
            if not Path(exe).exists():
                raise SystemExit(f"Resolve.exe not found at {exe}; set RESOLVE_EXE")
            subprocess.Popen([exe, "-nogui"], close_fds=True)
            print("started DaVinci Resolve headless")
        t0 = time.time()
        while r is None and time.time() - t0 < wait_s:
            time.sleep(5)
            r = dvr.scriptapp("Resolve")
        if r is not None:
            for _ in range(30):
                if r.GetProjectManager() is not None:
                    break
                time.sleep(2)
    if r is None:
        raise SystemExit("DaVinci Resolve is not reachable by scripting (Studio, with external scripting set to Local)")
    return r


def others_driving():
    """Other processes of this builder that are driving Resolve: not this process or any of its ancestors (a `full` run,
    a `render` that spawned this one, or a virtual environment's python launcher)."""
    ps = ("Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, Name, CommandLine | "
          "ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                         errors="replace", check=True).stdout.strip()
    if not out:
        raise SystemExit("could not list processes to check that nothing else is driving Resolve")
    rows = json.loads(out)
    rows = rows if isinstance(rows, list) else [rows]
    parent = {r["ProcessId"]: r["ParentProcessId"] for r in rows}
    mine, pid = set(), os.getpid()
    while pid and pid not in mine:
        mine.add(pid)
        pid = parent.get(pid)
    return [r for r in rows if r["ProcessId"] not in mine and str(r["Name"]).lower().startswith("py")
            and DRIVER.search(r["CommandLine"] or "")]


def wait_for_resolve_free(limit_s=3600):
    t0 = time.time()
    while True:
        busy = others_driving()
        if not busy:
            return {"waited_s": round(time.time() - t0)}
        if time.time() - t0 > limit_s:
            raise SystemExit("another process drives Resolve: %s" % [b["CommandLine"][:120] for b in busy])
        print("waiting: another process drives Resolve: %s" % [b["CommandLine"][:120] for b in busy])
        time.sleep(30)
