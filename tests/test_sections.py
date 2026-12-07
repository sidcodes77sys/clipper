"""YouTube parallel section download: planning, exact joining, and the full fetch through yt-dlp
(a local HTTP server with Range support plays YouTube; no internet)."""
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import clipper
from cliplib import download, sections
from cliplib.util import probe

np = pytest.importorskip("numpy")
pytest.importorskip("yt_dlp")

FPS = 30


# ---------------------------------------------------------------- source like YouTube's

@pytest.fixture(scope="session")
def yt_dir(tmp_path_factory):
    """60 s source: H.264 with B-frames and 2 s keyframes, pink-noise audio (so audio offsets can
    be measured), split into a video-only fragmented MP4 and an audio-only M4A like YouTube."""
    d = tmp_path_factory.mktemp("yt")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate={FPS}:duration=60",
                    "-f", "lavfi", "-i", "anoisesrc=d=60:c=pink:r=48000:a=0.5:seed=7",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-keyint_min", "60",
                    "-sc_threshold", "0", "-bf", "2", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "128k", "-shortest", str(d / "full.mp4")], check=True)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(d / "full.mp4"),
                    "-map", "0:v", "-c", "copy", "-movflags", "+dash+frag_keyframe", str(d / "video.mp4")],
                   check=True)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(d / "full.mp4"),
                    "-map", "0:a", "-c", "copy", str(d / "audio.m4a")], check=True)
    return d


def make_piece(d, spec, name):
    """Exactly what yt-dlp --download-sections runs for a YouTube video+audio pair."""
    out = d / name
    s, dur = spec["start"], spec["end"] - spec["start"]
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", str(s), "-t", str(dur), "-i", str(d / "video.mp4"),
                    "-ss", str(s), "-t", str(dur), "-i", str(d / "audio.m4a"),
                    "-c", "copy", "-map", "0:v:0", "-map", "1:a:0", str(out)], check=True)
    return out


def gray(path, t):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.4f}", "-i", str(path), "-frames:v", "1",
                          "-vf", "scale=160:90,format=gray", "-f", "rawvideo", "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, np.uint8).astype(float)


def pcm(path, t, dur=1.0):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.4f}", "-t", str(dur), "-i", str(path),
                          "-map", "0:a", "-ac", "1", "-ar", "48000", "-f", "f32le", "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, np.float32)


def assert_exact(out, src, offset, vod_times):
    """At each VOD time the joined video shows the right source frame (not one before/after),
    and its audio lines up with the source to well under a millisecond."""
    for t in vod_times:
        for dt in (-2 / FPS, -1 / FPS, 0, 1 / FPS, 2 / FPS):
            k = round((t + dt) * FPS)
            frame = gray(out, k / FPS - offset + 0.001)
            err = {kk: np.mean((gray(src, kk / FPS + 0.001) - frame) ** 2) for kk in range(k - 2, k + 3)}
            assert min(err, key=err.get) == k, f"frame at VOD {k / FPS:.3f}: {err}"
        a, b = pcm(src, t - 0.5), pcm(out, t - 0.5 - offset)
        n = min(len(a), len(b))
        corr = np.correlate(b[:n], a[2400:n - 2400], "valid")
        lag_ms = (int(np.argmax(corr)) - 2400) / 48
        assert abs(lag_ms) < 1.0, f"audio off by {lag_ms} ms at VOD {t}"


# ---------------------------------------------------------------- planning

def test_plan_pieces():
    p = sections.plan_pieces(100.0, 1900.0, 8)
    assert len(p) == 8
    assert p[0]["start"] == 100.0 and p[-1]["end"] == 1900.0
    for a, b in zip(p, p[1:]):
        assert b["start"] == pytest.approx(a["start"] + 225.0)
        assert a["end"] == pytest.approx(b["start"] + 2.0)          # 2 s overlap at each join
    assert len(sections.plan_pieces(0, 50, 8)) == 1                 # short sections: fewer pieces
    assert len(sections.plan_pieces(0, 100, 8)) == 3


# ---------------------------------------------------------------- joining

def test_join_is_frame_and_sample_exact(yt_dir, tmp_path):
    start, end = 5.37, 55.0                       # deliberately not on the frame grid
    specs = sections.plan_pieces(start, end, 4, min_len=5)
    pieces = [dict(s, path=make_piece(yt_dir, s, f"p{s['index']}.mp4")) for s in specs]
    out = tmp_path / "joined.mp4"
    offset = sections.join_pieces(pieces, out, end)
    assert offset == pytest.approx(start, abs=1 / FPS)
    assert probe(out)["duration"] == pytest.approx(end - offset, abs=0.05)
    joins = [s["join"] for s in specs[1:]]
    assert_exact(out, yt_dir / "full.mp4", offset, joins + [10.0, 50.0])


def test_join_corrects_a_piece_that_started_elsewhere(yt_dir, tmp_path, capsys):
    """A piece that starts on the keyframe before its time (no edit list) is detected through the
    overlap and still joined exactly."""
    start, end = 6.0, 40.0
    specs = sections.plan_pieces(start, end, 3, min_len=5)
    pieces = [dict(s, path=make_piece(yt_dir, s, f"q{s['index']}.mp4")) for s in specs]
    bad = tmp_path / "bad.mp4"
    s1 = specs[1]
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(s1["start"]),
                    "-t", str(s1["end"] - s1["start"]), "-i", str(yt_dir / "full.mp4"), "-c", "copy",
                    "-avoid_negative_ts", "make_zero", str(bad)], check=True)
    pieces[1]["path"] = bad
    out = tmp_path / "joined.mp4"
    offset = sections.join_pieces(pieces, out, end)
    assert "corrected using the overlap" in capsys.readouterr().out
    assert_exact(out, yt_dir / "full.mp4", offset, [s["join"] for s in specs[1:]] + [20.0])


def test_match_offset_needs_a_unique_run():
    a = [(i / 30, f"h{i}") for i in range(100)]
    b = [(i / 30, f"h{i + 40}") for i in range(30)]
    assert sections.match_offset(a, b) == pytest.approx(40 / 30)
    static = [(i / 30, "same") for i in range(100)]
    assert sections.match_offset(static, static[:30]) is None


# ---------------------------------------------------------------- full fetch through yt-dlp

class RangeServer:
    """Serves files with HTTP Range support (FFmpeg seeks with Range requests, like on YouTube).
    `hang_after` makes the Nth request to a file hang once, to simulate a stalled connection."""

    def __init__(self, root):
        self.requests, self.hang = [], {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                name = self.path.split("?")[0].lstrip("/")
                p = root / name
                outer.requests.append((name, self.headers.get("Range")))
                n = sum(1 for r in outer.requests if r[0] == name)
                if outer.hang.get(name) == n:
                    time.sleep(30)
                    return
                if not p.is_file():
                    self.send_error(404)
                    return
                size = p.stat().st_size
                m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
                a, b = 0, size - 1
                if m:
                    a = int(m.group(1)) if m.group(1) else size - int(m.group(2))
                    b = int(m.group(2)) if m.group(1) and m.group(2) else size - 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(b - a + 1))
                self.end_headers()
                with p.open("rb") as f:
                    f.seek(a)
                    try:
                        self.wfile.write(f.read(b - a + 1))
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.block_on_close = False
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def youtube(yt_dir, tmp_path, monkeypatch):
    """A saved yt-dlp .info.json that looks like a YouTube video (separate video and audio
    streams) served by the local Range server."""
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(var, "127.0.0.1,localhost")
    server = RangeServer(yt_dir)
    info = {"id": "test", "title": "Test stream", "extractor": "youtube", "extractor_key": "Youtube",
            "webpage_url": "https://www.youtube.com/watch?v=test", "duration": 60,
            "formats": [
                {"format_id": "136", "url": server.url + "/video.mp4", "ext": "mp4", "protocol": "http",
                 "vcodec": "avc1.4d401f", "acodec": "none", "width": 640, "height": 360, "fps": FPS,
                 "tbr": 600},
                {"format_id": "140", "url": server.url + "/audio.m4a", "ext": "m4a", "protocol": "http",
                 "vcodec": "none", "acodec": "mp4a.40.2", "tbr": 128}]}
    path = tmp_path / "stream.info.json"
    path.write_text(json.dumps(info))
    monkeypatch.setattr(sections, "MIN_PIECE", 5.0)
    yield server, str(path)
    server.httpd.shutdown()


def test_youtube_section_downloads_pieces_in_parallel(jobs, youtube, yt_dir, capsys):
    server, src = youtube
    assert clipper.main(["fetch", src, "--start", "00:00:12.5", "--end", "00:00:48", "-N", "4",
                         "--job", "yt"]) == 0
    out = capsys.readouterr().out
    assert "as 4 pieces at the same time" in out and "pieces 4/4 done" in out
    job = jobs / "yt"
    meta = json.loads((job / "job.json").read_text())
    assert meta["offset"] == pytest.approx(12.5, abs=1 / FPS)
    assert probe(job / "video.mp4")["duration"] == pytest.approx(48 - meta["offset"], abs=0.05)
    assert not (job / "download").exists()
    # only Range requests for parts of the file - never the whole VOD in one go
    assert all(rng for name, rng in server.requests if name == "video.mp4")
    assert_exact(job / "video.mp4", yt_dir / "full.mp4", meta["offset"], [21.375, 30.25, 39.125, 15.0])
    words = json.loads((job / "words.json").read_text())
    assert words[0]["start"] == pytest.approx(meta["offset"] + 1.0)


def test_stalled_piece_is_restarted(jobs, youtube, monkeypatch, capsys):
    server, src = youtube
    monkeypatch.setattr(sections, "PIECE_STALL_SECONDS", 4)
    server.hang["video.mp4"] = 3          # the 3rd request for the video hangs (once)
    assert clipper.main(["fetch", src, "--start", "00:00:10", "--end", "00:00:40", "-N", "3",
                         "--job", "st"]) == 0
    out = capsys.readouterr().out
    assert "no progress for 4 s - restarting it (try 2/3)" in out
    assert probe(jobs / "st" / "video.mp4")["duration"] == pytest.approx(30, abs=0.1)


def test_full_download_flag_skips_pieces(jobs, youtube, capsys):
    server, src = youtube
    assert clipper.main(["fetch", src, "--start", "00:00:10", "--end", "00:00:20", "--full-download",
                         "--job", "fd"]) == 0
    out = capsys.readouterr().out
    assert "pieces" not in out and "Downloading the whole VOD" in out
    assert json.loads((jobs / "fd" / "job.json").read_text())["offset"] == pytest.approx(10, abs=0.01)
