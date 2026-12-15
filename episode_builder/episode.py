"""An episode folder: its inputs, the paths the builder writes, and the report that carries results between steps."""
import json
import re
from pathlib import Path

from .audio import FPS

STEM_KEYS = ("dialogue", "laughs", "bed", "sfx")
REQUIRED_STEMS = ("dialogue", "laughs", "bed")
TRACKS = {1: "Dialogue (mixed)", 2: "Laughs (mixed)", 3: "Bed (mixed)", 4: "Dialogue raw (reference)",
          5: "Effects (mixed)"}
ENABLED = {1: True, 2: True, 3: True, 4: False, 5: True}
PROJECT_SUFFIX = " (mixed)"
# Resolve starts a 24 fps timeline at 01:00:00:00
TIMELINE_START = 3600 * FPS


class Episode:
    def __init__(self, folder, release=None):
        self.dir = Path(folder).resolve()
        if not self.dir.is_dir():
            raise SystemExit(f"no such episode folder: {folder}")
        self.name = self.dir.name
        self.out = self.dir / "outputs"
        self.tl_path = self.dir / "shots" / "timeline.json"
        if not self.tl_path.exists():
            raise SystemExit(f"{self.name}: shots/timeline.json is missing")
        self.tl = json.loads(self.tl_path.read_text(encoding="utf-8"))
        missing = [k for k in ("total", "pic", "dia") if not self.tl.get(k)]
        if missing:
            raise SystemExit("{}: shots/timeline.json lacks {}".format(self.name, ", ".join(missing)))
        self.total = round(self.tl["total"] * FPS)
        self.release = release or self._find_release()
        self.master = self.out / (self.release + ".mp4")
        if not self.master.exists():
            raise SystemExit(f"{self.name}: the master outputs/{self.release}.mp4 is missing")
        self.drp = self.out / (self.release + ".drp")
        self.mixed = self.out / "resolve" / "mixed"
        self.media = self.out / "resolve" / "media"
        self.render_dir = self.out / "resolve" / "render"
        self.backups = self.out / "backups"
        self.reports = self.out / "reports"
        self.report_path = self.reports / "build-report.json"
        # an optional mix saved before AAC encoding, used as a second null reference
        self.premaster = self.dir / "shots" / "review" / "master-mix.wav"
        self.project = self.release + PROJECT_SUFFIX

    def _find_release(self):
        """The master's name: the one .mp4 in outputs with a .check.json beside it, else one with a .drp of the same
        name, else the only .mp4."""
        mp4s = sorted(self.out.glob("*.mp4"))
        for having in (".check.json", ".drp", None):
            found = [p.stem for p in mp4s if having is None or p.with_suffix(having).exists()]
            if len(found) == 1:
                return found[0]
            if found:
                raise SystemExit("{}: several possible masters in outputs/ ({}); choose one with --release".format(
                    self.name, ", ".join(found)))
        raise SystemExit(f"{self.name}: no master .mp4 in outputs/")

    def rel(self, p):
        try:
            return Path(p).resolve().relative_to(self.dir).as_posix()
        except ValueError:
            return str(p)

    def source(self, src):
        """A source path as timeline.json writes it (relative to the episode folder, either slash)."""
        p = Path(str(src).replace("\\", "/"))
        return p if p.is_absolute() else self.dir / p

    def report(self):
        return json.loads(self.report_path.read_text(encoding="utf-8")) if self.report_path.exists() else {}

    def record(self, key, value):
        rep = self.report()
        rep[key] = value
        self.reports.mkdir(parents=True, exist_ok=True)
        self.report_path.write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
        return rep

    def manifest(self):
        """shots/manifest.txt (optional): one 'shot_id vN' per line."""
        m = {}
        p = self.dir / "shots" / "manifest.txt"
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                w = line.split()
                if len(w) >= 2 and re.match(r"v\d+$", w[1]):
                    m[w[0]] = w[1]
        return m
