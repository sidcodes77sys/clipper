"""End-to-end: fetch (local sample file) -> moments.json -> cut -> check the MP4s with ffprobe."""
import json
import subprocess

import pytest
from PIL import Image

import clipper
from cliplib.util import probe


def ffprobe_streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return {s["codec_type"]: s for s in json.loads(out)["streams"]}


def grab(video, t, dst):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(t), "-i", str(video),
                    "-frames:v", "1", str(dst)], check=True)
    return Image.open(dst).convert("RGB")


def count(img, box, pred):
    data = img.crop(box).tobytes()
    return sum(1 for i in range(0, len(data), 3) if pred(data[i:i + 3]))


def is_yellow(p):
    return p[0] > 200 and p[1] > 200 and p[2] < 80


def is_white(p):
    return min(p) > 225


MOMENTS = [
    {"start": "00:00:05", "end": "00:00:12", "hook": "kai was NOT ready for this", "title": "Kai panics"},
    {"start": "00:00:20", "end": "00:00:31",
     "hook": "this is an extremely long hook that should be wrapped onto two lines and cut short "
             "because nobody reads this much text on a short", "title": "Long hook test"},
]


@pytest.mark.parametrize("layout", ["full", "facecam"])
def test_full_pipeline(jobs, pattern_video, layout, capsys):
    assert clipper.main(["fetch", str(pattern_video), "--job", "t1"]) == 0
    job = jobs / "t1"
    for name in ("video.mp4", "words.json", "transcript.txt", "job.json"):
        assert (job / name).exists(), name
    lines = (job / "transcript.txt").read_text().splitlines()
    assert lines[0].startswith("[00:00:01] word0 word1")
    assert lines[1].startswith("[00:00:11]")

    (job / "moments.json").write_text(json.dumps(MOMENTS))
    assert clipper.main(["cut", "t1", "--layout", layout]) == 0

    clips = sorted((job / "clips").glob("*.mp4"))
    assert [c.name for c in clips] == ["01_kai_panics.mp4", "02_long_hook_test.mp4"]
    for clip, dur in zip(clips, (7, 11)):
        s = ffprobe_streams(clip)
        assert s["video"]["codec_name"] == "h264"
        assert (s["video"]["width"], s["video"]["height"]) == (1080, 1920)
        assert s["video"]["pix_fmt"] == "yuv420p"
        assert s["audio"]["codec_name"] == "aac"
        assert probe(clip)["duration"] == pytest.approx(dur, abs=0.15)

    cap = (job / "clips" / "captions.txt").read_text()
    assert "01_kai_panics.mp4\nHook:  kai was NOT ready for this\nTitle: Kai panics" in cap
    ass = (job / "clips" / "work" / "02_long_hook_test.ass").read_text()
    hook_line = next(line for line in ass.splitlines() if ",Hook,," in line)
    assert hook_line.count("\\N") == 1  # wrapped to exactly two lines


def test_captions_and_hook_are_burned_in(jobs, gray_video, tmp_path):
    """On a plain grey source, white hook text must appear at the top, and yellow
    (current word) + white caption text in the lower middle, at the right times."""
    assert clipper.main(["fetch", str(gray_video), "--job", "g"]) == 0
    job = jobs / "g"
    (job / "moments.json").write_text(json.dumps(MOMENTS[:1]))
    assert clipper.main(["cut", "g", "--layout", "full"]) == 0
    clip = job / "clips" / "01_kai_panics.mp4"

    # Moment starts at 5.0s; fake words start every 0.5s from 1.0s, so a word is
    # being spoken at clip time 1.2s (VOD 6.2s).
    img = grab(clip, 1.2, tmp_path / "f.png")
    top = (0, 0, 1080, 420)
    caption_band = (0, 1000, 1080, 1500)
    assert count(img, top, is_white) > 2000, "hook text missing at the top"
    assert count(img, caption_band, is_yellow) > 500, "highlighted (yellow) word missing"
    assert count(img, caption_band, is_white) > 1000, "white caption words missing"
    middle = (0, 600, 1080, 900)
    assert count(img, middle, is_yellow) + count(img, middle, is_white) < 50, "text in the wrong place"


def test_section_fetch_uses_vod_time(jobs, pattern_video):
    assert clipper.main(["fetch", str(pattern_video), "--start", "00:00:10", "--end", "00:00:30",
                         "--job", "sec"]) == 0
    job = jobs / "sec"
    assert probe(job / "video.mp4")["duration"] == pytest.approx(20, abs=0.2)
    words = json.loads((job / "words.json").read_text())
    assert words[0]["start"] >= 10  # VOD time, not file time
    (job / "moments.json").write_text(json.dumps([{"start": "00:00:12", "end": "00:00:18", "hook": "x"}]))
    assert clipper.main(["cut", "sec", "--layout", "full"]) == 0
    # A moment before the downloaded section gets a clear error.
    (job / "moments.json").write_text(json.dumps([{"start": "00:00:02", "end": "00:00:08", "hook": "x"}]))
    assert clipper.main(["cut", "sec", "--layout", "full"]) == 1
    assert clipper.main(["frame", "sec", "--at", "00:00:15"]) == 0
    assert clipper.main(["frame", "sec", "--at", "00:00:05"]) == 1


def test_frame_command(jobs, pattern_video):
    assert clipper.main(["fetch", str(pattern_video), "--job", "f"]) == 0
    assert clipper.main(["frame", "f", "--at", "00:00:03"]) == 0
    frame = jobs / "f" / "frame_00-00-03.png"
    grid = jobs / "f" / "frame_00-00-03_grid.png"
    assert Image.open(frame).size == (1280, 720)
    assert Image.open(grid).size == (1280, 720)
    assert Image.open(frame).tobytes() != Image.open(grid).tobytes()


def test_friendly_errors(jobs, pattern_video, capsys, monkeypatch):
    assert clipper.main(["cut", "nope"]) == 1
    assert "Job 'nope' not found" in capsys.readouterr().err

    assert clipper.main(["fetch", str(pattern_video), "--job", "e"]) == 0
    capsys.readouterr()
    assert clipper.main(["cut", "e"]) == 1
    err = capsys.readouterr().err
    assert "moments.json not found" in err and '"hook"' in err

    assert clipper.main(["frame", "e", "--at", "1:99"]) == 1
    assert "Bad --at" in capsys.readouterr().err

    assert clipper.main(["fetch", "not-a-url-or-file"]) == 1
    assert "not a URL" in capsys.readouterr().err

    import shutil
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert clipper.main(["frame", "e", "--at", "00:00:01"]) == 1
    assert "ffmpeg was not found" in capsys.readouterr().err


def test_refetch_existing_job_only_retranscribes(jobs, pattern_video, capsys):
    assert clipper.main(["fetch", str(pattern_video), "--start", "00:00:10", "--job", "r"]) == 0
    before = (jobs / "r" / "video.mp4").stat().st_mtime
    assert clipper.main(["fetch", str(pattern_video), "--job", "r"]) == 0
    assert "skipping download" in capsys.readouterr().out
    assert (jobs / "r" / "video.mp4").stat().st_mtime == before
    assert json.loads((jobs / "r" / "job.json").read_text())["offset"] == 10
