"""Caption review: write one editable text file per moment, and read the edited files back.

captions/01.txt looks like this (VOD times, same clock as transcript.txt):

    # moment 01  00:12:31-00:12:58  kai was NOT ready for this
    [00:12:31.20] no
    [00:12:31.45] way
    [00:12:31.80] bro

Edit a word, delete lines (e.g. game dialogue), or add lines. A line without a timestamp is
spread evenly between the timed words around it; several words on one line share that line's
time span the same way.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .captions import clip_words
from .cut import describe_segments, load_moments
from .timeline import Timeline
from .util import ClipperError, parse_ts

LINE_RE = re.compile(r"^\[([^\]]*)\]\s*(.*)$")
HEADER_RE = re.compile(r"^#\s*moment\s+(\d+)\s")
SEG_RE = re.compile(r"(\d+:\d\d:\d\d(?:\.\d+)?)-(\d+:\d\d:\d\d(?:\.\d+)?)")
MAX_WORD = 1.0        # longest a word is held when the next word is far away
UNTIMED_STEP = 0.35   # spacing for untimed words after the last timed one


def ts_cs(seconds: float) -> str:
    """Seconds -> 'HH:MM:SS.ss'."""
    cs = int(round(max(0.0, seconds) * 100))
    s, cs = divmod(cs, 100)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}.{cs:02d}"


def captions_dir(job: Path) -> Path:
    return job / "captions"


def caption_file(job: Path, index: int) -> Path:
    return captions_dir(job) / f"{index:02d}.txt"


# ---------------------------------------------------------------- write

def segments_of(moment: dict) -> list[tuple[float, float]]:
    return moment.get("segments") or [(moment["start"], moment["end"])]


def _seg_text(segs) -> str:
    return " + ".join(f"{ts_cs(a)}-{ts_cs(b)}" for a, b in segs)


def write_caption_file(path: Path, moment: dict, all_words: list[dict]) -> int:
    segs = segments_of(moment)
    lines = [f"# moment {moment['index']:02d}  {_seg_text(segs)}  {moment['hook']}",
             "# Edit words, delete lines, or add lines like '[HH:MM:SS.ss] word'.",
             "# Lines without a timestamp are spread between the timed words around them.",
             "# Lines starting with # are ignored."]
    count, seen = 0, set()
    for k, (a, b) in enumerate(segs, 1):
        if len(segs) > 1:
            lines.append(f"# --- part {k}: {ts_cs(a)}-{ts_cs(b)}" + (" (after a jump cut)" if k > 1 else "") + " ---")
        for w in _inside(all_words, a, b):
            if id(w) in seen:
                continue
            seen.add(id(w))
            lines.append(f"[{ts_cs(float(w['start']))}] {w['word']}")
            count += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return count


def _inside(all_words: list[dict], start: float, end: float) -> list[dict]:
    """The words.json entries that clip_words would keep (same rule as cut)."""
    return [w for w in all_words if clip_words([w], start, end)]


def cmd_captions(job: Path, force: bool = False, only: int | None = None) -> list[Path]:
    words_path = job / "words.json"
    if not words_path.exists():
        raise ClipperError(f"{words_path} is missing. Run 'fetch' first.")
    all_words = json.loads(words_path.read_text(encoding="utf-8"))
    moments = [m for m in load_moments(job / "moments.json") if only is None or m["index"] == only]
    if not moments:
        raise ClipperError(f"There is no moment #{only} in moments.json.")
    out_dir = captions_dir(job)
    out_dir.mkdir(exist_ok=True)
    written, kept = [], []
    for m in moments:
        path = caption_file(job, m["index"])
        if path.exists() and not force:
            kept.append(path)
            continue
        n = write_caption_file(path, m, all_words)
        written.append(path)
        print(f"  {path.name}: {n} words  ({describe_segments(segments_of(m))})  {m['hook'][:50]}")
    if kept:
        print(f"Kept {len(kept)} existing file(s) you may have edited: "
              + ", ".join(p.name for p in kept) + "\n(use --force to overwrite them from words.json)")
    print(f"\nCaption files: {out_dir}\n"
          "Fix wrong words, delete lines you don't want captioned (e.g. game dialogue), then run 'cut'.\n"
          "cut uses captions/NN.txt when it exists, otherwise words.json.")
    return written


# ---------------------------------------------------------------- read

def read_caption_file(path: Path, moment: dict, original: list[dict] | None = None) -> list[dict]:
    """Parse an edited caption file into words with VOD start/end times."""
    segs = segments_of(moment)
    tl = Timeline(segs)
    entries: list[tuple[float | None, list[str], int]] = []   # (time or None, words, line number)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:   # saved as "ANSI" by an older Notepad
        text = path.read_text(encoding="cp1252", errors="replace")
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            hm = HEADER_RE.match(line)
            if hm:
                made = [(parse_ts(a), parse_ts(b)) for a, b in SEG_RE.findall(line.split("  ")[1] if "  " in line else line)]
                if made and (len(made) != len(segs) or any(abs(x - y) > 0.05 for p, q in zip(made, segs)
                                                           for x, y in zip(p, q))):
                    print(f"    ! {path.name} was made for {describe_segments(made)}, but moment "
                          f"#{moment['index']} is now {describe_segments(segs)}. Words outside the "
                          "moment are skipped; run 'captions --force' to remake it.")
            continue
        m = LINE_RE.match(line)
        if m:
            t = parse_ts(m.group(1), f"timestamp in {path.name} line {n}")
            words = m.group(2).split()
            if not words:
                continue   # a timestamp with no word: nothing to show
            entries.append((t, words, n))
        else:
            entries.append((None, line.split(), n))

    # Work in clip time (segments joined back to back), so words between two timed lines are
    # spread over what is actually shown, never into a part that is cut out.
    clip_anchor: dict[int, float] = {}
    last = None
    for idx, (t, _, n) in enumerate(entries):
        if t is None:
            continue
        c = tl.snap(t)
        if tl.to_clip(t) is None and min(abs(t - x) for seg in segs for x in seg) > 1.0:
            print(f"    ! {path.name} line {n}: {ts_cs(t)} is not inside the moment "
                  f"({describe_segments(segs)}); shown at the nearest part.")
        if last is not None and c < last - 2.0:
            raise ClipperError(f"{path.name} line {n}: {ts_cs(t)} comes before the line above it in "
                               "the clip. Keep the lines in time order.")
        last = c if last is None else max(last, c)
        clip_anchor[idx] = c

    # Flatten to tokens; anchor = first word of each timed line.
    tokens: list[dict] = []
    for idx, (t, words, _) in enumerate(entries):
        for i, w in enumerate(words):
            tokens.append({"word": w, "anchor": t if i == 0 else None,
                           "clip": clip_anchor.get(idx) if i == 0 else None})
    if not tokens:
        return []
    anchors = [i for i, tok in enumerate(tokens) if tok["anchor"] is not None]
    times: list[float] = [0.0] * len(tokens)       # clip time
    prev = None
    for i in anchors:   # monotonic (Whisper's timestamps can step back a little)
        times[i] = tokens[i]["clip"] if prev is None else max(prev, tokens[i]["clip"])
        prev = times[i]

    def spread(lo_idx, hi_idx, t_lo, t_hi):
        """Place tokens lo_idx..hi_idx-1 evenly in [t_lo, t_hi)."""
        count = hi_idx - lo_idx
        for k in range(count):
            times[lo_idx + k] = t_lo + k * (t_hi - t_lo) / count

    first = anchors[0] if anchors else len(tokens)
    if first > 0:   # untimed words before the first timed one (or no timestamps at all)
        t_hi = times[first] if anchors else tl.duration
        spread(0, first, 0.0, t_hi)
    for a, b in zip(anchors, anchors[1:]):
        spread(a, b, times[a], times[b])
    if anchors:   # after the last timed line
        a = anchors[-1]
        count = len(tokens) - a
        if count > 1:
            t_hi = min(tl.duration, times[a] + UNTIMED_STEP * count)
            spread(a, len(tokens), times[a], max(t_hi, times[a] + 0.01 * count))

    # A timed line whose timestamp is a word's start in words.json keeps that word's end time
    # (also when you corrected its spelling); other words last until the next word starts.
    by_cs: dict[int, float] = {}
    for w in original or []:
        by_cs.setdefault(int(round(float(w["start"]) * 100)), float(w["end"]))
    out = []
    for i, tok in enumerate(tokens):
        c = times[i]
        t = tok["anchor"]
        near = t is not None and (tl.to_clip(t) is not None or
                                  min(abs(t - x) for seg in segs for x in seg) <= 1.0)
        if near and abs(c - tl.snap(t)) < 1e-6:
            s_vod = t      # a timed word in (or just at the edge of) a part keeps its exact time
        else:
            s_vod = tl.to_vod(c)
        seg_end = next((b for a, b in segs if a <= s_vod < b), max(b for _, b in segs))
        nxt = times[i + 1] if i + 1 < len(tokens) else None
        e = None
        if tok["anchor"] is not None:
            cs = int(round(tok["anchor"] * 100))
            e = next((by_cs[k] for k in (cs, cs - 1, cs + 1) if k in by_cs), None)
        if e is None:
            hold = min(nxt - c, MAX_WORD) if nxt is not None and nxt > c else min(MAX_WORD, 0.4)
            e = min(seg_end, s_vod + hold)    # never runs over a jump cut
        out.append({"word": tok["word"], "start": round(s_vod, 3), "end": round(max(e, s_vod), 3)})
    return out
