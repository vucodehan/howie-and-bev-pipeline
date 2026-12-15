"""Locating ffmpeg and ffprobe: the FFMPEG and FFPROBE environment variables, else the PATH."""
import os
import shutil
from pathlib import Path


def _find(name):
    env = os.environ.get(name.upper())
    if env:
        return env
    ffmpeg = os.environ.get("FFMPEG")
    if ffmpeg:
        # ffprobe ships beside ffmpeg
        sibling = shutil.which(name, path=str(Path(ffmpeg).parent))
        if sibling:
            return sibling
    found = shutil.which(name)
    if not found:
        raise SystemExit(f"{name} not found: put it on the PATH or set the {name.upper()} environment variable")
    return found


def ffmpeg():
    return _find("ffmpeg")


def ffprobe():
    return _find("ffprobe")
