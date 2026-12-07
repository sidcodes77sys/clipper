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
from .cut import load_moments
from .util import ClipperError, fmt_ts, parse_ts

LINE_RE = re.compile(r"^\[([^\]]*)\]\s*(.*)$")
HEADER_RE = re.compile(r"^#\s*moment\s+(\d+)\s+(\S+)-(\S+)")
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

def write_caption_file(path: Path, moment: dict, all_words: list[dict]) -> int:
    words = _inside(all_words, moment["start"], moment["end"])
    lines = [f"# moment {moment['index']:02d}  {ts_cs(moment['start'])}-{ts_cs(moment['end'])}  "
             f"{moment['hook']}",
             "# Edit words, delete lines, or add lines like '[HH:MM:SS.ss] word'.",
             "# Lines without a timestamp are spread between the timed words around them.",
             "# Lines starting with # are ignored."]
    lines += [f"[{ts_cs(float(w['start']))}] {w['word']}" for w in words]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(words)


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
        print(f"  {path.name}: {n} words  ({fmt_ts(m['start'])}-{fmt_ts(m['end'])})  {m['hook'][:50]}")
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
    start_m, end_m = moment["start"], moment["end"]
    entries: list[tuple[float | None, list[str], int]] = []   # (time or None, words, line number)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:   # saved as "ANSI" by an older Notepad
        text = path.read_text(encoding="cp1252", errors="replace")
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            hm = HEADER_RE.match(line)
            if hm and moment is not None:
                try:
                    a, b = parse_ts(hm.group(2)), parse_ts(hm.group(3))
                    if abs(a - start_m) > 0.05 or abs(b - end_m) > 0.05:
                        print(f"    ! {path.name} was made for {fmt_ts(a)}-{fmt_ts(b)}, but moment "
                              f"#{moment['index']} is now {fmt_ts(start_m)}-{fmt_ts(end_m)}. Words "
                              "outside the moment are skipped; run 'captions --force' to remake it.")
                except ClipperError:
                    pass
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

    # Timed lines must go forward in time (small overlaps from Whisper are fine).
    last = None
    for t, _, n in entries:
        if t is None:
            continue
        if last is not None and t < last - 2.0:
            raise ClipperError(f"{path.name} line {n}: {ts_cs(t)} is earlier than the line before it "
                               f"({ts_cs(last)}). Keep the lines in time order.")
        last = t if last is None else max(last, t)

    # Flatten to tokens; anchor = first word of each timed line.
    tokens: list[dict] = []
    for t, words, _ in entries:
        for i, w in enumerate(words):
            tokens.append({"word": w, "anchor": t if i == 0 else None})
    if not tokens:
        return []
    anchors = [i for i, tok in enumerate(tokens) if tok["anchor"] is not None]
    times: list[float] = [0.0] * len(tokens)
    for i in anchors:
        times[i] = tokens[i]["anchor"]
    # make anchors monotonic (Whisper's timestamps can step back a little)
    prev = None
    for i in anchors:
        if prev is not None and times[i] < prev:
            times[i] = prev
        prev = times[i]

    def spread(lo_idx, hi_idx, t_lo, t_hi):
        """Place tokens lo_idx..hi_idx-1 evenly in [t_lo, t_hi)."""
        count = hi_idx - lo_idx
        for k in range(count):
            times[lo_idx + k] = t_lo + k * (t_hi - t_lo) / count

    first = anchors[0] if anchors else len(tokens)
    if first > 0:   # untimed words before the first timed one (or no timestamps at all)
        t_hi = times[first] if anchors else end_m
        spread(0, first, min(start_m, t_hi), t_hi)
    for a, b in zip(anchors, anchors[1:]):
        spread(a, b, times[a], times[b])
    if anchors:   # after the last timed line
        a = anchors[-1]
        count = len(tokens) - a
        t_hi = min(end_m, times[a] + UNTIMED_STEP * count) if count > 1 else times[a]
        if count > 1:
            spread(a, len(tokens), times[a], max(t_hi, times[a] + 0.01 * count))

    # A timed line whose timestamp is a word's start in words.json keeps that word's end time
    # (also when you corrected its spelling); other words last until the next word starts.
    by_cs: dict[int, float] = {}
    for w in original or []:
        by_cs.setdefault(int(round(float(w["start"]) * 100)), float(w["end"]))
    out = []
    for i, tok in enumerate(tokens):
        s = times[i]
        nxt = times[i + 1] if i + 1 < len(tokens) else None
        e = None
        if tok["anchor"] is not None:
            cs = int(round(tok["anchor"] * 100))
            e = next((by_cs[k] for k in (cs, cs - 1, cs + 1) if k in by_cs), None)
        if e is None:
            e = min(nxt, s + MAX_WORD) if nxt is not None and nxt > s else s + min(MAX_WORD, 0.4)
        out.append({"word": tok["word"], "start": round(s, 3), "end": round(max(e, s), 3)})
    return out
