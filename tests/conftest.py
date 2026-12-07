import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cliplib import fetch, util  # noqa: E402


def make_video(path: Path, source: str, seconds: int = 40) -> Path:
    """Synthetic test video: a video source (test pattern / plain colour) + a 440 Hz tone."""
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"{source}{':' if '=' in source else '='}size=1280x720:rate=30:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         # keyframe every 2 s, like Twitch/Kick VODs
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-keyint_min", "60",
         "-sc_threshold", "0", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )
    return path


@pytest.fixture(scope="session")
def pattern_video(tmp_path_factory):
    return make_video(tmp_path_factory.mktemp("src") / "pattern.mp4", "testsrc2")


@pytest.fixture(scope="session")
def gray_video(tmp_path_factory):
    return make_video(tmp_path_factory.mktemp("src") / "gray.mp4", "color=c=gray")


def fake_words(start=1.0, end=38.0, step=0.5):
    words, t, i = [], start, 0
    while t < end:
        text = f"word{i}" + ("." if i % 7 == 6 else "")
        words.append({"word": text, "start": round(t, 3), "end": round(t + step * 0.8, 3)})
        t += step
        i += 1
    return words


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    """Point jobs/ at a temp folder and replace Whisper with fake word timings."""
    d = tmp_path / "jobs"
    monkeypatch.setattr(util, "JOBS_DIR", d)
    monkeypatch.setattr(fetch, "JOBS_DIR", d)
    monkeypatch.setattr(fetch, "transcribe", lambda video, model="small", language=None, vad=True: fake_words())
    return d
