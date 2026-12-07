"""Downloading VODs with yt-dlp: fast parallel downloads, local section cuts, progress and a stall check.

yt-dlp runs as a child process (python -m yt_dlp) so that a stalled download can be killed and
retried. Sections are fetched like this (the "fast" method, the default):

  * VOD longer than PARTIAL_MIN_DURATION and served as plain HLS (Twitch, Kick): only the
    playlist segments that cover the section are downloaded, 8 at a time.
  * otherwise: the whole VOD is downloaded with yt-dlp's native downloader (8 parallel fragments).

Then the section is cut locally with FFmpeg stream copy (no re-encode). A stream copy has to start
on a keyframe, so the cut starts on the last keyframe at or before --start (at most a few seconds
early) and that exact VOD time is returned, so transcript/moment timestamps stay exact VOD times.

The "legacy" method is yt-dlp's --download-sections (FFmpeg pulls the stream over one connection).
"""
from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path
from urllib.parse import urljoin

from .util import ClipperError, fmt_ts, probe, run

FORMAT = "bv*+ba/b"
# Best stream up to 720p; at the same resolution prefer <=30 fps (60 fps only if that's all there is);
# then H.264 + AAC in MP4, which plays everywhere and is quick to decode.
FORMAT_SORT = "res:720,fps:30,vcodec:h264,acodec:aac,ext:mp4:m4a"
CONNECTIONS = 8
STALL_SECONDS = 60            # no new bytes for this long -> kill and retry
ATTEMPTS = 3                  # download attempts with the fast method (each resumes the last)
PARTIAL_MIN_DURATION = 3 * 3600   # only fetch the section's segments for VODs longer than this
MARGIN_BEFORE = 12.0          # extra seconds fetched before --start, so a keyframe is included
MARGIN_AFTER = 2.0
PROGRESS_TAG = "CLIPPERPROG"
TEMP_SUFFIXES = (".part", ".ytdl", ".temp", ".m3u8")


class Stalled(ClipperError):
    """The download made no progress for STALL_SECONDS."""


class Incomplete(ClipperError):
    """yt-dlp finished, but the file is shorter than the VOD/section it should contain."""


# ---------------------------------------------------------------- yt-dlp child process

def ytdlp_base() -> list[str]:
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        raise ClipperError("yt-dlp is not installed. Run:  pip install -r requirements.txt")
    return [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist"]


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _num(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _dir_size(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill yt-dlp and anything it started (FFmpeg)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def spawn(cmd: list[str]) -> subprocess.Popen:
    """Start a child process in its own process group (so it and its FFmpeg can be killed)."""
    kwargs = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
              else {"start_new_session": True})
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", bufsize=1, **kwargs)


def format_progress(done: float, total: float | None, speed: float | None, eta: float | None) -> str:
    size = _human(done) + (f" / ~{_human(total)}" if total else "")
    rate = f"{_human(speed)}/s" if speed else "--"
    left = fmt_ts(eta) if eta is not None else (fmt_ts((total - done) / speed) if total and speed else "--:--:--")
    return f"  {size}   {rate}   ETA {left}"


def run_ytdlp(args: list[str], watch_dir: Path, label: str) -> None:
    """Run yt-dlp with a one-line progress display. Raises Stalled if nothing moves for
    STALL_SECONDS (counting both yt-dlp's byte counter and file growth in watch_dir)."""
    cmd = ytdlp_base() + [
        "--newline", "--progress-template",
        f"download:{PROGRESS_TAG} %(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
        f"%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s",
        "--socket-timeout", "30", "--retries", "10", "--fragment-retries", "10", "--continue",
    ] + args
    print(label)
    proc = spawn(cmd)
    lines: queue.Queue = queue.Queue()

    def reader():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    tail: deque[str] = deque(maxlen=20)
    last_change = time.monotonic()
    last_bytes = None
    last_size = _dir_size(watch_dir)
    shown = False
    finished = False
    last_draw = 0.0
    try:
        while not finished:
            try:
                line = lines.get(timeout=1)
            except queue.Empty:
                line = ""
            while line is not None and line != "":
                line = line.rstrip()
                if line.startswith(PROGRESS_TAG):
                    done, total, estimate, speed, eta = (
                        _num(x) for x in (line[len(PROGRESS_TAG):].strip().split("|") + [""] * 5)[:5])
                    if done is not None and done != last_bytes:
                        last_bytes, last_change = done, time.monotonic()
                        if last_change - last_draw >= 0.5 or (total and done >= total):
                            last_draw = last_change  # redraw at most twice a second
                            sys.stdout.write("\r" + format_progress(done, total or estimate, speed, eta).ljust(60))
                            sys.stdout.flush()
                            shown = True
                elif line.strip():
                    tail.append(line)
                    if line.startswith(("ERROR", "WARNING", "[info]")) and "frame=" not in line:
                        if shown:
                            sys.stdout.write("\n")
                            shown = False
                        print("  " + line)
                try:
                    line = lines.get_nowait()
                except queue.Empty:
                    line = ""
            if line is None:
                finished = True
                break
            size = _dir_size(watch_dir)
            if size != last_size:
                last_size, last_change = size, time.monotonic()
            if time.monotonic() - last_change > STALL_SECONDS:
                _kill_tree(proc)
                if shown:
                    sys.stdout.write("\n")
                raise Stalled(f"No download progress for {STALL_SECONDS} s - stopped it.")
        proc.wait()
    except KeyboardInterrupt:
        _kill_tree(proc)
        raise
    if shown:
        sys.stdout.write("\n")
    if proc.returncode != 0:
        raise ClipperError("yt-dlp failed:\n" + "\n".join(tail) +
                           "\nCheck the URL, and try updating yt-dlp:  pip install -U yt-dlp")


def _clear(folder: Path, stem: str) -> None:
    for p in folder.glob(stem + ".*"):
        if p.is_file() and p.suffix != ".m3u8":
            p.unlink()


def download_checked(args: list[str], folder: Path, stem: str, label: str,
                     expected: float | None) -> Path:
    """Run a yt-dlp download into folder/stem.*, check the result is complete, and retry from
    scratch (up to ATTEMPTS times) if it stalls or comes out short.

    Retries start over instead of resuming: after a kill, yt-dlp's resume of a parallel
    fragment download can silently skip the fragments that were in flight."""
    for attempt in range(1, ATTEMPTS + 1):
        _clear(folder, stem)
        try:
            run_ytdlp(args + ["--abort-on-unavailable-fragments", "-o", str(folder / f"{stem}.%(ext)s")],
                      folder, label)
            out = finished_file(folder, stem)
            if expected:
                got = probe(out)["duration"]
                if got < expected - max(2.0, 0.01 * expected):
                    raise Incomplete(f"The download is incomplete ({fmt_ts(got)} of {fmt_ts(expected)}).")
            return out
        except (Stalled, Incomplete) as e:
            if attempt == ATTEMPTS:
                raise ClipperError(f"Download failed: {e} Gave up after {ATTEMPTS} attempts. "
                                   "Check your connection and run the same command again.")
            print(f"  ! {e} Retrying ({attempt + 1}/{ATTEMPTS})...")
    raise AssertionError("unreachable")


# ---------------------------------------------------------------- info + files

def source_args(url: str) -> list[str]:
    """yt-dlp arguments naming the source: a URL, or a saved yt-dlp .info.json file."""
    if url.lower().endswith(".json") and Path(url).is_file():
        return ["--load-info-json", url]
    return [url]


def is_youtube(info: dict) -> bool:
    return str(info.get("extractor_key") or info.get("extractor") or "").lower().startswith("youtube")


def get_info(url: str) -> dict:
    """Metadata for the format yt-dlp would pick (no download)."""
    cmd = ytdlp_base() + ["-J", "-f", FORMAT, "-S", FORMAT_SORT] + source_args(url)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=180)
    except subprocess.TimeoutExpired:
        raise ClipperError("yt-dlp took over 3 minutes to read the VOD info. Check your connection.")
    if proc.returncode != 0:
        err = "\n".join(proc.stderr.strip().splitlines()[-8:])
        raise ClipperError(f"Could not read the VOD:\n{err}\n"
                           "Check the URL, and try updating yt-dlp:  pip install -U yt-dlp")
    return json.loads(proc.stdout)


def describe_format(info: dict) -> str:
    h, fps = info.get("height"), info.get("fps")
    text = f"{h}p" if h else info.get("format_id", "?")
    if fps:
        text += f"{round(fps)}"
    return f"{text} (format {info.get('format_id')})"


def finished_file(folder: Path, stem: str) -> Path:
    files = [p for p in folder.glob(stem + ".*")
             if p.is_file() and not p.name.endswith(TEMP_SUFFIXES) and ".part" not in p.name]
    if not files:
        raise ClipperError(f"yt-dlp finished but no {stem}.* file is in {folder}.")
    return max(files, key=lambda p: p.stat().st_size)


def download_whole(url: str, folder: Path, info: dict, connections: int) -> Path:
    return download_checked(["-f", info["format_id"], "-N", str(connections),
                             "--merge-output-format", "mp4"] + source_args(url),
                            folder, "source",
                            f"Downloading the whole VOD ({connections} parallel connections)...",
                            info.get("duration"))


# ---------------------------------------------------------------- partial HLS

def read_hls(url: str, headers: dict | None = None) -> dict | None:
    """Parse an HLS media playlist into segments. Returns None if it can't be split safely."""
    req = urllib.request.Request(url, headers={k: v for k, v in (headers or {}).items()
                                               if k.lower() in ("user-agent", "referer", "origin", "cookie")})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception as e:
        print(f"  (could not read the stream playlist: {e})")
        return None
    if "#EXTM3U" not in text or "#EXT-X-STREAM-INF" in text:
        return None
    segments, t, dur, map_uri = [], 0.0, None, None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF:"):
            dur = float(line[8:].split(",")[0])
        elif line.startswith("#EXT-X-KEY") and "METHOD=NONE" not in line:
            return None  # encrypted
        elif line.startswith(("#EXT-X-BYTERANGE", "#EXT-X-DISCONTINUITY")):
            return None
        elif line.startswith("#EXT-X-MAP"):
            m = re.search(r'URI="([^"]+)"', line)
            if not m or "BYTERANGE" in line:
                return None
            map_uri = urljoin(url, m.group(1))
        elif line and not line.startswith("#"):
            if dur is None:
                return None
            segments.append({"start": t, "duration": dur, "uri": urljoin(url, line)})
            t += dur
            dur = None
    if not segments:
        return None
    return {"segments": segments, "map": map_uri, "duration": t}


def section_playlist(hls: dict, start: float, end: float | None) -> tuple[str, float, list]:
    """Playlist text with only the segments covering [start-margin, end+margin].
    Returns (text, VOD time of its first segment, the chosen segments)."""
    lo = max(0.0, start - MARGIN_BEFORE)
    hi = (end + MARGIN_AFTER) if end is not None else math.inf
    chosen = [s for s in hls["segments"] if s["start"] + s["duration"] > lo and s["start"] < hi]
    if not chosen:
        raise ClipperError(f"--start {fmt_ts(start)} is past the end of the VOD ({fmt_ts(hls['duration'])}).")
    out = ["#EXTM3U", "#EXT-X-VERSION:7" if hls["map"] else "#EXT-X-VERSION:3",
           f"#EXT-X-TARGETDURATION:{math.ceil(max(s['duration'] for s in chosen))}",
           "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"]
    if hls["map"]:
        out.append(f'#EXT-X-MAP:URI="{hls["map"]}"')
    for s in chosen:
        out += [f"#EXTINF:{s['duration']:.6f},", s["uri"]]
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n", chosen[0]["start"], chosen


def download_partial(hls: dict, start: float, end: float | None, folder: Path, connections: int) -> tuple[Path, float]:
    text, first, chosen = section_playlist(hls, start, end)
    playlist = folder / "section.m3u8"
    playlist.write_text(text, encoding="utf-8")
    out = download_checked(["--enable-file-urls", "-N", str(connections), playlist.resolve().as_uri()],
                           folder, "section",
                           f"Downloading only the {len(chosen)} stream segments that cover the section "
                           f"({connections} parallel connections)...",
                           sum(s["duration"] for s in chosen))
    return out, first


# ---------------------------------------------------------------- local cut (stream copy)

def _start_times(src: Path) -> tuple[float, float]:
    """(container start time, video stream start time). Downloads remuxed from HLS often have the
    video starting a little after the audio (e.g. 0.023 s); the first video frame is VOD time 0."""
    proc = run(["ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of", "json",
                str(src)], f"Reading {src.name}")
    fmt = _num(str(json.loads(proc.stdout).get("format", {}).get("start_time", 0))) or 0.0
    proc = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=start_time",
                "-of", "json", str(src)], f"Reading {src.name}")
    streams = json.loads(proc.stdout).get("streams") or [{}]
    video = _num(str(streams[0].get("start_time", fmt)))
    return fmt, fmt if video is None else video


def keyframe_before(src: Path, t: float) -> tuple[float, float]:
    """Last video keyframe at or before t seconds into the video. Returns
    (its time measured from the first video frame, the -ss position that lands on it)."""
    fmt_start, video_start = _start_times(src)
    target = video_start + t
    proc = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                "-show_entries", "frame=pts_time", "-of", "csv=p=0",
                "-read_intervals", f"{max(0.0, target - 20):.3f}%{target + 0.05:.3f}", str(src)],
               f"Finding keyframes in {src.name}")
    best = None
    for line in proc.stdout.splitlines():
        v = _num(line.strip().strip(",").split(",")[0]) if line.strip() else None
        if v is not None and v <= target + 0.001 and (best is None or v > best):
            best = v
    if best is None:
        best = video_start
    return best - video_start, best - fmt_start


def cut_copy(src: Path, out: Path, src_vod_start: float, start: float, end: float | None) -> float:
    """Copy [start, end] (VOD times) out of src without re-encoding. src's first video frame is at
    VOD time src_vod_start. Returns the exact VOD time where `out` begins (a keyframe <= start)."""
    k, seek = keyframe_before(src, max(0.0, start - src_vod_start))
    vod_k = src_vod_start + k
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{seek + 0.001:.3f}", "-i", str(src)]
    if end is not None:
        cmd += ["-t", f"{end - vod_k - 0.001:.3f}"]
    cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
            "-movflags", "+faststart", str(out)]
    run(cmd, f"Cutting the section out of {src.name}")
    return round(vod_k, 3)


def to_mp4(src: Path, out: Path) -> None:
    if src.suffix.lower() == ".mp4":
        shutil.move(str(src), str(out))
    else:
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-map", "0:v:0",
             "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(out)], f"Remuxing {src.name}")


# ---------------------------------------------------------------- the two methods

def fetch_fast(url: str, job: Path, start: float | None, end: float | None,
               connections: int = CONNECTIONS, keep_source: bool = False,
               full_download: bool = False) -> tuple[str, float]:
    """Download (part of) a VOD into job/video.mp4. Returns (title, VOD time of video.mp4's first frame)."""
    print("Reading VOD info...")
    info = get_info(url)
    title = info.get("title") or url
    duration = info.get("duration")
    print(f"  {title}\n  {describe_format(info)}" + (f", {fmt_ts(duration)} long" if duration else ""))
    if start is not None and duration and start >= duration:
        raise ClipperError(f"--start {fmt_ts(start)} is past the end of the VOD ({fmt_ts(duration)}).")

    work = job / "download"
    work.mkdir(parents=True, exist_ok=True)
    out = job / "video.mp4"
    section = start is not None or end is not None

    if not section:
        to_mp4(download_whole(url, work, info, connections), out)
        shutil.rmtree(work, ignore_errors=True)
        return title, 0.0

    start = start or 0.0
    if is_youtube(info) and not full_download:
        # YouTube: download the section as parallel pieces and join them (no whole-VOD download).
        from . import sections
        stop = end if end is not None else duration
        if stop is not None:
            offset = sections.fetch_youtube_section(info, start, stop, work, out, connections)
            shutil.rmtree(work, ignore_errors=True)
            return title, offset
        print("  (VOD length unknown - downloading the whole VOD, then cutting)")
    hls = None
    single_hls = not info.get("requested_formats") and str(info.get("protocol", "")).startswith("m3u8")
    if single_hls and not full_download and (duration is None or duration > PARTIAL_MIN_DURATION):
        hls = read_hls(info["url"], info.get("http_headers"))
        if hls and hls["duration"] <= PARTIAL_MIN_DURATION:
            hls = None
    if hls:
        src, src_start = download_partial(hls, start, end, work, connections)
    else:
        if duration and duration > PARTIAL_MIN_DURATION:
            print("  (this site's stream can't be fetched in pieces - downloading the whole VOD, then cutting)")
        src, src_start = download_whole(url, work, info, connections), 0.0

    actual = cut_copy(src, out, src_start, start, end)
    if actual < start - 0.01:
        print(f"  Section starts at {fmt_ts(actual, ms=True)} (nearest keyframe before {fmt_ts(start)}).")
    if keep_source and src_start == 0.0:
        kept = job / ("full_vod" + src.suffix)
        shutil.move(str(src), str(kept))
        print(f"  Kept the full download: {kept}")
    shutil.rmtree(work, ignore_errors=True)
    return title, actual


def fetch_legacy(url: str, job: Path, start: float | None, end: float | None) -> tuple[str, float]:
    """Old method: yt-dlp --download-sections (FFmpeg reads the stream over one connection)."""
    info = get_info(url)
    title = info.get("title") or url
    run_ytdlp(["-f", info["format_id"], "--merge-output-format", "mp4",
               "--download-sections", f"*{start or 0:.3f}-{end if end is not None else 'inf'}",
               "-o", str(job / "video.%(ext)s")] + source_args(url),
              job, "Downloading the section with yt-dlp --download-sections (legacy method)...")
    found = finished_file(job, "video")
    if found.name != "video.mp4":
        to_mp4(found, job / "video.mp4")
    return title, start or 0.0
