"""Multi-segment moments (jump cuts), --flash, --trim-silence, and captions across cuts."""
import json
import re
import subprocess

import pytest
from PIL import Image, ImageChops, ImageStat

import clipper
from cliplib.captions import ass_caption_words, group_words
from cliplib.cut import load_moments
from cliplib.review import read_caption_file, write_caption_file
from cliplib.timeline import Timeline, trim_silence
from cliplib.util import ClipperError, probe

W = lambda word, s, e: {"word": word, "start": s, "end": e}
FPS = 30


# ---------------------------------------------------------------- loading

def test_load_segments_and_classic(tmp_path):
    p = tmp_path / "moments.json"
    p.write_text(json.dumps([
        {"segments": [["00:27:03", "00:27:16"], ["00:28:38", "00:29:00"]], "hook": "h", "title": "t"},
        {"segments": [{"start": "1:00", "end": "1:10"}], "hook": "dicts work too"},
        {"start": "00:00:05", "end": "00:00:12", "hook": "classic"},
    ]))
    m = load_moments(p)
    assert m[0]["segments"] == [(1623.0, 1636.0), (1718.0, 1740.0)]
    assert (m[0]["start"], m[0]["end"]) == (1623.0, 1740.0)
    assert m[1]["segments"] == [(60.0, 70.0)]
    assert m[2]["segments"] == [(5.0, 12.0)]


@pytest.mark.parametrize("segments,msg", [
    ([], "must be a list"),
    ([["00:01:00"]], "segment 1: use"),
    ([["00:01:00", "00:00:50"]], "segment 1: end"),
    ([["00:01:00", "00:01:30"], ["00:01:20", "00:01:40"]], "overlap"),
    ([["00:01:00", "1:2:3:4"]], "Bad end of moment #1 segment 1"),
])
def test_bad_segments(tmp_path, segments, msg):
    p = tmp_path / "moments.json"
    p.write_text(json.dumps([{"segments": segments, "hook": "x"}]))
    with pytest.raises(ClipperError, match=msg):
        load_moments(p)


# ---------------------------------------------------------------- timeline

def test_timeline_mapping():
    tl = Timeline([(100.0, 104.0), (200.0, 206.0)])
    assert tl.duration == 10.0 and tl.cuts == [4.0]
    assert tl.to_clip(101.5) == 1.5 and tl.to_clip(201.0) == 5.0
    assert tl.to_clip(150.0) is None
    assert tl.to_vod(1.5) == 101.5 and tl.to_vod(5.0) == 201.0
    assert tl.snap(150.0) == 4.0 and tl.snap(50.0) == 0.0 and tl.snap(300.0) == 10.0


def test_timeline_words_shift_and_mark_cuts():
    tl = Timeline([(100.0, 104.0), (200.0, 206.0)])
    words = [W("a", 101.0, 101.3), W("b", 103.8, 104.3), W("gap", 150.0, 150.5),
             W("c", 199.9, 200.2), W("d", 201.0, 201.4)]
    out = tl.words(words)
    assert [w["word"] for w in out] == ["a", "b", "c", "d"]
    assert out[1]["end"] == pytest.approx(4.0)           # clipped at the cut
    assert out[2] == {"word": "c", "start": 4.0, "end": pytest.approx(4.2), "cut": True}
    assert out[3]["start"] == pytest.approx(5.0)


def test_caption_groups_never_span_a_cut():
    words = [W("a", 0, 0.2), W("b", 0.2, 0.4), dict(W("c", 0.45, 0.6), cut=True), W("d", 0.6, 0.8)]
    assert [[w["word"] for w in g] for g in group_words(words)] == [["a", "b"], ["c", "d"]]


def test_trim_silence():
    words = [W("hi", 10.0, 10.5), W("there", 10.6, 11.0),          # 1.5 s lead-in
             W("after", 14.0, 14.5),                             # 3.0 s pause -> cut
             W("short", 16.5, 17.0),                             # 2.0 s pause -> kept
             W("end", 17.2, 17.5)]                                # 4.5 s tail
    got = trim_silence([(8.5, 22.0)], words)
    assert got == [(8.5, 11.4), (13.6, 17.9)]
    # leading silence over 2.5 s is trimmed to the padding too
    assert trim_silence([(5.0, 12.0)], words[:2]) == [(9.6, 12.0)]   # 1 s tail < 2.5 s: kept
    # a part with no words is kept whole; several parts are handled one by one
    assert trim_silence([(30.0, 40.0), (8.5, 12.0)], words) == [(30.0, 40.0), (8.5, 12.0)]


# ---------------------------------------------------------------- caption files with parts

def test_caption_file_covers_all_parts(tmp_path):
    m = {"index": 1, "hook": "h", "segments": [(100.0, 104.0), (200.0, 206.0)], "start": 100.0, "end": 206.0}
    words = [W("a", 101.0, 101.3), W("b", 103.5, 103.8), W("gap", 150.0, 150.5),
             W("c", 201.0, 201.4), W("d", 202.0, 202.3)]
    p = tmp_path / "01.txt"
    assert write_caption_file(p, m, words) == 4
    text = p.read_text()
    assert "00:01:40.00-00:01:44.00 + 00:03:20.00-00:03:26.00" in text.splitlines()[0]
    assert "# --- part 2: 00:03:20.00-00:03:26.00 (after a jump cut) ---" in text
    assert "[00:03:21.00] c" in text and "gap" not in text          # VOD times kept in the file
    assert [w["word"] for w in read_caption_file(p, m, words)] == ["a", "b", "c", "d"]

    # an untimed word between the parts is spread in clip time - it stays visible
    p.write_text("[00:01:43.50] b\nmissing\n[00:03:21.00] c\n")
    got = read_caption_file(p, m, words)
    t = got[1]["start"]
    assert 100.0 <= t < 104.0 or 200.0 <= t < 206.0
    assert [w["word"] for w in Timeline(m["segments"]).words(got)] == ["b", "missing", "c"]


def test_caption_file_stale_parts_warns(tmp_path, capsys):
    m = {"index": 1, "hook": "h", "segments": [(100.0, 104.0), (200.0, 206.0)], "start": 100.0, "end": 206.0}
    p = tmp_path / "01.txt"
    write_caption_file(p, m, [W("a", 101.0, 101.3)])
    read_caption_file(p, dict(m, segments=[(100.0, 104.0)]), [])
    assert "was made for 00:01:40-00:01:44 + 00:03:20-00:03:26" in capsys.readouterr().out


# ---------------------------------------------------------------- rendering

def frame(video, t, path, transform=None):
    vf = (transform + "," if transform else "") + "crop=1080:480:0:520,scale=216:96,format=gray"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.4f}", "-i", str(video), "-frames:v", "1",
                    "-vf", vf, str(path)], check=True)
    return Image.open(path).convert("L")


FULL = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"


def best_source_time(clip, t_clip, src, candidates, tmp_path):
    """Which source time does the clip show at t_clip? (picture band without captions/hook)"""
    shown = frame(clip, t_clip, tmp_path / "c.png")
    err = {}
    for c in candidates:
        ref = frame(src, c + 0.001, tmp_path / "s.png", FULL)
        err[c] = sum(ImageStat.Stat(ImageChops.difference(shown, ref)).sum)
    best, second = sorted(err.values())[:2]
    assert best * 10 < second, f"pattern not distinctive at {t_clip}: {err}"
    return min(err, key=err.get)


@pytest.fixture
def seg_job(jobs, pattern_video):
    assert clipper.main(["fetch", str(pattern_video), "--job", "seg"]) == 0
    job = jobs / "seg"
    words = [W("first", 5.2, 5.6), W("part", 5.6, 6.0), W("ends", 8.5, 8.9),
             W("skipped", 12.0, 12.5),
             W("second", 20.3, 20.7), W("part", 20.7, 21.1), W("here", 25.0, 25.5)]
    (job / "words.json").write_text(json.dumps(words))
    (job / "moments.json").write_text(json.dumps([
        {"segments": [["00:00:05", "00:00:09"], ["00:00:20", "00:00:26"]], "hook": "jump", "title": "Jump"}]))
    return job


def dialogue_times(ass):
    out = []
    for line in ass.splitlines():
        if line.startswith("Dialogue:") and ",Caption," in line:
            f = line.split(",", 9)
            sec = lambda x: int(x.split(":")[0]) * 3600 + int(x.split(":")[1]) * 60 + float(x.split(":")[2])
            out.append((sec(f[1]), sec(f[2]), re.sub(r"\{[^}]*\}", "", f[9])))
    return out


def test_jump_cut_clip(seg_job, pattern_video, tmp_path):
    assert clipper.main(["cut", "seg", "--layout", "full"]) == 0
    clip = seg_job / "clips" / "01_jump.mp4"
    info = probe(clip)
    assert (info["width"], info["height"]) == (1080, 1920)
    assert info["duration"] == pytest.approx(10.0, abs=0.06)
    # the right source picture on both sides of the cut, to the frame
    for t_clip, t_src in [(2.0, 7.0), (3.0, 8.0), (4.0, 20.0), (4.5, 20.5), (1.0, 6.0)]:
        k = round(t_src * FPS)
        cands = [(k + d) / FPS for d in (-2, -1, 0, 1, 2)]
        assert best_source_time(clip, t_clip + 0.001, pattern_video, cands, tmp_path) == pytest.approx(k / FPS)
    # captions: words of both parts, shifted; nothing from the cut-out middle; no group spans the cut
    ass = (seg_job / "clips" / "work" / "01_jump.ass").read_text()
    assert ass_caption_words(ass) == ["first", "part", "ends", "second", "part", "here"]
    events = dialogue_times(ass)
    second = next(e for e in events if e[2].startswith("second"))
    assert second[0] == pytest.approx(4.3, abs=0.011)        # VOD 20.3 -> clip 4 + 0.3
    assert not any("ends" in e[2] and "second" in e[2] for e in events)
    assert not any(s < 4.0 < e and "second" in txt for s, e, txt in events)


def test_flash_at_cuts(seg_job, tmp_path):
    def brightness(clip, t):          # the frame shown at time t, picked by its number
        n = int(round(t * FPS, 6))
        png = tmp_path / "b.png"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-vf",
                        f"select=eq(n\\,{n}),crop=1080:480:0:520,scale=216:96,format=gray",
                        "-frames:v", "1", str(png)], check=True)
        return ImageStat.Stat(Image.open(png).convert("L")).mean[0]

    assert clipper.main(["cut", "seg", "--layout", "full", "--flash"]) == 0
    clip = seg_job / "clips" / "01_jump.mp4"
    assert brightness(clip, 4.0) > 220          # first frame after the cut: white
    assert brightness(clip, 4.0 + 1 / FPS) > 220          # second frame: white
    assert brightness(clip, 4.0 + 2 / FPS) < 200          # third frame: back to the picture
    assert brightness(clip, 3.9) < 200
    assert clipper.main(["cut", "seg", "--layout", "full"]) == 0
    assert brightness(clip, 4.0) < 200          # no flash without --flash


def test_trim_silence_render(jobs, pattern_video, capsys):
    assert clipper.main(["fetch", str(pattern_video), "--job", "ts"]) == 0
    job = jobs / "ts"
    words = [W("hello", 2.0, 2.5), W("chat", 2.6, 3.0), W("wow", 10.0, 10.4), W("nice", 10.5, 11.0)]
    (job / "words.json").write_text(json.dumps(words))
    (job / "moments.json").write_text(json.dumps([{"start": "00:00:01", "end": "00:00:14", "hook": "x",
                                                   "title": "T"}]))
    capsys.readouterr()
    assert clipper.main(["cut", "ts", "--layout", "full", "--trim-silence"]) == 0
    out = capsys.readouterr().out
    # kept: 1.0-3.4 (lead-in 1 s < 2.5 s stays) and 9.6-11.4 -> 2.4 + 1.8 s
    assert "trimmed" in out and "2 parts" in out
    assert probe(job / "clips" / "01_t.mp4")["duration"] == pytest.approx(4.2, abs=0.07)
    ass = (job / "clips" / "work" / "01_t.ass").read_text()
    assert ass_caption_words(ass) == ["hello", "chat", "wow", "nice"]
    wow = next(e for e in dialogue_times(ass) if e[2].startswith("wow"))
    assert wow[0] == pytest.approx(2.4 + 0.4, abs=0.011)


def test_classic_moment_unchanged(jobs, pattern_video, tmp_path):
    assert clipper.main(["fetch", str(pattern_video), "--job", "cl"]) == 0
    job = jobs / "cl"
    (job / "moments.json").write_text(json.dumps([{"start": "00:00:05", "end": "00:00:12", "hook": "x",
                                                   "title": "C"}]))
    assert clipper.main(["cut", "cl", "--layout", "full", "--flash"]) == 0   # no cuts -> no flash
    clip = job / "clips" / "01_c.mp4"
    assert probe(clip)["duration"] == pytest.approx(7.0, abs=0.06)
    k = round(8.0 * FPS)
    cands = [(k + d) / FPS for d in (-2, -1, 0, 1, 2)]
    assert best_source_time(clip, 3.0 + 0.001, pattern_video, cands, tmp_path) == pytest.approx(k / FPS)


def test_captions_command_and_check_with_parts(seg_job, capsys):
    assert clipper.main(["captions", "seg"]) == 0
    f = seg_job / "captions" / "01.txt"
    text = f.read_text()
    assert "[00:00:20.30] second" in text and "skipped" not in text
    f.write_text(text.replace("] here", "] HERE"))
    capsys.readouterr()
    assert clipper.main(["check", "seg"]) == 0
    out = capsys.readouterr().out
    assert "00:00:05-00:00:09 + 00:00:20-00:00:26 (10s, 2 parts)" in out
    assert "words: 6" in out
    assert clipper.main(["cut", "seg", "--layout", "full"]) == 0
    ass = (seg_job / "clips" / "work" / "01_jump.ass").read_text()
    assert ass_caption_words(ass) == ["first", "part", "ends", "second", "part", "HERE"]
