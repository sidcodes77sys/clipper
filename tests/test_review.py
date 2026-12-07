"""Caption review files: captions/NN.txt written per moment, edited by hand, used by cut."""
import json

import pytest

import clipper
from cliplib import fetch
from cliplib.captions import ass_caption_words
from cliplib.review import caption_file, read_caption_file, ts_cs, write_caption_file
from cliplib.util import ClipperError

W = lambda word, s, e: {"word": word, "start": s, "end": e}
MOMENT = {"index": 1, "start": 100.0, "end": 110.0, "hook": "the hook", "title": "t"}
WORDS = [W("before", 98.0, 99.0), W("edge", 99.8, 100.2), W("hello", 100.5, 100.8),
         W("chat", 100.8, 101.1), W("look", 101.5, 101.7), W("GAME", 103.0, 103.4),
         W("DIALOGUE", 103.4, 103.9), W("wow", 105.004, 105.3), W("last", 109.9, 110.3),
         W("after", 111.0, 111.2)]


def write(tmp_path, body):
    p = tmp_path / "01.txt"
    p.write_text(body, encoding="utf-8")
    return p


def test_ts_format():
    assert ts_cs(3723.456) == "01:02:03.46"
    assert ts_cs(5.004) == "00:00:05.00"


def test_written_file_lists_every_word_in_the_moment(tmp_path):
    p = tmp_path / "01.txt"
    assert write_caption_file(p, MOMENT, WORDS) == 8
    lines = [l for l in p.read_text().splitlines() if not l.startswith("#")]
    assert lines[0] == "[00:01:39.80] edge"
    assert lines[1] == "[00:01:40.50] hello"
    assert lines[-1] == "[00:01:49.90] last"
    assert p.read_text().startswith("# moment 01  00:01:40.00-00:01:50.00  the hook")


def test_unedited_file_round_trips(tmp_path):
    p = tmp_path / "01.txt"
    write_caption_file(p, MOMENT, WORDS)
    got = read_caption_file(p, MOMENT, WORDS)
    expected = WORDS[1:9]
    assert [w["word"] for w in got] == [w["word"] for w in expected]
    for g, e in zip(got, expected):
        assert g["start"] == pytest.approx(e["start"], abs=0.006)
        assert g["end"] == e["end"]          # original end time kept


def test_edit_delete_add(tmp_path):
    p = write(tmp_path, "\n".join([
        "# moment 01  00:01:40.00-00:01:50.00  the hook",
        "[00:01:40.50] hello",
        "[00:01:40.80] chat!",                 # edited word
        "[00:01:41.50] look",
        # GAME / DIALOGUE lines deleted
        "[00:01:45.00] wow",
        "[00:01:46.00] new word added",        # added line with 3 words
        "[00:01:48.00] end",
    ]))
    got = read_caption_file(p, MOMENT, WORDS)
    assert [w["word"] for w in got] == ["hello", "chat!", "look", "wow", "new", "word", "added", "end"]
    starts = {w["word"]: w["start"] for w in got}
    assert starts["new"] == 106.0
    assert starts["word"] == pytest.approx(106 + 2 / 3, abs=0.001)   # spread to the next timed line
    assert starts["added"] == pytest.approx(106 + 4 / 3, abs=0.001)
    assert got[0]["end"] == 100.8               # unchanged word keeps its original end
    assert got[1]["end"] == 101.1               # spelling fixed, same timestamp: original end kept
    assert got[4]["end"] == pytest.approx(106 + 2 / 3, abs=0.001)   # new word: until the next one
    assert all(w["end"] >= w["start"] for w in got)


def test_untimed_lines_are_spread_between_neighbours(tmp_path):
    p = write(tmp_path, "[00:01:41.00] one\nmissed words here\n[00:01:43.00] two\n")
    got = read_caption_file(p, MOMENT)
    assert [(w["word"], w["start"]) for w in got] == [
        ("one", 101.0), ("missed", 101.5), ("words", 102.0), ("here", 102.5), ("two", 103.0)]


def test_untimed_at_start_end_and_no_timestamps(tmp_path):
    got = read_caption_file(write(tmp_path, "intro words\n[00:01:44.00] middle\ntrailing bit\n"), MOMENT)
    assert [w["word"] for w in got] == ["intro", "words", "middle", "trailing", "bit"]
    assert got[0]["start"] == 100.0 and got[1]["start"] == 102.0      # moment start -> 104
    assert 104.0 < got[3]["start"] < got[4]["start"] <= 110.0
    got = read_caption_file(write(tmp_path, "just some words\nno times at all\n"), MOMENT)
    assert [w["start"] for w in got] == pytest.approx([100 + i * 10 / 7 for i in range(7)], abs=0.001)


def test_bad_lines_give_clear_errors(tmp_path):
    with pytest.raises(ClipperError, match="line 2"):
        read_caption_file(write(tmp_path, "[00:01:41.00] ok\n[1:2:3:4] bad\n"), MOMENT)
    with pytest.raises(ClipperError, match="line 2.*time order"):
        read_caption_file(write(tmp_path, "[00:01:45.00] a\n[00:01:41.00] b\n"), MOMENT)
    # small step back (Whisper overlap) is fine
    got = read_caption_file(write(tmp_path, "[00:01:45.00] a\n[00:01:44.90] b\n"), MOMENT)
    assert [w["start"] for w in got] == [105.0, 105.0]


def test_ansi_file_from_notepad(tmp_path):
    p = tmp_path / "01.txt"
    p.write_bytes("[00:01:41.00] caf\u00e9\n".encode("cp1252"))
    assert read_caption_file(p, MOMENT)[0]["word"] == "caf\u00e9"


def test_stale_file_warns(tmp_path, capsys):
    p = tmp_path / "01.txt"
    write_caption_file(p, MOMENT, WORDS)
    read_caption_file(p, dict(MOMENT, end=120.0), WORDS)
    assert "was made for 00:01:40-00:01:50" in capsys.readouterr().out


def test_captions_command_and_cut_use_edits(jobs, pattern_video, capsys):
    # section fetch -> VOD offset 10 s; words.json and caption files are in VOD time
    assert clipper.main(["fetch", str(pattern_video), "--start", "00:00:10", "--end", "00:00:40",
                         "--job", "rv"]) == 0
    job = jobs / "rv"
    words = [W("hi", 12.0, 12.3), W("chatt", 12.3, 12.6), W("GAME", 13.0, 13.4), W("NPC", 13.4, 13.8),
             W("talking", 13.8, 14.2), W("nice", 15.0, 15.4), W("other", 22.0, 22.4), W("clip", 22.4, 22.8)]
    (job / "words.json").write_text(json.dumps(words))
    (job / "moments.json").write_text(json.dumps([
        {"start": "00:00:12", "end": "00:00:18", "hook": "one", "title": "One"},
        {"start": "00:00:22", "end": "00:00:26", "hook": "two", "title": "Two"}]))
    capsys.readouterr()
    assert clipper.main(["captions", "rv"]) == 0
    assert "01.txt: 6 words" in capsys.readouterr().out
    f1, f2 = caption_file(job, 1), caption_file(job, 2)
    assert "[00:00:12.30] chatt" in f1.read_text()

    # edit 01: fix a word, delete game dialogue, add an untimed word; remove 02 (-> words.json)
    text = f1.read_text().replace("chatt", "chat")
    text = "\n".join(l for l in text.splitlines() if not any(x in l for x in ("GAME", "NPC", "talking")))
    text = text.replace("[00:00:15.00] nice", "[00:00:15.00] nice\nclutch")
    f1.write_text(text + "\n")
    f2.unlink()

    assert clipper.main(["check", "rv"]) == 0
    assert "edited captions: captions/01.txt (4 words) - cut uses this file" in capsys.readouterr().out

    # captions again must not overwrite the edit
    assert clipper.main(["captions", "rv"]) == 0
    assert "chatt" not in f1.read_text() and f2.exists()
    f2.unlink()

    assert clipper.main(["cut", "rv", "--layout", "full"]) == 0
    out = capsys.readouterr().out
    assert "from captions/01.txt (edited)" in out and "from words.json" in out
    ass1 = ass_caption_words((job / "clips" / "work" / "01_one.ass").read_text())
    assert ass1 == ["hi", "chat", "nice", "clutch"]
    assert ass_caption_words((job / "clips" / "work" / "02_two.ass").read_text()) == ["other", "clip"]

    # --force rewrites from words.json
    assert clipper.main(["captions", "rv", "--force", "--only", "1"]) == 0
    assert "chatt" in f1.read_text()


# ---------------------------------------------------------------- models

def test_large_v3_turbo_is_a_valid_model():
    fetch.check_model_name("large-v3-turbo")
    fetch.check_model_name("turbo")
    fetch.check_model_name("medium")
    fetch.check_model_name("Systran/faster-whisper-small")       # Hugging Face id
    from faster_whisper.utils import _MODELS
    assert "large-v3-turbo" in _MODELS
    with pytest.raises(ClipperError, match="Unknown Whisper model 'large-v3-trubo'.*large-v3-turbo"):
        fetch.check_model_name("large-v3-trubo")


def test_turbo_reaches_whisper(monkeypatch, tmp_path, capsys):
    import sys
    import types
    seen = {}

    class Model:
        def __init__(self, name, device, compute_type):
            seen.update(name=name, device=device, compute_type=compute_type)

        def transcribe(self, path, **kw):
            return iter([]), types.SimpleNamespace(duration=0, language="en")

    real_utils = sys.modules["faster_whisper.utils"]
    monkeypatch.setitem(sys.modules, "faster_whisper",
                        types.SimpleNamespace(WhisperModel=Model, utils=real_utils))
    fetch.transcribe(tmp_path / "v.mp4", "large-v3-turbo")
    assert seen == {"name": "large-v3-turbo", "device": "cpu", "compute_type": "int8"}
    assert "~1.6 GB" in capsys.readouterr().out


def test_bad_model_is_reported_by_fetch(jobs, pattern_video, capsys, monkeypatch):
    monkeypatch.setattr(fetch, "transcribe", lambda video, model="small", language=None, vad=True:
                        fetch.check_model_name(model) or [])
    assert clipper.main(["fetch", str(pattern_video), "--job", "bm", "--model", "lage-v3"]) == 1
    assert "Unknown Whisper model 'lage-v3'" in capsys.readouterr().err
