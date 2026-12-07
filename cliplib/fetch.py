"""Step 1: download a VOD (or a section of it) and transcribe it word by word."""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sys
from pathlib import Path

from .util import JOBS_DIR, ClipperError, fmt_ts, probe, require_tool, run, slugify

CHUNK_SECONDS = 10.0


# ---------------------------------------------------------------- download

def download(url: str, dest: Path, start: float | None, end: float | None) -> str:
    """Download `url` to dest/video.mp4 with yt-dlp (<=720p). Returns the video title."""
    try:
        import yt_dlp
        from yt_dlp.utils import download_range_func
    except ImportError:
        raise ClipperError("yt-dlp is not installed. Run:  pip install -r requirements.txt")

    opts = {
        "outtmpl": str(dest / "video.%(ext)s"),
        "format": "bv*+ba/b",
        # Prefer the best stream up to 720p, H.264 + AAC in MP4 (plays everywhere, fast to decode).
        "format_sort": ["res:720", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
        "merge_output_format": "mp4",
        "postprocessors": [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
        "noplaylist": True,
        "quiet": False,
        "no_warnings": False,
    }
    if start is not None or end is not None:
        opts["download_ranges"] = download_range_func(None, [(start or 0.0, end or float("inf"))])

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as e:
        raise ClipperError(
            f"Download failed: {e}\n"
            "Check the URL, and try updating yt-dlp:  pip install -U yt-dlp"
        )
    out = dest / "video.mp4"
    if not out.exists():
        others = [p.name for p in dest.glob("video.*")]
        raise ClipperError(f"yt-dlp finished but {out} is missing (found: {others or 'nothing'}).")
    return (info or {}).get("title") or url


def copy_local(src: Path, dest: Path, start: float | None, end: float | None) -> str:
    """Use a video file that is already on disk (optionally just a section of it)."""
    out = dest / "video.mp4"
    if start is None and end is None and src.suffix.lower() == ".mp4":
        shutil.copyfile(src, out)
    else:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        if start is not None:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", str(src)]
        if end is not None:
            cmd += ["-t", f"{end - (start or 0.0):.3f}"]
        cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "20", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out)]
        run(cmd, f"Copying {src.name}")
    return src.stem


# ---------------------------------------------------------------- transcription

def transcribe(video: Path, model_name: str = "small", language: str | None = None) -> list[dict]:
    """Return [{'word', 'start', 'end'}, ...] in seconds relative to the start of `video`."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise ClipperError("faster-whisper is not installed. Run:  pip install -r requirements.txt")

    print(f"Loading Whisper model '{model_name}' (CPU, int8). First run downloads it (~500 MB)...")
    try:
        model = WhisperModel(model_name, device="cpu", compute_type="int8")
    except Exception as e:  # network/hub errors come in many types
        raise ClipperError(
            f"Could not load Whisper model '{model_name}': {e}\n"
            "The first run needs internet to download it from huggingface.co."
        )
    segments, info = model.transcribe(
        str(video), word_timestamps=True, vad_filter=True, language=language, beam_size=5
    )
    total = getattr(info, "duration", 0) or 0
    print(f"Transcribing {fmt_ts(total)} of audio (language: {info.language}). This takes a while on CPU.")
    words: list[dict] = []
    for seg in segments:
        for w in seg.words or []:
            text = w.word.strip()
            if text:
                words.append({"word": text, "start": round(w.start, 3), "end": round(w.end, 3)})
        if total:
            sys.stdout.write(f"\r  {fmt_ts(seg.end)} / {fmt_ts(total)}  ({100 * seg.end / total:4.1f}%)")
            sys.stdout.flush()
    print()
    return words


def transcript_lines(words: list[dict], chunk: float = CHUNK_SECONDS) -> list[str]:
    """Group words into ~`chunk`-second lines: '[HH:MM:SS] text...'."""
    lines: list[str] = []
    cur: list[str] = []
    cur_start = 0.0
    for w in words:
        if cur and w["start"] - cur_start >= chunk:
            lines.append(f"[{fmt_ts(cur_start)}] {' '.join(cur)}")
            cur = []
        if not cur:
            cur_start = w["start"]
        cur.append(w["word"])
    if cur:
        lines.append(f"[{fmt_ts(cur_start)}] {' '.join(cur)}")
    return lines


# ---------------------------------------------------------------- command

def new_job_id(title: str) -> str:
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{stamp}_{slugify(title, 24)}"


def cmd_fetch(source: str, start: float | None, end: float | None, job: str | None,
              model: str, language: str | None) -> Path:
    require_tool("ffmpeg")
    require_tool("ffprobe")
    if start is not None and end is not None and end <= start:
        raise ClipperError(f"--end ({fmt_ts(end)}) must be after --start ({fmt_ts(start)}).")

    local = Path(source)
    is_local = local.is_file()
    if not is_local and not source.lower().startswith(("http://", "https://")):
        raise ClipperError(f"'{source}' is not a URL (http/https) or an existing video file.")

    job_id = job or new_job_id(local.stem if is_local else "vod")
    d = JOBS_DIR / job_id
    d.mkdir(parents=True, exist_ok=True)
    print(f"Job: {job_id}\nFolder: {d}")

    offset = start or 0.0
    if (d / "video.mp4").exists() and (d / "job.json").exists():
        # Re-running fetch on an existing job only redoes the transcription.
        print("video.mp4 already downloaded for this job - skipping download.")
        old = json.loads((d / "job.json").read_text(encoding="utf-8"))
        title, offset = old.get("title", source), float(old.get("offset", 0.0))
    elif is_local:
        print(f"Using local file {local}")
        title = copy_local(local, d, start, end)
    else:
        if start is not None or end is not None:
            what = f"section {fmt_ts(start or 0)}-{fmt_ts(end) if end else 'end'}"
        else:
            what = "full VOD"
        print(f"Downloading {what} with yt-dlp (<=720p)...")
        title = download(source, d, start, end)

    info = probe(d / "video.mp4")
    meta = {"job_id": job_id, "source": source, "title": title, "offset": offset,
            "width": info["width"], "height": info["height"], "duration": info["duration"]}
    (d / "job.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Video saved: {info['width']}x{info['height']}, {fmt_ts(info['duration'])} long.")

    try:
        words = transcribe(d / "video.mp4", model, language) if info["has_audio"] else []
    except ClipperError as e:
        raise ClipperError(f"{e}\nThe video is saved. To retry only the transcription, run:\n"
                           f'  python clipper.py fetch "{source}" --job {job_id}')
    # Store VOD time (what you see on Twitch/YouTube), so transcript, moments and words all agree.
    for w in words:
        w["start"] = round(w["start"] + offset, 3)
        w["end"] = round(w["end"] + offset, 3)
    (d / "words.json").write_text(json.dumps(words, indent=1, ensure_ascii=False), encoding="utf-8")
    lines = transcript_lines(words)
    (d / "transcript.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\nDone. {len(words)} words, {len(lines)} transcript lines.")
    print(f"  {d / 'transcript.txt'}")
    print("Next: paste transcript.txt into Claude, save its answer as "
          f"{d / 'moments.json'}, then run:\n  python clipper.py cut {job_id} --layout full")
    return d
