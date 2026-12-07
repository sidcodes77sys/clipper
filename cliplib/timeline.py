"""Clip timelines: a clip made of one or more VOD segments, joined with hard cuts.

VOD time  = time in the stream (what transcript.txt, words.json and moments.json use).
clip time = time in the rendered clip (0 = start of the first segment; each segment follows the
            previous one directly).
"""
from __future__ import annotations

from .captions import clip_words

SILENCE_GAP = 2.5     # --trim-silence cuts pauses longer than this...
SILENCE_PAD = 0.4     # ...keeping this much on each side of the words


class Timeline:
    def __init__(self, segments: list[tuple[float, float]]):
        self.segments = [(float(s), float(e)) for s, e in segments]
        self.offsets, t = [], 0.0
        for s, e in self.segments:
            self.offsets.append(t)
            t += e - s
        self.duration = t

    @property
    def cuts(self) -> list[float]:
        """Clip times where one segment ends and the next begins."""
        return self.offsets[1:]

    def to_clip(self, t: float) -> float | None:
        """VOD time -> clip time, or None if t is not inside any segment."""
        for (s, e), o in zip(self.segments, self.offsets):
            if s <= t < e:
                return o + t - s
        return None

    def to_vod(self, c: float) -> float:
        """Clip time -> VOD time (the end of the clip maps to the end of the last segment)."""
        for (s, e), o in zip(self.segments, self.offsets):
            if c < o + (e - s):
                return s + max(0.0, c - o)
        s, e = self.segments[-1]
        return e

    def snap(self, t: float) -> float:
        """Clip time for VOD time t; a time between segments goes to the start of the next segment
        (before the first -> 0, after the last -> the end)."""
        c = self.to_clip(t)
        if c is not None:
            return c
        for (s, _), o in zip(self.segments, self.offsets):
            if t < s:
                return o
        return self.duration

    def words(self, all_words: list[dict]) -> list[dict]:
        """Words of every segment, in clip time. The first word after each cut is marked
        'cut': True, so a caption group never spans a jump cut."""
        out = []
        for i, ((s, e), o) in enumerate(zip(self.segments, self.offsets)):
            seg = clip_words(all_words, s, e)
            for j, w in enumerate(seg):
                w = {"word": w["word"], "start": w["start"] + o, "end": w["end"] + o}
                if i > 0 and j == 0:
                    w["cut"] = True
                out.append(w)
        return out


def trim_silence(segments: list[tuple[float, float]], words: list[dict],
                 gap: float = SILENCE_GAP, pad: float = SILENCE_PAD) -> list[tuple[float, float]]:
    """Split segments to remove stretches longer than `gap` seconds with no words, keeping `pad`
    seconds next to the words. Silence at the start/end of a segment is trimmed down to `pad`.
    A segment with no words at all is kept as it is (it was chosen for what happens on screen)."""
    out = []
    for s, e in segments:
        inside = sorted((max(s, float(w["start"])), min(e, max(float(w["end"]), float(w["start"]))))
                        for w in words if clip_words([w], s, e))
        if not inside:
            out.append((s, e))
            continue
        pieces, cur_start = [], max(s, inside[0][0] - pad) if inside[0][0] - s > gap else s
        last_end = inside[0][1]
        for ws, we in inside[1:]:
            if ws - last_end > gap:
                pieces.append((cur_start, min(e, last_end + pad)))
                cur_start = max(s, ws - pad)
            last_end = max(last_end, we)
        cur_end = min(e, last_end + pad) if e - last_end > gap else e
        pieces.append((cur_start, cur_end))
        out += [(a, b) for a, b in pieces if b - a > 0.05]
    return out
