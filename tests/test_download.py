"""Download paths, tested against a local HLS server (no internet): fast whole/partial downloads,
local stream-copy cuts, 30 fps preference, progress line, and the stall check."""
import json
import shutil
import subprocess
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image, ImageChops

import clipper
from cliplib import download
from cliplib.util import probe

pytest.importorskip("yt_dlp")


class Server:
    def __init__(self, root):
        self.root = root
        self.requests = []
        self.hang_once = set()   # paths that hang (no answer) the first time they're asked for
        outer = self

        class Handler(SimpleHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?")[0]
                outer.requests.append(path)
                if path in outer.hang_once:
                    outer.hang_once.discard(path)
                    time.sleep(30)
                    return
                super().do_GET()

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(root)))
        self.httpd.daemon_threads = True
        self.httpd.block_on_close = False
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def segments_requested(self):
        return sorted({p for p in self.requests if p.endswith(".ts")})


@pytest.fixture(scope="session")
def hls_dir(tmp_path_factory, pattern_video):
    d = tmp_path_factory.mktemp("hls")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(pattern_video), "-c", "copy",
                    "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
                    "-hls_segment_filename", str(d / "seg%03d.ts"), str(d / "vod.m3u8")], check=True)
    # Master playlists with several qualities (all pointing at the same segments).
    for name in ("v1080p60", "v720p60", "v720p30", "v480p30"):
        shutil.copyfile(d / "vod.m3u8", d / f"{name}.m3u8")

    def master(variants):
        lines = ["#EXTM3U"]
        for name, res, fps, bw in variants:
            lines += [f'#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={res},FRAME-RATE={fps},'
                      'CODECS="avc1.64001f,mp4a.40.2"', f"{name}.m3u8"]
        return "\n".join(lines) + "\n"

    (d / "master.m3u8").write_text(master([("v1080p60", "1920x1080", "60.000", 6000000),
                                           ("v720p60", "1280x720", "60.000", 3500000),
                                           ("v720p30", "1280x720", "30.000", 2000000),
                                           ("v480p30", "852x480", "30.000", 1000000)]))
    (d / "master60.m3u8").write_text(master([("v720p60", "1280x720", "60.000", 3500000),
                                             ("v480p30", "852x480", "30.000", 1000000)]))
    return d


@pytest.fixture
def server(hls_dir, monkeypatch):
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(var, "127.0.0.1,localhost")
    s = Server(hls_dir)
    yield s
    s.httpd.shutdown()


def same_frame(a_video, a_t, b_video, b_t, tmp_path):
    imgs = []
    for i, (v, t) in enumerate(((a_video, a_t), (b_video, b_t))):
        png = tmp_path / f"cmp{i}.png"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", f"{t:.3f}", "-i", str(v),
                        "-frames:v", "1", str(png)], check=True)
        imgs.append(Image.open(png).convert("RGB"))
    return ImageChops.difference(*imgs).getbbox() is None


def test_prefers_720p30_then_720p60(server):
    assert download.get_info(server.url + "/master.m3u8")["url"].endswith("/v720p30.m3u8")
    assert download.get_info(server.url + "/master60.m3u8")["url"].endswith("/v720p60.m3u8")


def test_fast_whole_vod(jobs, server, capsys):
    assert clipper.main(["fetch", server.url + "/vod.m3u8", "--job", "w"]) == 0
    job = jobs / "w"
    assert probe(job / "video.mp4")["duration"] == pytest.approx(40, abs=0.2)
    assert json.loads((job / "job.json").read_text())["offset"] == 0
    assert not (job / "download").exists()
    out = capsys.readouterr().out
    assert "8 parallel connections" in out and "MB" in out and "ETA" in out


def test_fast_section_downloads_whole_then_cuts(jobs, server, pattern_video, tmp_path):
    # Short VOD (< 3 h): whole download + local cut.
    assert clipper.main(["fetch", server.url + "/vod.m3u8", "--start", "00:00:11", "--end", "00:00:20",
                         "--job", "s"]) == 0
    job = jobs / "s"
    meta = json.loads((job / "job.json").read_text())
    assert meta["offset"] == pytest.approx(10, abs=0.01)   # keyframe at 10 s, just before 11 s
    assert len(server.segments_requested()) == 20          # every segment
    assert probe(job / "video.mp4")["duration"] == pytest.approx(10, abs=0.15)
    # Frame 0 of video.mp4 is exactly VOD time `offset`, so all timestamps stay VOD times.
    assert same_frame(job / "video.mp4", 0, pattern_video, meta["offset"], tmp_path)
    assert same_frame(job / "video.mp4", 5, pattern_video, meta["offset"] + 5, tmp_path)
    words = json.loads((job / "words.json").read_text())
    assert words[0]["start"] == pytest.approx(meta["offset"] + 1.0)


def test_fast_section_long_vod_fetches_only_needed_segments(jobs, server, pattern_video, tmp_path, monkeypatch):
    monkeypatch.setattr(download, "PARTIAL_MIN_DURATION", 10)   # pretend the 40 s VOD is "long"
    assert clipper.main(["fetch", server.url + "/vod.m3u8", "--start", "00:00:24", "--end", "00:00:30",
                         "--job", "p"]) == 0
    job = jobs / "p"
    segs = server.segments_requested()
    assert "/seg000.ts" not in segs and "/seg019.ts" not in segs
    assert "/seg012.ts" in segs and "/seg015.ts" in segs
    meta = json.loads((job / "job.json").read_text())
    assert meta["offset"] == pytest.approx(24, abs=0.01)
    assert probe(job / "video.mp4")["duration"] == pytest.approx(6, abs=0.15)
    assert same_frame(job / "video.mp4", 0, pattern_video, 24, tmp_path)
    assert same_frame(job / "video.mp4", 3, pattern_video, 27, tmp_path)


def test_stall_is_detected_and_retried(jobs, server, monkeypatch, capsys):
    monkeypatch.setattr(download, "STALL_SECONDS", 4)
    server.hang_once.add("/seg007.ts")
    assert clipper.main(["fetch", server.url + "/vod.m3u8", "--job", "st"]) == 0
    assert "No download progress for 4 s" in capsys.readouterr().out
    assert probe(jobs / "st" / "video.mp4")["duration"] == pytest.approx(40, abs=0.2)


def test_short_download_is_never_used(server, tmp_path, monkeypatch, capsys):
    """If a download comes out shorter than the VOD, it's retried and finally reported - not used."""
    monkeypatch.setattr(download, "ATTEMPTS", 2)
    with pytest.raises(download.ClipperError, match="incomplete"):
        download.download_whole(server.url + "/vod.m3u8", tmp_path, {"format_id": "0", "duration": 80}, 8)
    assert "Retrying (2/2)" in capsys.readouterr().out


def test_legacy_section_still_works(jobs, server):
    assert clipper.main(["fetch", server.url + "/vod.m3u8", "--start", "00:00:10", "--end", "00:00:20",
                         "--job", "lg", "--legacy-section"]) == 0
    assert json.loads((jobs / "lg" / "job.json").read_text())["offset"] == 10
    assert probe(jobs / "lg" / "video.mp4")["duration"] == pytest.approx(10, abs=1)


def test_legacy_stall_switches_to_fast(jobs, server, monkeypatch, capsys, pattern_video, tmp_path):
    monkeypatch.setattr(download, "STALL_SECONDS", 4)
    server.hang_once.add("/seg006.ts")
    assert clipper.main(["fetch", server.url + "/vod.m3u8", "--start", "00:00:10", "--end", "00:00:20",
                         "--job", "ls", "--legacy-section"]) == 0
    out = capsys.readouterr().out
    assert "Switching to the fast method" in out
    meta = json.loads((jobs / "ls" / "job.json").read_text())
    assert meta["offset"] == pytest.approx(10, abs=0.01)
    assert same_frame(jobs / "ls" / "video.mp4", 0, pattern_video, 10, tmp_path)


def test_local_file_section_is_stream_copied(jobs, pattern_video, tmp_path):
    assert clipper.main(["fetch", str(pattern_video), "--start", "00:00:15", "--end", "00:00:25",
                         "--job", "lc"]) == 0
    job = jobs / "lc"
    meta = json.loads((job / "job.json").read_text())
    assert meta["offset"] == pytest.approx(14, abs=0.01)
    assert same_frame(job / "video.mp4", 0, pattern_video, 14, tmp_path)
    # stream copy: same codec settings as the source, not re-encoded by clipper
    src = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,profile,bit_rate", "-of", "csv=p=0", str(pattern_video)],
                         capture_output=True, text=True).stdout.split(",")[:2]
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,profile,bit_rate", "-of", "csv=p=0", str(job / "video.mp4")],
                         capture_output=True, text=True).stdout.split(",")[:2]
    assert src == out


def test_section_playlist_selection():
    hls = {"segments": [{"start": i * 2.0, "duration": 2.0, "uri": f"http://x/{i}.ts"} for i in range(100)],
           "map": None, "duration": 200.0}
    text, first, chosen = download.section_playlist(hls, 100.0, 120.0)
    assert first == 88.0 and len(chosen) == 17          # 12 s margin before, 2 s after
    assert text.startswith("#EXTM3U") and text.rstrip().endswith("#EXT-X-ENDLIST")
    assert "http://x/44.ts" in text and "http://x/43.ts" not in text and "http://x/61.ts" not in text


def test_progress_line():
    line = download.format_progress(412.3 * 1024 ** 2, 1.9 * 1024 ** 3, 23.4 * 1024 ** 2, 65)
    assert "412.3 MB / ~1.9 GB" in line and "23.4 MB/s" in line and "ETA 00:01:05" in line
