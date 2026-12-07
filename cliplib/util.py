"""Shared helpers: errors, timestamps, FFmpeg discovery, job folders."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JOBS_DIR = ROOT / "jobs"


class ClipperError(Exception):
    """An error with a message meant for the user (no traceback)."""


# ---------------------------------------------------------------- timestamps

_TS_RE = re.compile(r"^\s*(?:(\d+):)?(?:(\d+):)?(\d+(?:\.\d+)?)\s*$")


def parse_ts(value, what: str = "timestamp") -> float:
    """Parse 'HH:MM:SS', 'MM:SS', 'SS' (optionally with .fraction) or a number into seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < 0:
            raise ClipperError(f"Bad {what}: {value!r} is negative.")
        return float(value)
    text = str(value).strip()
    m = _TS_RE.match(text)
    if not m:
        raise ClipperError(
            f"Bad {what}: {value!r}. Use HH:MM:SS (e.g. 01:02:03), MM:SS or seconds."
        )
    a, b, c = m.groups()
    parts = [p for p in (a, b) if p is not None]
    secs = float(c)
    if parts:
        if secs >= 60:
            raise ClipperError(f"Bad {what}: {value!r} (seconds must be under 60).")
        if len(parts) == 2 and int(parts[1]) >= 60:
            raise ClipperError(f"Bad {what}: {value!r} (minutes must be under 60).")
    total = 0.0
    for p in parts:
        total = total * 60 + int(p)
    return total * 60 + secs


def fmt_ts(seconds: float, ms: bool = False) -> str:
    """Seconds -> 'HH:MM:SS' (or 'HH:MM:SS.mmm')."""
    if ms:
        whole_ms = int(round(max(0.0, seconds) * 1000))
        s, milli = divmod(whole_ms, 1000)
        h, rem = divmod(s, 3600)
        return f"{h:02d}:{rem // 60:02d}:{rem % 60:02d}.{milli:03d}"
    s = int(max(0.0, seconds))
    h, rem = divmod(s, 3600)
    return f"{h:02d}:{rem // 60:02d}:{rem % 60:02d}"


# ---------------------------------------------------------------- text

def slugify(text: str, max_len: int = 40) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    return text[:max_len].rstrip("_") or "clip"


# ---------------------------------------------------------------- ffmpeg

_FFMPEG_HELP = (
    "{name} was not found. Install it and open a NEW terminal:\n"
    "    winget install --id Gyan.FFmpeg -e\n"
    "Then check with:  {name} -version"
)


def require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ClipperError(_FFMPEG_HELP.format(name=name))
    return path


def run(cmd: list[str], what: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run a command; on failure raise ClipperError with the tail of stderr."""
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise ClipperError(_FFMPEG_HELP.format(name=cmd[0]))
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-15:])
        raise ClipperError(f"{what} failed (exit code {proc.returncode}):\n{tail}")
    return proc


def probe(path: Path) -> dict:
    """Return {'width', 'height', 'duration', 'has_audio'} for a video file."""
    require_tool("ffprobe")
    proc = run(["ffprobe", "-v", "error", "-print_format", "json",
                "-show_streams", "-show_format", str(path)], f"Reading {path.name}")
    info = json.loads(proc.stdout)
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    if video is None:
        raise ClipperError(f"{path} has no video stream.")
    duration = float(info.get("format", {}).get("duration") or video.get("duration") or 0)
    fps = 30.0
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = str(video.get(key, "0/0")).partition("/")
        try:
            if float(den or 1) and 1 <= float(num) / float(den or 1) <= 240:
                fps = float(num) / float(den or 1)
                break
        except ValueError:
            pass
    return {
        "width": int(video["width"]),
        "height": int(video["height"]),
        "fps": fps,
        "duration": duration,
        "has_audio": any(s.get("codec_type") == "audio" for s in info["streams"]),
    }


# ---------------------------------------------------------------- jobs

def job_dir(job_id: str) -> Path:
    d = JOBS_DIR / job_id
    if not d.is_dir():
        existing = sorted(p.name for p in JOBS_DIR.glob("*") if p.is_dir()) if JOBS_DIR.is_dir() else []
        hint = ("Existing jobs: " + ", ".join(existing[-10:])) if existing else "No jobs yet - run 'fetch' first."
        raise ClipperError(f"Job '{job_id}' not found in {JOBS_DIR}.\n{hint}")
    return d


def load_job_meta(d: Path) -> dict:
    meta_path = d / "job.json"
    if meta_path.exists():
        return json.loads(meta_path.read_text(encoding="utf-8"))
    return {"offset": 0.0}
