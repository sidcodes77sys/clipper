"""Build an .ass subtitle file with the hook (top) and word-by-word captions (lower middle)."""
from __future__ import annotations

import textwrap

WIDTH, HEIGHT = 1080, 1920

WHITE = "&H00FFFFFF"
BLACK = "&H00000000"
YELLOW = "&H0000FFFF"  # ASS colours are &HAABBGGRR

MAX_WORDS = 4
MAX_CHARS = 20        # start a new caption group if adding a word would pass this
MAX_GAP = 0.7         # pause (s) that starts a new group
HOLD = 0.4            # keep the last group on screen this long after the last word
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
                    or w["start"] - prev["end"] > MAX_GAP
                    or (sentence_end and len(cur) >= 2)
                    or (chars > MAX_CHARS and len(cur) >= 2)):
                groups.append(cur)
                cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    return groups


def caption_events(words: list[dict], duration: float) -> list[tuple[float, float, str]]:
    """(start, end, ass_text) for every caption state; the word being spoken is yellow."""
    events = []
    groups = group_words(words)
    for gi, group in enumerate(groups):
        next_start = groups[gi + 1][0]["start"] if gi + 1 < len(groups) else duration
        group_end = min(group[-1]["end"] + HOLD, next_start, duration)
        for i, w in enumerate(group):
            start = w["start"]
            end = group[i + 1]["start"] if i + 1 < len(group) else group_end
            start, end = max(0.0, start), min(duration, end)
            if end - start < 0.01:
                continue
            parts = []
            for j, x in enumerate(group):
                word = ass_escape(x["word"])
                parts.append(f"{{\\c{YELLOW}&}}{word}{{\\c{WHITE}&}}" if j == i else word)
            events.append((start, end, " ".join(parts)))
    return events


def clip_words(all_words: list[dict], start: float, end: float) -> list[dict]:
    """Words inside [start, end], re-timed so the clip starts at 0."""
    out = []
    for w in all_words:
        if w["end"] <= start or w["start"] >= end:
            continue
        out.append({"word": w["word"],
                    "start": max(0.0, w["start"] - start),
                    "end": min(end, w["end"]) - start})
    return out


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
    for start, end, text in caption_events(words, duration):
        out.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,{text}")
    return "\n".join(out) + "\n"
