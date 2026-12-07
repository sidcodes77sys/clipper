"""No word that exists in words.json may be dropped from a clip's captions."""
import json
import random
import re
import sys
import types

import pytest

import clipper
from cliplib import fetch
from cliplib.captions import (ass_caption_words, build_ass, caption_events, clip_words,
                              missing_caption_words)


def W(word, start, end):
    return {"word": word, "start": start, "end": end}


def caption_times_at(ass, t):
    """Caption texts on screen at clip time t."""
    out = []
    for line in ass.splitlines():
        if line.startswith("Dialogue:") and ",Caption," in line:
            f = line.split(",", 9)
            to_s = lambda x: int(x.split(":")[0]) * 3600 + int(x.split(":")[1]) * 60 + float(x.split(":")[2])
            if to_s(f[1]) <= t < to_s(f[2]):
                out.append(re.sub(r"\{[^}]*\}", "", f[9]))
    return out


# Clip = VOD 100..130 s. Words are in VOD time.
EDGE_WORDS = [
    W("before", 98.0, 99.5),            # outside: ends before the clip
    W("touching", 99.6, 100.0),         # outside: ends exactly at the clip start
    W("zerostart", 100.0, 100.0),       # zero-length, exactly at the start
    W("straddle", 99.8, 100.3),         # starts before, ends inside
    W("one", 100.4, 100.6), W("two", 100.6, 100.8), W("three", 100.8, 101.0),
    W("four", 101.0, 101.2),            # 4th word -> group edge
    W("five", 101.2, 101.4),            # first word of the next group
    W("same1", 102.0, 102.2), W("same2", 102.0, 102.2),   # identical timestamps
    W("backwards", 101.9, 102.3),       # starts before the previous word (bad timestamps)
    W("flipped", 102.6, 102.5),         # end before start
    W("sentence.", 103.0, 103.3), W("next", 103.35, 103.5),  # punctuation edge
    W("aftergap", 108.0, 108.4),        # 4.5 s of silence before this
    W("tiny", 110.0, 110.001),
    W("late", 129.7, 129.95),
    W("nearend", 129.996, 130.4),       # starts 4 ms before the clip ends
    W("atend", 130.0, 130.5),           # outside: starts exactly at the end
    W("after", 131.0, 131.5),           # outside
]
INSIDE = ["zerostart", "straddle", "one", "two", "three", "four", "five", "same1", "same2",
          "backwards", "flipped", "sentence.", "next", "aftergap", "tiny", "late", "nearend"]


def test_every_edge_word_is_in_the_ass():
    words = clip_words(EDGE_WORDS, 100.0, 130.0)
    assert [w["word"] for w in words] == INSIDE
    ass = build_ass("hook", words, 30.0)
    assert sorted(ass_caption_words(ass)) == sorted(INSIDE)
    assert missing_caption_words(words, ass) == []


def test_long_gap_shows_nothing_short_gap_keeps_words():
    words = clip_words(EDGE_WORDS, 100.0, 130.0)
    ass = build_ass("", words, 30.0)
    assert caption_times_at(ass, 6.0) == []                      # inside the 4.5 s gap
    gap_words = [W("a", 1.0, 1.3), W("b", 1.3, 1.5), W("c.", 1.5, 1.8), W("d", 3.0, 3.2)]
    ass = build_ass("", gap_words, 10.0)
    assert caption_times_at(ass, 2.5) == ["a b c."]               # 1.2 s pause: words stay up


def test_events_never_overlap_and_are_visible():
    words = clip_words(EDGE_WORDS, 100.0, 130.0)
    events = caption_events(words, 30.0)
    for (s1, e1, *_), (s2, e2, *_) in zip(events, events[1:]):
        assert e1 > s1 and s2 >= e1 - 1e-9
    assert events[-1][1] <= 30.0
    # the word starting 4 ms before the end is still on screen for a visible amount of time
    shown = sum(e - s for s, e, text, _ in events if "nearend" in re.sub(r"\{[^}]*\}", "", text))
    assert shown >= 0.1


def test_random_messy_timestamps_never_drop_words():
    rng = random.Random(1234)
    for trial in range(400):
        t, words = rng.uniform(0, 5), []
        for i in range(rng.randint(1, 80)):
            t += rng.choice([0, 0, 0.01, 0.1, 0.2, 0.3, 0.5, 1.0, 2.0, 4.0])
            start = t + rng.choice([0, 0, -0.3, 0.05])
            end = start + rng.choice([0, 0.001, 0.1, 0.3, 0.6, -0.1])
            words.append(W(f"w{i}" + rng.choice(["", "", ".", "?"]), round(start, 3), round(end, 3)))
        a = rng.uniform(0, t)
        b = a + rng.choice([0.5, 3, 10, 30, 60])
        rel = clip_words(words, a, b)
        expected = [w["word"] for w in words
                    if w["start"] < b and (max(w["end"], w["start"]) > a or w["start"] == a)]
        assert [w["word"] for w in rel] == expected, trial
        assert missing_caption_words(rel, build_ass("", rel, b - a)) == [], trial


def test_cut_keeps_every_word_with_section_offset(jobs, pattern_video):
    """Section fetch (VOD offset 10 s): moments and words are VOD times; nothing gets lost."""
    assert clipper.main(["fetch", str(pattern_video), "--start", "00:00:10", "--end", "00:00:40",
                         "--job", "cov"]) == 0
    job = jobs / "cov"
    assert json.loads((job / "job.json").read_text())["offset"] == 10
    shifted = [dict(w, start=w["start"] - 80, end=w["end"] - 80) for w in EDGE_WORDS]
    # Clip A = VOD 20..30 s; clip B starts where A ends (30..38 s).
    (job / "words.json").write_text(json.dumps(shifted))
    (job / "moments.json").write_text(json.dumps([
        {"start": "00:00:20", "end": "00:00:30", "hook": "a", "title": "A"},
        {"start": "00:00:30", "end": "00:00:38", "hook": "b", "title": "B"},
    ]))
    assert clipper.main(["cut", "cov", "--layout", "full"]) == 0
    for name, a, b in (("01_a", 20, 30), ("02_b", 30, 38)):
        ass = (job / "clips" / "work" / f"{name}.ass").read_text()
        expected = [w["word"] for w in clip_words(shifted, a, b)]
        assert sorted(ass_caption_words(ass)) == sorted(expected), name
    a_words = ass_caption_words((job / "clips" / "work" / "01_a.ass").read_text())
    assert {"zerostart", "straddle", "one", "aftergap"} <= set(a_words)
    assert "late" not in a_words                    # VOD 49.7 s: not in clip A


# ---------------------------------------------------------------- transcription options

class FakeModel:
    calls = []

    def __init__(self, name, device, compute_type):
        FakeModel.calls.append(("init", name, device, compute_type))

    def transcribe(self, path, **kw):
        FakeModel.calls.append(("transcribe", kw))
        seg = types.SimpleNamespace(end=1.0, words=[types.SimpleNamespace(word=" hi", start=0.1, end=0.4)])
        return iter([seg]), types.SimpleNamespace(duration=1.0, language="en")


@pytest.fixture
def fake_whisper(monkeypatch):
    FakeModel.calls = []
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))
    return FakeModel


def test_transcribe_uses_gentle_vad_and_no_previous_text(fake_whisper, tmp_path):
    words = fetch.transcribe(tmp_path / "v.mp4", "small")
    assert words == [{"word": "hi", "start": 0.1, "end": 0.4}]
    assert fake_whisper.calls[0] == ("init", "small", "cpu", "int8")
    kw = fake_whisper.calls[1][1]
    assert kw["word_timestamps"] is True
    assert kw["condition_on_previous_text"] is False
    assert kw["vad_filter"] is True
    assert kw["vad_parameters"] == {"threshold": 0.2, "min_silence_duration_ms": 1000, "speech_pad_ms": 400}


def test_transcribe_no_vad(fake_whisper, tmp_path):
    fetch.transcribe(tmp_path / "v.mp4", "medium", vad=False)
    kw = fake_whisper.calls[1][1]
    assert kw["vad_filter"] is False and "vad_parameters" not in kw
    assert kw["condition_on_previous_text"] is False


def test_no_vad_flag_reaches_transcribe(jobs, pattern_video, monkeypatch):
    seen = {}

    def fake(video, model="small", language=None, vad=True):
        seen.update(model=model, vad=vad)
        return []
    monkeypatch.setattr(fetch, "transcribe", fake)
    assert clipper.main(["fetch", str(pattern_video), "--job", "nv", "--no-vad", "--model", "medium"]) == 0
    assert seen == {"model": "medium", "vad": False}
    tr = json.loads((jobs / "nv" / "job.json").read_text())["transcription"]
    assert tr["vad"] is False and tr["model"] == "medium"


# ---------------------------------------------------------------- check command

def test_check_command(jobs, pattern_video, capsys):
    assert clipper.main(["fetch", str(pattern_video), "--job", "ck"]) == 0
    job = jobs / "ck"
    words = [W("hey", 5.0, 5.3), W("look", 5.3, 5.6), W("at", 5.6, 5.7), W("this", 5.7, 6.0),
             W("wow", 11.0, 11.4)]                 # 5 s gap 6.0 -> 11.0
    (job / "words.json").write_text(json.dumps(words))
    (job / "moments.json").write_text(json.dumps([
        {"start": "00:00:05", "end": "00:00:12", "hook": "first"},
        {"start": "00:00:20", "end": "00:00:30", "hook": "silent"},
    ]))
    capsys.readouterr()
    assert clipper.main(["check", "ck"]) == 0
    out = capsys.readouterr().out
    assert "#01 00:00:05-00:00:12" in out and "words: 5" in out
    assert "gap 00:00:06.000 - 00:00:11.000  (5.0s with no words)" in out
    assert "#02 00:00:20-00:00:30" in out and "words: 0" in out
    assert "gap 00:00:20.000 - 00:00:30.000  (10.0s with no words)" in out
    assert out.count("captions: every word is included") == 2
    assert "--no-vad" in out and "--model medium" in out


def test_check_needs_moments(jobs, pattern_video, capsys):
    assert clipper.main(["fetch", str(pattern_video), "--job", "ck2"]) == 0
    assert clipper.main(["check", "ck2"]) == 1
    assert "moments.json not found" in capsys.readouterr().err
