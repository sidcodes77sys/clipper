"""Step 3: cut each moment into a 1080x1920 clip with hook text and word-by-word captions."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .captions import build_ass, clip_words, missing_caption_words
from .layouts import filter_graph
from .util import ClipperError, fmt_ts, load_job_meta, parse_ts, probe, require_tool, run, slugify

MOMENTS_EXAMPLE = """[
  {"start": "00:12:31", "end": "00:12:58", "hook": "kai was NOT ready for this", "title": "..."}
]"""


def load_moments(path: Path) -> list[dict]:
    if not path.exists():
        raise ClipperError(
            f"moments.json not found: {path}\n"
            "Paste transcript.txt into Claude, then save its answer in that file, like:\n"
            + MOMENTS_EXAMPLE
        )
    raw = path.read_text(encoding="utf-8-sig").strip()
    # Tolerate a ```json ... ``` block copied straight out of the chat.
    fence = re.search(r"```(?:json)?\s*(.*?)```", raw, re.S)
    if fence:
        raw = fence.group(1).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ClipperError(f"{path} is not valid JSON (line {e.lineno}, column {e.colno}): {e.msg}\n"
                           "Expected format:\n" + MOMENTS_EXAMPLE)
    if isinstance(data, dict) and isinstance(data.get("moments"), list):
        data = data["moments"]
    if not isinstance(data, list) or not data:
        raise ClipperError(f"{path} must contain a non-empty JSON list of moments:\n" + MOMENTS_EXAMPLE)

    moments = []
    for i, m in enumerate(data, 1):
        if not isinstance(m, dict) or "start" not in m or "end" not in m:
            raise ClipperError(f"Moment #{i} in {path} needs \"start\" and \"end\". Got: {m!r}")
        start = parse_ts(m["start"], f"start of moment #{i}")
        end = parse_ts(m["end"], f"end of moment #{i}")
        if end <= start:
            raise ClipperError(f"Moment #{i}: end {m['end']} is not after start {m['start']}.")
        hook = str(m.get("hook") or "").strip()
        title = str(m.get("title") or hook or f"clip {i}").strip()
        moments.append({"index": i, "start": start, "end": end, "hook": hook, "title": title})
    return moments


def render_clip(video: Path, out: Path, work: Path, preset: dict, src: dict,
                start_in_file: float, duration: float, hook: str, words: list[dict], font: str) -> None:
    ass_name = out.stem + ".ass"
    ass = build_ass(hook, words, duration, font)
    (work / ass_name).write_text(ass, encoding="utf-8")
    missing = missing_caption_words(words, ass)
    if missing:  # never expected; tell the user rather than silently losing words
        print(f"    ! {len(missing)} word(s) from words.json are not in the captions: {' '.join(missing[:20])}")
    graph = filter_graph(preset, src["width"], src["height"], ass_name)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-ss", f"{start_in_file:.3f}", "-i", str(video.resolve()), "-t", f"{duration:.3f}",
           "-filter_complex", graph, "-map", "[v]", "-map", "0:a:0?",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
           "-movflags", "+faststart", str(out.resolve())]
    # The .ass is referenced by a plain relative name (ffmpeg runs inside `work`), which avoids
    # escaping trouble with Windows drive letters like C:\ in the subtitles filter.
    run(cmd, f"Rendering {out.name}", cwd=work)


def cmd_cut(job: Path, preset: dict, only: int | None = None, font: str = "Arial Black") -> list[Path]:
    require_tool("ffmpeg")
    video = job / "video.mp4"
    if not video.exists():
        raise ClipperError(f"{video} is missing. Run 'fetch' first.")
    moments = load_moments(job / "moments.json")
    words_path = job / "words.json"
    if not words_path.exists():
        raise ClipperError(f"{words_path} is missing. Run 'fetch' first.")
    all_words = json.loads(words_path.read_text(encoding="utf-8"))
    meta = load_job_meta(job)
    offset = float(meta.get("offset", 0.0))
    src = probe(video)
    vod_end = offset + src["duration"]

    clips_dir = job / "clips"
    work = clips_dir / "work"
    work.mkdir(parents=True, exist_ok=True)

    selected = [m for m in moments if only is None or m["index"] == only]
    if not selected:
        raise ClipperError(f"There is no moment #{only} (moments.json has {len(moments)}).")

    print(f"Layout: {preset.get('name', preset['layout'])} ({preset['layout']}), "
          f"source {src['width']}x{src['height']}, {len(selected)} clip(s)")
    outputs: list[tuple[dict, Path]] = []
    for m in selected:
        start, end = m["start"], m["end"]
        if start < offset - 0.5 or start >= vod_end:
            raise ClipperError(
                f"Moment #{m['index']} starts at {fmt_ts(start)}, outside the downloaded video "
                f"({fmt_ts(offset)} - {fmt_ts(vod_end)}). Use the times from transcript.txt."
            )
        if end > vod_end:
            print(f"  ! moment #{m['index']} ends after the video; trimming to {fmt_ts(vod_end)}")
            end = vod_end
        start = max(start, offset)
        duration = end - start
        if duration > 180:
            print(f"  ! moment #{m['index']} is {duration:.0f}s long - Shorts/Reels max is 180s (60-90s is safer).")
        out = clips_dir / f"{m['index']:02d}_{slugify(m['title'] or m['hook'])}.mp4"
        print(f"  [{m['index']:02d}] {fmt_ts(start)}-{fmt_ts(end)} ({duration:.1f}s) -> {out.name}")
        source_words, source_name = all_words, "words.json"
        edited = job / "captions" / f"{m['index']:02d}.txt"
        if edited.exists():
            from .review import read_caption_file   # (late import: review imports this module)
            source_words = read_caption_file(edited, m, all_words)
            source_name = f"captions/{edited.name} (edited)"
        words = clip_words(source_words, start, end)
        print(f"       {len(words)} words in captions, from {source_name}")
        render_clip(video, out, work, preset, src, start - offset, duration, m["hook"], words, font)
        outputs.append((m, out))

    captions = clips_dir / "captions.txt"
    with captions.open("w", encoding="utf-8") as f:
        for m, out in outputs:
            f.write(f"{out.name}\nHook:  {m['hook']}\nTitle: {m['title']}\n\n")
    print(f"\nDone. {len(outputs)} clip(s) in {clips_dir}\nHooks and titles: {captions}")
    return [o for _, o in outputs]
