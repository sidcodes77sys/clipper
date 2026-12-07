"""Step 1: download a VOD (or a section of it) and transcribe it word by word."""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sys
from pathlib import Path

from . import download
from .util import JOBS_DIR, ClipperError, fmt_ts, probe, require_tool, run, slugify

CHUNK_SECONDS = 10.0

# Voice-activity filter: skips silence so Whisper doesn't hallucinate, but the default settings
# also cut quiet or music-covered speech. These are gentler: lower threshold, only cut pauses of
# 1 s+, and keep 0.4 s of padding around speech. --no-vad turns the filter off.
VAD_PARAMETERS = {"threshold": 0.2, "min_silence_duration_ms": 1000, "speech_pad_ms": 400}


# ---------------------------------------------------------------- download

def copy_local(src: Path, dest: Path, start: float | None, end: float | None) -> tuple[str, float]:
    """Use a video file that is already on disk (optionally just a section of it, cut without
    re-encoding). Returns (title, time in `src` where video.mp4 begins)."""
    out = dest / "video.mp4"
    if start is None and end is None:
        if src.suffix.lower() == ".mp4":
            shutil.copyfile(src, out)
        else:
            run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-map", "0:v:0",
                 "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(out)], f"Copying {src.name}")
        return src.stem, 0.0
    length = probe(src)["duration"]
    if start is not None and start >= length:
        raise ClipperError(f"--start {fmt_ts(start)} is past the end of {src.name} ({fmt_ts(length)}).")
    return src.stem, download.cut_copy(src, out, 0.0, start or 0.0, end)


# ---------------------------------------------------------------- transcription

MODEL_SIZES = {"tiny": "75 MB", "base": "145 MB", "small": "480 MB", "medium": "1.5 GB",
               "large-v3-turbo": "1.6 GB", "turbo": "1.6 GB", "large-v3": "3 GB", "large-v2": "3 GB"}


def check_model_name(model_name: str) -> None:
    """Catch typos before downloading anything. Hugging Face ids (org/name) and local folders pass."""
    if "/" in model_name or "\\" in model_name or Path(model_name).is_dir():
        return
    try:
        from faster_whisper.utils import available_models
    except ImportError:
        return
    names = available_models()
    if model_name not in names:
        raise ClipperError(f"Unknown Whisper model '{model_name}'. Good choices: small, medium, "
                           f"large-v3-turbo. All names: {', '.join(names)}.\n"
                           "large-v3-turbo needs faster-whisper 1.1 or newer:  pip install -U faster-whisper")


def transcription_options(language: str | None = None, vad: bool = True) -> dict:
    opts = {
        "word_timestamps": True,
        "language": language,
        "beam_size": 5,
        # Don't feed the previous text back in: with music/game audio behind the voice that makes
        # Whisper skip stretches of speech or repeat itself.
        "condition_on_previous_text": False,
        "vad_filter": vad,
    }
    if vad:
        opts["vad_parameters"] = dict(VAD_PARAMETERS)
    return opts


def transcribe(video: Path, model_name: str = "small", language: str | None = None,
               vad: bool = True) -> list[dict]:
    """Return [{'word', 'start', 'end'}, ...] in seconds relative to the start of `video`."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise ClipperError("faster-whisper is not installed. Run:  pip install -r requirements.txt")

    check_model_name(model_name)
    size = MODEL_SIZES.get(model_name.removesuffix(".en"))
    print(f"Loading Whisper model '{model_name}' (CPU, int8). "
          + (f"First run downloads it (~{size})..." if size else "First run downloads it..."))
    try:
        model = WhisperModel(model_name, device="cpu", compute_type="int8")
    except Exception as e:  # network/hub errors come in many types
        raise ClipperError(
            f"Could not load Whisper model '{model_name}': {e}\n"
            "The first run needs internet to download it from huggingface.co."
        )
    segments, info = model.transcribe(str(video), **transcription_options(language, vad))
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
              model: str, language: str | None, method: str = "fast",
              connections: int = download.CONNECTIONS, keep_source: bool = False,
              vad: bool = True, full_download: bool = False) -> Path:
    require_tool("ffmpeg")
    require_tool("ffprobe")
    if start is not None and end is not None and end <= start:
        raise ClipperError(f"--end ({fmt_ts(end)}) must be after --start ({fmt_ts(start)}).")

    local = Path(source)
    is_local = local.is_file() and not source.lower().endswith(".json")   # .info.json -> yt-dlp
    if (not is_local and not source.lower().startswith(("http://", "https://"))
            and not (local.is_file() and source.lower().endswith(".json"))):
        raise ClipperError(f"'{source}' is not a URL (http/https) or an existing video file.")

    job_id = job or new_job_id(local.stem if is_local else "vod")
    d = JOBS_DIR / job_id
    d.mkdir(parents=True, exist_ok=True)
    print(f"Job: {job_id}\nFolder: {d}")

    section = start is not None or end is not None
    if (d / "video.mp4").exists() and (d / "job.json").exists():
        # Re-running fetch on an existing job only redoes the transcription.
        print("video.mp4 already downloaded for this job - skipping download.")
        old = json.loads((d / "job.json").read_text(encoding="utf-8"))
        title, offset = old.get("title", source), float(old.get("offset", 0.0))
    elif is_local:
        print(f"Using local file {local}" + (" (cutting the section without re-encoding)" if section else ""))
        title, offset = copy_local(local, d, start, end)
    elif method == "legacy" and section:
        try:
            title, offset = download.fetch_legacy(source, d, start, end)
        except download.Stalled as e:
            print(f"  ! Legacy section download stalled ({e}) Switching to the fast method...")
            for p in d.glob("video.*"):
                p.unlink()
            title, offset = download.fetch_fast(source, d, start, end, connections, keep_source,
                                                full_download)
    else:
        title, offset = download.fetch_fast(source, d, start, end, connections, keep_source,
                                            full_download)
    if section and offset != (start or 0.0):
        print(f"Video starts at VOD time {fmt_ts(offset, ms=True)} "
              "(the frame at/just before --start; all times stay VOD times).")

    info = probe(d / "video.mp4")
    meta = {"job_id": job_id, "source": source, "title": title, "offset": offset,
            "width": info["width"], "height": info["height"], "duration": info["duration"]}
    (d / "job.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Video saved: {info['width']}x{info['height']}, {fmt_ts(info['duration'])} long.")

    try:
        print("Voice filter (VAD): " + ("on, gentle settings" if vad else "OFF (--no-vad)"))
        words = transcribe(d / "video.mp4", model, language, vad) if info["has_audio"] else []
    except ClipperError as e:
        raise ClipperError(f"{e}\nThe video is saved. To retry only the transcription, run:\n"
                           f'  python clipper.py fetch "{source}" --job {job_id}')
    # Store VOD time (what you see on Twitch/YouTube), so transcript, moments and words all agree.
    for w in words:
        w["start"] = round(w["start"] + offset, 3)
        w["end"] = round(w["end"] + offset, 3)
    meta["transcription"] = {"model": model, "language": language, "vad": vad, "words": len(words)}
    (d / "job.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    (d / "words.json").write_text(json.dumps(words, indent=1, ensure_ascii=False), encoding="utf-8")
    lines = transcript_lines(words)
    (d / "transcript.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\nDone. {len(words)} words, {len(lines)} transcript lines.")
    print(f"  {d / 'transcript.txt'}")
    print("Next: paste transcript.txt into Claude, save its answer as "
          f"{d / 'moments.json'}, then run:\n  python clipper.py cut {job_id} --layout full")
    return d
