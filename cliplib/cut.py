"""Step 3: cut each moment into a 1080x1920 clip with hook text and word-by-word captions."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .captions import build_ass, missing_caption_words
from .layouts import clip_graph
from .timeline import Timeline, trim_silence
from .util import ClipperError, fmt_ts, load_job_meta, parse_ts, probe, require_tool, run, slugify

MOMENTS_EXAMPLE = """[
  {"start": "00:12:31", "end": "00:12:58", "hook": "kai was NOT ready for this", "title": "..."},
  {"segments": [["00:27:03", "00:27:16"], ["00:28:38", "00:29:00"]], "hook": "...", "title": "..."}
]"""


def _segments(m: dict, i: int) -> list[tuple[float, float]]:
    """A moment's segments in VOD seconds: "segments" (jump cuts) or the classic "start"/"end"."""
    if "segments" in m:
        raw = m["segments"]
        if not isinstance(raw, list) or not raw:
            raise ClipperError(f"Moment #{i}: \"segments\" must be a list like "
                               '[["00:27:03", "00:27:16"], ["00:28:38", "00:29:00"]].')
        segs = []
        for k, seg in enumerate(raw, 1):
            if isinstance(seg, dict) and "start" in seg and "end" in seg:
                a, b = seg["start"], seg["end"]
            elif isinstance(seg, (list, tuple)) and len(seg) == 2:
                a, b = seg
            else:
                raise ClipperError(f"Moment #{i}, segment {k}: use [\"start\", \"end\"], e.g. "
                                   f'["00:27:03", "00:27:16"]. Got: {seg!r}')
            s = parse_ts(a, f"start of moment #{i} segment {k}")
            e = parse_ts(b, f"end of moment #{i} segment {k}")
            if e <= s:
                raise ClipperError(f"Moment #{i}, segment {k}: end {b} is not after start {a}.")
            segs.append((s, e))
        ordered = sorted(segs)
        for (s1, e1), (s2, e2) in zip(ordered, ordered[1:]):
            if s2 < e1:
                raise ClipperError(f"Moment #{i}: segments {fmt_ts(s1)}-{fmt_ts(e1)} and "
                                   f"{fmt_ts(s2)}-{fmt_ts(e2)} overlap.")
        return segs
    if "start" not in m or "end" not in m:
        raise ClipperError(f"Moment #{i} needs \"start\" and \"end\" (or \"segments\"). Got: {m!r}")
    start = parse_ts(m["start"], f"start of moment #{i}")
    end = parse_ts(m["end"], f"end of moment #{i}")
    if end <= start:
        raise ClipperError(f"Moment #{i}: end {m['end']} is not after start {m['start']}.")
    return [(start, end)]


def describe_segments(segments: list[tuple[float, float]]) -> str:
    return " + ".join(f"{fmt_ts(s)}-{fmt_ts(e)}" for s, e in segments)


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
        if not isinstance(m, dict):
            raise ClipperError(f"Moment #{i} in {path} must be an object like {{\"start\": ..., \"end\": ...}}. "
                               f"Got: {m!r}")
        segs = _segments(m, i)
        hook = str(m.get("hook") or "").strip()
        title = str(m.get("title") or hook or f"clip {i}").strip()
        moments.append({"index": i, "segments": segs, "start": min(s for s, _ in segs),
                        "end": max(e for _, e in segs), "hook": hook, "title": title})
    return moments


def render_clip(video: Path, out: Path, work: Path, preset: dict, src: dict,
                parts: list[tuple[float, float]], hook: str, words: list[dict], font: str,
                flash_at: list[float] | None = None) -> None:
    """Render one clip. `parts` = [(start in video.mp4, duration)], joined with hard cuts;
    `words` are in clip time; `flash_at` = clip times of cuts that get a 2-frame white flash."""
    duration = sum(d for _, d in parts)
    ass_name = out.stem + ".ass"
    ass = build_ass(hook, words, duration, font)
    (work / ass_name).write_text(ass, encoding="utf-8")
    missing = missing_caption_words(words, ass)
    if missing:  # never expected; tell the user rather than silently losing words
        print(f"    ! {len(missing)} word(s) from words.json are not in the captions: {' '.join(missing[:20])}")
    graph = clip_graph(preset, src["width"], src["height"], len(parts), ass_name, src["has_audio"],
                       flash_at, src.get("fps", 30.0))
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    for start, dur in parts:   # one input per segment, each seeked exactly
        cmd += ["-ss", f"{start:.4f}", "-t", f"{dur:.4f}", "-i", str(video.resolve())]
    cmd += ["-filter_complex", graph, "-map", "[v]"] + (["-map", "[a]"] if src["has_audio"] else [])
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
            "-movflags", "+faststart", str(out.resolve())]
    # The .ass is referenced by a plain relative name (ffmpeg runs inside `work`), which avoids
    # escaping trouble with Windows drive letters like C:\ in the subtitles filter.
    run(cmd, f"Rendering {out.name}", cwd=work)


def cmd_cut(job: Path, preset: dict, only: int | None = None, font: str = "Arial Black",
            flash: bool = False, silence: bool = False) -> list[Path]:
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
    fps = src.get("fps", 30.0)
    vod_end = offset + src["duration"]

    clips_dir = job / "clips"
    work = clips_dir / "work"
    work.mkdir(parents=True, exist_ok=True)

    selected = [m for m in moments if only is None or m["index"] == only]
    if not selected:
        raise ClipperError(f"There is no moment #{only} (moments.json has {len(moments)}).")

    print(f"Layout: {preset.get('name', preset['layout'])} ({preset['layout']}), "
          f"source {src['width']}x{src['height']}, {len(selected)} clip(s)"
          + (", trimming silences" if silence else "") + (", flash at cuts" if flash else ""))
    outputs: list[tuple[dict, Path]] = []
    for m in selected:
        segs = []
        for s, e in m["segments"]:
            if s < offset - 0.5 or s >= vod_end:
                raise ClipperError(
                    f"Moment #{m['index']} has a part starting at {fmt_ts(s)}, outside the downloaded "
                    f"video ({fmt_ts(offset)} - {fmt_ts(vod_end)}). Use the times from transcript.txt."
                )
            if e > vod_end:
                print(f"  ! moment #{m['index']} goes past the end of the video; trimming to {fmt_ts(vod_end)}")
                e = vod_end
            segs.append((max(s, offset), e))

        source_words, source_name = all_words, "words.json"
        edited = job / "captions" / f"{m['index']:02d}.txt"
        if edited.exists():
            from .review import read_caption_file   # (late import: review imports this module)
            source_words = read_caption_file(edited, m, all_words)
            source_name = f"captions/{edited.name} (edited)"

        before = sum(e - s for s, e in segs)
        if silence:
            segs = trim_silence(segs, source_words)
        # Whole frames per segment, so the caption timeline matches the joined video exactly.
        segs = [(s, s + max(1, round((e - s) * fps)) / fps) for s, e in segs]
        tl = Timeline(segs)
        if tl.duration > 180:
            print(f"  ! moment #{m['index']} is {tl.duration:.0f}s long - Shorts/Reels max is 180s (60-90s is safer).")
        out = clips_dir / f"{m['index']:02d}_{slugify(m['title'] or m['hook'])}.mp4"
        jumps = f", {len(segs)} parts" if len(segs) > 1 else ""
        print(f"  [{m['index']:02d}] {describe_segments(m['segments'])} ({tl.duration:.1f}s{jumps}) -> {out.name}")
        if silence and before - tl.duration > 0.5:
            print(f"       trimmed {before - tl.duration:.1f}s of silence")
        words = tl.words(source_words)
        print(f"       {len(words)} words in captions, from {source_name}")
        render_clip(video, out, work, preset, src, [(s - offset, e - s) for s, e in segs],
                    m["hook"], words, font, tl.cuts if flash else None)
        outputs.append((m, out))

    captions = clips_dir / "captions.txt"
    with captions.open("w", encoding="utf-8") as f:
        for m, out in outputs:
            f.write(f"{out.name}\nHook:  {m['hook']}\nTitle: {m['title']}\n\n")
    print(f"\nDone. {len(outputs)} clip(s) in {clips_dir}\nHooks and titles: {captions}")
    return [o for _, o in outputs]
