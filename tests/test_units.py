import pytest

from cliplib.captions import build_ass, caption_events, clip_words, group_words, wrap_hook
from cliplib.cut import load_moments
from cliplib.fetch import transcript_lines
from cliplib.layouts import filter_graph, resolve_layout
from cliplib.util import ClipperError, fmt_ts, parse_ts, slugify
from conftest import fake_words


@pytest.mark.parametrize("text,secs", [
    ("00:12:31", 751), ("1:02:03", 3723), ("12:31", 751), ("45", 45), ("00:00:01.5", 1.5), (90, 90),
])
def test_parse_ts(text, secs):
    assert parse_ts(text) == secs


@pytest.mark.parametrize("bad", ["abc", "1:2:3:4", "00:61:00", "00:00:75", "-5", ""])
def test_parse_ts_bad(bad):
    with pytest.raises(ClipperError, match="Bad"):
        parse_ts(bad)


def test_fmt_ts():
    assert fmt_ts(3723.4) == "01:02:03"
    assert fmt_ts(1.5, ms=True) == "00:00:01.500"


def test_slugify():
    assert slugify("Kai was NOT ready!! 😂") == "kai_was_not_ready"
    assert slugify("???") == "clip"


def test_transcript_lines_chunks_about_10s():
    words = [{"word": f"w{i}", "start": i * 1.0, "end": i + 0.5} for i in range(25)]
    lines = transcript_lines(words)
    assert lines[0].startswith("[00:00:00] w0 w1")
    assert lines[1].startswith("[00:00:10] w10")
    assert lines[2].startswith("[00:00:20] w20")


def test_group_words_sizes():
    groups = group_words(fake_words())
    assert all(1 <= len(g) <= 4 for g in groups)
    assert sum(len(g) for g in groups) == len(fake_words())
    # a pause starts a new group
    ws = [{"word": "a", "start": 0, "end": 0.2}, {"word": "b", "start": 0.3, "end": 0.5},
          {"word": "c", "start": 2.0, "end": 2.2}]
    assert [len(g) for g in group_words(ws)] == [2, 1]


def test_caption_events_highlight_current_word():
    ws = [{"word": "hello", "start": 0.0, "end": 0.4}, {"word": "there", "start": 0.5, "end": 0.9}]
    ev = caption_events(ws, 5.0)
    assert len(ev) == 2
    assert ev[0][0] == 0.0 and ev[0][1] == 0.5
    assert "{\\c&H0000FFFF&}hello" in ev[0][2] and ev[0][2].endswith("there")
    assert "{\\c&H0000FFFF&}there" in ev[1][2]
    assert ev[1][1] == pytest.approx(1.3)  # last word held a little


def test_clip_words_retimes():
    ws = [{"word": "a", "start": 9, "end": 10.5}, {"word": "b", "start": 11, "end": 12},
          {"word": "c", "start": 30, "end": 31}]
    out = clip_words(ws, 10, 20)
    assert [w["word"] for w in out] == ["a", "b"]
    assert out[1]["start"] == 1


def test_wrap_hook_max_two_lines():
    lines, size = wrap_hook("kai was NOT ready for this")
    assert len(lines) == 1 or len(lines) == 2
    long = "this is a really long hook that goes on and on " * 4
    lines, size = wrap_hook(long)
    assert len(lines) == 2 and lines[1].endswith("...")


def test_build_ass_escapes_and_has_hook():
    ass = build_ass("hi {there}", [{"word": "x\\y", "start": 0, "end": 1}], 3.0)
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass
    assert ",Hook,,0,0,0,,{\\q2}hi (there)" in ass
    assert "x/y" in ass


def test_load_moments_formats(tmp_path):
    p = tmp_path / "moments.json"
    p.write_text('Here you go:\n```json\n[{"start":"00:00:05","end":"00:00:12","hook":"wow"}]\n```')
    m = load_moments(p)
    assert m[0]["start"] == 5 and m[0]["end"] == 12 and m[0]["title"] == "wow"
    p.write_text('{"moments": [{"start": "1:00", "end": "1:30", "hook": "h", "title": "t"}]}')
    assert load_moments(p)[0]["start"] == 60


def test_load_moments_errors(tmp_path):
    p = tmp_path / "moments.json"
    with pytest.raises(ClipperError, match="moments.json not found"):
        load_moments(p)
    p.write_text("[{start: 1}]")
    with pytest.raises(ClipperError, match="not valid JSON"):
        load_moments(p)
    p.write_text('[{"start":"00:00:10","end":"00:00:05"}]')
    with pytest.raises(ClipperError, match="not after start"):
        load_moments(p)
    p.write_text('[{"start":"12h","end":"00:00:05"}]')
    with pytest.raises(ClipperError, match="Bad start of moment #1"):
        load_moments(p)


def test_resolve_layout(tmp_path):
    pf = tmp_path / "presets.json"
    pf.write_text('{"default": {"facecam": {"x":0,"y":0,"w":320,"h":180},'
                  ' "gameplay": {"x":0,"y":0,"w":1280,"h":720}}, "broken": {"facecam": {}}}')
    assert resolve_layout("full", None, pf) == {"layout": "full"}
    assert resolve_layout("facecam", None, pf)["name"] == "default"
    assert resolve_layout("default", None, pf)["layout"] == "facecam"
    with pytest.raises(ClipperError, match="not found"):
        resolve_layout("nobody", None, pf)
    with pytest.raises(ClipperError, match="needs a \"facecam\" box"):
        resolve_layout("broken", None, pf)


def test_filter_graph_scales_boxes_to_video_size():
    preset = {"layout": "facecam", "source_width": 1280, "source_height": 720, "facecam_height": 0.4,
              "facecam": {"x": 960, "y": 500, "w": 320, "h": 220},
              "gameplay": {"x": 0, "y": 0, "w": 1280, "h": 720}}
    g = filter_graph(preset, 1920, 1080, "a.ass")
    assert "crop=480:330:1440:750" in g          # 1.5x for a 1080p download
    assert "scale=1080:768" in g and "scale=1080:1152" in g
    with pytest.raises(ClipperError, match="does not fit"):
        filter_graph({**preset, "facecam": {"x": 5000, "y": 0, "w": 100, "h": 100}}, 1280, 720, "a.ass")
