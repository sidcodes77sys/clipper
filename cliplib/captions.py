"""Build an .ass subtitle file with the hook (top) and word-by-word captions (lower middle)."""
from __future__ import annotations

import re
import textwrap

WIDTH, HEIGHT = 1080, 1920

WHITE = "&H00FFFFFF"
BLACK = "&H00000000"
YELLOW = "&H0000FFFF"  # ASS colours are &HAABBGGRR

MAX_WORDS = 4
MAX_CHARS = 20        # start a new caption group if adding a word would pass this
MAX_GAP = 0.7         # pause (s) that starts a new group
GAP_CLEAR = 1.5       # pauses up to this long keep the previous words on screen; longer ones clear it
HOLD = 0.4            # before a longer pause, keep the words up this long after the last one
MIN_SHOW = 0.25       # each group is on screen at least this long (when the clip allows)
MIN_VISIBLE = 0.12    # hard minimum (about 4 frames), used at the very end of a clip
CAPTION_SIZE = 100
CAPTION_MARGIN_V = 560  # distance from the bottom -> lower-middle of the frame
HOOK_SIZES = range(100, 63, -4)
HOOK_MARGIN_V = 110
HOOK_SIDE = 70


def ass_time(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    s, cs = divmod(cs, 100)
    h, s = divmod(s, 3600)
    return f"{h}:{s // 60:02d}:{s % 60:02d}.{cs:02d}"


def ass_escape(text: str) -> str:
    return (text.replace("\\", "/").replace("{", "(").replace("}", ")")
            .replace("\r", " ").replace("\n", " "))


# ---------------------------------------------------------------- hook

def wrap_hook(text: str) -> tuple[list[str], int]:
    """Wrap the hook to at most 2 lines, shrinking the font if needed. Returns (lines, font_size)."""
    text = " ".join(text.split())
    usable = WIDTH - 2 * HOOK_SIDE
    lines: list[str] = []
    size = HOOK_SIZES[-1]
    for size in HOOK_SIZES:
        per_line = max(8, int(usable / (0.66 * size)))  # rough width of a bold glyph
        lines = textwrap.wrap(text, per_line) or [""]
        if len(lines) <= 2:
            return lines, size
    # Still too long at the smallest size: keep 2 lines and cut the rest.
    per_line = max(8, int(usable / (0.66 * size)))
    first = lines[0]
    rest = textwrap.shorten(" ".join(lines[1:]), per_line, placeholder="...")
    return [first, rest], size


# ---------------------------------------------------------------- captions

def group_words(words: list[dict]) -> list[list[dict]]:
    """Split words into on-screen groups of 2-4 words (fewer only around pauses/sentence ends)."""
    groups: list[list[dict]] = []
    cur: list[dict] = []
    for w in words:
        if cur:
            prev = cur[-1]
            chars = sum(len(x["word"]) + 1 for x in cur) + len(w["word"])
            sentence_end = prev["word"][-1:] in ".?!"
            if (len(cur) >= MAX_WORDS
                    or w.get("cut")                      # never show words from both sides of a jump cut
                    or w["start"] - prev["end"] > MAX_GAP
                    or (sentence_end and len(cur) >= 2)
                    or (chars > MAX_CHARS and len(cur) >= 2)):
                groups.append(cur)
                cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    return groups


def _cs(t: float) -> float:
    """Round to the centiseconds an .ass file can express, so events never collapse when written."""
    return round(t * 100) / 100


def clean_words(words: list[dict], duration: float) -> list[dict]:
    """Fix timestamps Whisper sometimes gets wrong (end before start, starts going backwards,
    words a hair outside the clip) without dropping or reordering any word."""
    out, prev_start = [], 0.0
    for w in words:
        start = min(max(float(w["start"]), prev_start, 0.0), max(0.0, duration - 0.01))
        end = min(max(float(w["end"]), start), duration)
        out.append({"word": w["word"], "start": start, "end": end, "cut": bool(w.get("cut"))})
        prev_start = start
    return out


def group_windows(groups: list[list[dict]], duration: float) -> list[tuple[float, float]]:
    """On-screen [start, end) for each group: never overlapping, each at least MIN_VISIBLE long,
    so every group (and therefore every word) is actually shown."""
    windows = []
    for gi, g in enumerate(groups):
        start = g[0]["start"]
        if gi + 1 < len(groups) and groups[gi + 1][0]["start"] - g[-1]["end"] <= GAP_CLEAR:
            end = groups[gi + 1][0]["start"]          # short pause: keep the words up
        else:
            end = g[-1]["end"] + HOLD                 # long pause (or clip end): clear the screen
        windows.append([start, max(end, start + MIN_SHOW)])
    # Walk backwards: stay inside the clip, don't overlap the next group, and if a group got
    # squeezed (e.g. a word right at the end of the clip), start it a little earlier instead.
    limit = duration
    for w in reversed(windows):
        w[1] = min(w[1], limit)
        if w[1] - w[0] < MIN_VISIBLE:
            w[0] = w[1] - MIN_VISIBLE
        w[0] = max(0.0, w[0])
        limit = w[0]
    return [(_cs(a), _cs(b)) for a, b in windows]


def caption_events(words: list[dict], duration: float) -> list[tuple[float, float, str, int]]:
    """(start, end, ass_text, group number) for every caption state; the word being spoken is yellow.
    Every word in `words` appears in at least one event with a non-zero duration."""
    groups = group_words(clean_words(words, duration))
    events = []
    for gi, (group, (g_start, g_end)) in enumerate(zip(groups, group_windows(groups, duration))):
        if g_end <= g_start:
            g_end = _cs(g_start + 0.01)  # only possible if the clip is impossibly dense
        # highlight times, kept inside the group's window and in order
        ts, prev = [], g_start
        for w in group:
            prev = min(max(_cs(w["start"]), prev), g_end)
            ts.append(prev)
        ts[0] = g_start
        for i in range(len(group)):
            start, end = ts[i], (ts[i + 1] if i + 1 < len(group) else g_end)
            if end <= start:
                continue  # zero-length highlight; the word is still in the text of this group's other events
            parts = []
            for j, x in enumerate(group):
                word = ass_escape(x["word"])
                parts.append(f"{{\\c{YELLOW}&}}{word}{{\\c{WHITE}&}}" if j == i else word)
            events.append((start, end, " ".join(parts), gi))
    return events


def clip_words(all_words: list[dict], start: float, end: float) -> list[dict]:
    """Every word inside [start, end) (VOD times), re-timed so the clip starts at 0. A word counts
    if any part of it is inside, including zero-length words and words that straddle an edge."""
    out = []
    for w in all_words:
        ws, we = float(w["start"]), max(float(w["end"]), float(w["start"]))
        if ws >= end or (we <= start and not (we == ws == start)):
            continue
        out.append({"word": w["word"], "start": max(0.0, ws - start), "end": max(0.0, min(end, we) - start)})
    return out


_TAGS = re.compile(r"\{[^}]*\}")


def ass_caption_words(ass: str) -> list[str]:
    """Words that are actually visible in the Caption events of an .ass file. A group is shown as
    several events (one per highlighted word), tagged with the same Name (g<number>); its words
    are counted once."""
    seen, words = set(), []
    for line in ass.splitlines():
        if not line.startswith("Dialogue:") or ",Caption," not in line:
            continue
        f = line.split(",", 9)
        if f[1] == f[2]:
            continue
        if f[4] not in seen:
            seen.add(f[4])
            words += _TAGS.sub("", f[9]).split()
    return words


def missing_caption_words(words: list[dict], ass: str) -> list[str]:
    """Words from `words` that are not visible in the .ass captions (should always be empty)."""
    from collections import Counter
    want = Counter(t for w in words for t in ass_escape(w["word"]).split())
    have = Counter(ass_caption_words(ass))
    return list((want - have).elements())


# ---------------------------------------------------------------- file

def build_ass(hook: str, words: list[dict], duration: float, font: str = "Arial Black") -> str:
    bold = 0 if "black" in font.lower() else -1  # Arial Black is already heavy
    hook_lines, hook_size = wrap_hook(hook)
    style_fmt = ("Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
                 "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
                 "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding")

    def style(name, size, outline, align, margin_v, side):
        return (f"Style: {name},{font},{size},{WHITE},{WHITE},{BLACK},&H80000000,{bold},0,0,0,"
                f"100,100,0,0,1,{outline},2,{align},{side},{side},{margin_v},1")

    out = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {WIDTH}",
        f"PlayResY: {HEIGHT}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        style_fmt,
        style("Hook", hook_size, 7, 8, HOOK_MARGIN_V, HOOK_SIDE),
        style("Caption", CAPTION_SIZE, 8, 2, CAPTION_MARGIN_V, 60),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    if hook.strip():
        text = "\\N".join(ass_escape(line) for line in hook_lines)
        out.append(f"Dialogue: 1,{ass_time(0)},{ass_time(duration)},Hook,,0,0,0,,{{\\q2}}{text}")
    for start, end, text, group in caption_events(words, duration):
        out.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Caption,g{group},0,0,0,,{text}")
    return "\n".join(out) + "\n"
