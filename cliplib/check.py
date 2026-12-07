"""`check`: how well words.json covers each moment, to tell missed speech (Whisper) from
dropped captions (rendering)."""
from __future__ import annotations

import json
from pathlib import Path

from .captions import build_ass, missing_caption_words
from .cut import describe_segments, load_moments
from .timeline import Timeline
from .util import ClipperError, fmt_ts, load_job_meta

GAP_REPORT = 3.0


def find_gaps(words: list[dict], start: float, end: float, min_gap: float = GAP_REPORT) -> list[tuple[float, float]]:
    """Stretches of more than min_gap seconds inside [start, end] (VOD times) with no word."""
    gaps, cursor = [], start
    for w in sorted(words, key=lambda w: w["start"]):
        if w["start"] - cursor > min_gap:
            gaps.append((cursor, w["start"]))
        cursor = max(cursor, w["end"])
    if end - cursor > min_gap:
        gaps.append((cursor, end))
    return gaps


def check_moment(all_words: list[dict], m: dict) -> dict:
    """Words and gaps for a moment, part by part (VOD times), and whether captions would show
    every word (built exactly as cut builds them)."""
    segs = m.get("segments") or [(m["start"], m["end"])]
    tl = Timeline(segs)
    gaps = []
    for start, end in segs:
        inside = [w for w in all_words
                  if float(w["start"]) < end and max(float(w["end"]), float(w["start"])) >= start]
        gaps += find_gaps([{"start": max(start, float(w["start"])), "end": float(w["end"])} for w in inside],
                          start, end)
    rel = tl.words(all_words)
    missing = missing_caption_words(rel, build_ass(m["hook"], rel, tl.duration))
    return {"words": len(rel), "gaps": gaps, "missing_in_captions": missing, "length": tl.duration}


def cmd_check(job: Path) -> list[dict]:
    words_path = job / "words.json"
    if not words_path.exists():
        raise ClipperError(f"{words_path} is missing. Run 'fetch' first.")
    all_words = json.loads(words_path.read_text(encoding="utf-8"))
    moments = load_moments(job / "moments.json")
    meta = load_job_meta(job)
    tr = meta.get("transcription", {})
    offset = float(meta.get("offset", 0.0))
    duration = meta.get("duration")
    span = (f"{fmt_ts(offset)} - {fmt_ts(offset + duration)}" if duration else "unknown")
    print(f"Job {job.name}: {len(all_words)} words in words.json, video covers {span}")
    if tr:
        print(f"Transcribed with model '{tr.get('model')}', voice filter "
              f"{'on' if tr.get('vad', True) else 'off'}")
    print()

    results, any_gaps, any_missing = [], False, False
    for m in moments:
        r = check_moment(all_words, m)
        results.append(r)
        length = r["length"]
        rate = r["words"] / length if length else 0
        segs = m.get("segments") or [(m["start"], m["end"])]
        parts = f", {len(segs)} parts" if len(segs) > 1 else ""
        print(f"#{m['index']:02d} {describe_segments(segs)} ({length:.0f}s{parts})  {m['hook'][:50]}")
        print(f"     words: {r['words']} ({rate:.1f}/s) in words.json")
        edited = job / "captions" / f"{m['index']:02d}.txt"
        if edited.exists():
            from .review import read_caption_file
            n = len(Timeline(segs).words(read_caption_file(edited, m, all_words)))
            print(f"     edited captions: captions/{edited.name} ({n} words) - cut uses this file")
        if duration and any(a < offset - 0.5 or b > offset + duration + 0.5 for a, b in segs):
            print("     ! partly outside the downloaded video")
        if r["gaps"]:
            any_gaps = True
            for a, b in r["gaps"]:
                print(f"     gap {fmt_ts(a, ms=True)} - {fmt_ts(b, ms=True)}  ({b - a:.1f}s with no words)")
        else:
            print(f"     no gaps over {GAP_REPORT:.0f}s")
        if r["missing_in_captions"]:
            any_missing = True
            print(f"     ! {len(r['missing_in_captions'])} word(s) would be missing from the captions: "
                  + " ".join(r["missing_in_captions"][:15]))
        else:
            print("     captions: every word is included")
    print()
    if any_missing:
        print("Some words are dropped by the caption renderer - that's a bug, please report it.")
    if any_gaps:
        print("Gaps = Whisper found no words there. If the streamer talks during a gap, watch that part,\n"
              "then re-transcribe (the video is not downloaded again):\n"
              f"  python clipper.py fetch \"{meta.get('source', '<source>')}\" --job {job.name} --no-vad\n"
              f"  python clipper.py fetch \"{meta.get('source', '<source>')}\" --job {job.name} --model medium")
    elif not any_missing:
        print("All moments look fully transcribed.")
    return results
