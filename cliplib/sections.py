"""Parallel section download for YouTube: split --start/--end into pieces, download them all at
once with yt-dlp --download-sections, then join them into one exact, seamless video.mp4.

How a piece starts: yt-dlp runs `ffmpeg -ss S -i <url> -c copy` for it. The piece then holds the
frames from the keyframe before S as hidden pre-roll, and an MP4 edit list makes decoding start
exactly at S. So piece i's time 0 is VOD time S_i.

The join doesn't just trust that: consecutive pieces overlap by OVERLAP seconds, and the overlap
is decoded in both pieces and matched frame by frame (identical source packets decode to identical
pictures). That gives each piece's true VOD start even if an FFmpeg version cut differently.
The pieces are then trimmed on exact frame/sample boundaries and joined (re-encoded once), so the
result has no repeated or missing frames, audio in sync, and video.mp4 time 0 = a known VOD time.
"""
from __future__ import annotations

import json
import math
import queue
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from . import download
from .util import ClipperError, fmt_ts, probe, run

PIECES = 8
OVERLAP = 2.0                 # seconds each piece runs past the next one's start
MIN_PIECE = 30.0              # don't make pieces shorter than this
PIECE_STALL_SECONDS = 45
PIECE_ATTEMPTS = 3
MATCH_RUN = 8                 # consecutive identical frames needed to call a match
JOIN_CRF = "18"


# ---------------------------------------------------------------- planning

def plan_pieces(start: float, end: float, n: int = PIECES, overlap: float | None = None,
                min_len: float | None = None) -> list[dict]:
    """Split [start, end] into up to n ~equal pieces. Each piece except the last runs `overlap`
    seconds into the next one. Returns [{'index', 'start', 'end', 'join'}] where 'join' is the
    nominal VOD time where this piece takes over from the previous one."""
    overlap = OVERLAP if overlap is None else overlap
    min_len = MIN_PIECE if min_len is None else min_len
    length = end - start
    if length <= 0:
        raise ClipperError("--end must be after --start.")
    count = max(1, min(n, int(length // min_len) or 1))
    step = length / count
    pieces = []
    for i in range(count):
        s = start + i * step
        e = end if i == count - 1 else min(end, start + (i + 1) * step + overlap)
        pieces.append({"index": i, "start": round(s, 3), "end": round(e, 3), "join": round(s, 3)})
    return pieces


# ---------------------------------------------------------------- frame matching

def frame_hashes(path: Path, start: float = 0.0, duration: float | None = None) -> list[tuple[float, str]]:
    """[(pts in seconds, md5 of the decoded picture)] for the video frames in [start, start+duration)."""
    cmd = ["ffmpeg", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-copyts", "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough",
            "-f", "framemd5", "-"]
    out = run(cmd, f"Reading frames of {path.name}").stdout
    tb = 1.0
    frames = []
    for line in out.splitlines():
        m = re.match(r"#tb 0:\s*(\d+)/(\d+)", line)
        if m:
            tb = int(m.group(1)) / int(m.group(2))
        elif line and not line.startswith("#"):
            f = [x.strip() for x in line.split(",")]
            if f[0] == "0":
                frames.append((int(f[2]) * tb, f[-1]))
    return frames


def match_offset(a: list[tuple[float, str]], b: list[tuple[float, str]]) -> float | None:
    """Time shift d such that frame b[k] is the same picture as frame a at time b[k].t + d.
    Needs a unique run of MATCH_RUN identical frames; None if not found or ambiguous
    (e.g. a static screen)."""
    hashes_a = [h for _, h in a]
    for j in range(0, max(0, len(b) - MATCH_RUN), 3):
        run_b = [h for _, h in b[j:j + MATCH_RUN]]
        if len(run_b) < MATCH_RUN or len(set(run_b)) < 3:
            continue   # too static to be conclusive
        hits = [p for p in range(len(hashes_a) - MATCH_RUN + 1) if hashes_a[p:p + MATCH_RUN] == run_b]
        if len(hits) == 1:
            return a[hits[0]][0] - b[j][0]
        if len(hits) > 1:
            continue
    return None


def audio_samples(path: Path, start: float, duration: float | None = None) -> tuple[bytes, int, int]:
    """Decoded audio as raw 16-bit PCM: (bytes, sample rate, bytes per sample frame)."""
    info = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                           "stream=sample_rate,channels", "-of", "json", str(path)],
                          f"Reading {path.name}").stdout)
    st = (info.get("streams") or [{}])[0]
    rate, ch = int(st.get("sample_rate", 48000)), int(st.get("channels", 2))
    cmd = ["ffmpeg", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.4f}"]
    if duration is not None:
        cmd += ["-t", f"{duration:.4f}"]
    cmd += ["-i", str(path), "-map", "0:a:0", "-f", "s16le", "-acodec", "pcm_s16le", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    return raw, rate, 2 * ch


def audio_offset(prev: Path, prev_from: float, cur: Path) -> float | None:
    """Seconds d such that audio at time t in `cur` = audio at time t + d in `prev`, found by
    locating a slice of `cur`'s decoded samples inside `prev` (identical source packets decode to
    identical samples). None if not found or not unique (e.g. silence)."""
    a, rate, frame = audio_samples(prev, prev_from)
    b, rate_b, frame_b = audio_samples(cur, 0.0, 1.5)
    if rate != rate_b or frame != frame_b:
        return None
    skip = int(0.4 * rate) * frame             # skip the decoder's warm-up at the piece start
    needle = b[skip:skip + int(0.3 * rate) * frame]
    if len(needle) < frame * 1000 or len(set(needle)) < 16:
        return None
    hits, pos = [], a.find(needle)
    while pos != -1 and len(hits) < 2:
        if pos % frame == 0:
            hits.append(pos)
        pos = a.find(needle, pos + 1)
    if len(hits) != 1:
        return None
    # input seeking (-ss) on the decoded stream starts exactly at prev_from
    return prev_from + hits[0] / frame / rate - skip / frame / rate


# ---------------------------------------------------------------- join

def join_pieces(pieces: list[dict], out: Path, end: float) -> float:
    """Join downloaded pieces (each dict has 'path', 'start', 'end', 'join') into `out`.
    Returns the exact VOD time of the first frame of `out`."""
    # 1. Where does each piece really start (VOD time of its pts 0)? Video and audio separately:
    # the audio starts exactly at the requested time, the video on the frame containing it.
    origin = [pieces[0]["start"]]
    aorigin = [pieces[0]["start"]]
    for prev, cur in zip(pieces, pieces[1:]):
        a_from = max(0.0, cur["join"] - aorigin[-1] - 2.5)
        da = audio_offset(prev["path"], a_from, cur["path"])
        aorigin.append(round(aorigin[-1] + da, 5) if da is not None else cur["start"])
        a_win = max(0.0, cur["join"] - origin[-1] - 2.5)
        a = frame_hashes(prev["path"], a_win)
        b = frame_hashes(cur["path"], 0.0, OVERLAP + 2.0)
        if not a or not b:
            raise ClipperError(f"Piece {cur['index'] + 1} or {prev['index'] + 1} has no video frames.")
        d = match_offset(a, b)
        if d is None:
            print(f"  (join {prev['index'] + 1}/{cur['index'] + 1}: picture too static to double-check "
                  "- using the requested time)")
            origin.append(cur["start"])
        else:
            o = round(origin[-1] + d, 4)
            if abs(o - cur["start"]) > 0.05:   # more than about a frame
                print(f"  (piece {cur['index'] + 1} starts at {fmt_ts(o, ms=True)}, not "
                      f"{fmt_ts(cur['start'], ms=True)} - corrected using the overlap)")
            origin.append(o)
        cur["_head"] = b   # first frames of this piece, reused below
        prev["_tail_end"] = origin[-2] + a[-1][0]

    # 2. Join points on exact frame boundaries: the first frame of piece i at/after its nominal join.
    joins = []
    for i, p in enumerate(pieces):
        head = p.get("_head") or frame_hashes(p["path"], 0.0, 2.0)
        p["_head"] = head
        if not head:
            raise ClipperError(f"Piece {i + 1} has no video frames.")
        target = max(p["join"], origin[i]) if i else origin[0]
        t = next((ts for ts, _ in head if origin[i] + ts >= target - 1e-4), None)
        if t is None:
            raise ClipperError(f"Piece {i + 1} is too short to join.")
        joins.append(origin[i] + t)
        if i and pieces[i - 1].get("_tail_end", math.inf) < joins[i] - 0.1:
            raise ClipperError(f"Pieces {i} and {i + 1} don't overlap - can't join them without a gap.")
    head0 = pieces[0]["_head"]
    frame_gaps = [b[0] - a[0] for a, b in zip(head0, head0[1:]) if b[0] > a[0]] or [1 / 30]
    half_frame = 0.5 * statistics.median(frame_gaps)   # trim between frames, never on one

    # 3. Trim each piece to [join_i, join_{i+1}) and concatenate (one re-encode).
    inputs, chains, labels = [], [], ""
    for i, p in enumerate(pieces):
        inputs += ["-i", str(p["path"])]
        until = joins[i + 1] if i + 1 < len(pieces) else end
        lo, hi = joins[i] - origin[i], until - origin[i]
        alo, ahi = joins[i] - aorigin[i], until - aorigin[i]
        chains.append(f"[{i}:v:0]trim=start={max(0.0, lo - half_frame):.6f}:end={hi - half_frame:.6f},"
                      f"setpts=PTS-STARTPTS[v{i}]")
        chains.append(f"[{i}:a:0]atrim=start={max(0.0, alo):.6f}:end={ahi:.6f},asetpts=PTS-STARTPTS[a{i}]")
        labels += f"[v{i}][a{i}]"
    graph = ";".join(chains) + f";{labels}concat=n={len(pieces)}:v=1:a=1[v][a]"
    cmd = (["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"] + inputs +
           ["-filter_complex", graph, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", JOIN_CRF, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)])
    print(f"Joining {len(pieces)} pieces into {out.name} (re-encoding once so the joins are exact)...")
    run(cmd, "Joining the pieces")
    return round(joins[0], 3)


# ---------------------------------------------------------------- parallel download

class Piece:
    def __init__(self, spec: dict, folder: Path, info_json: Path, format_id: str):
        self.spec, self.folder = spec, folder
        self.info_json, self.format_id = info_json, format_id
        self.tries, self.proc, self.done, self.path = 0, None, False, None
        self.tail: deque[str] = deque(maxlen=12)
        self.final_bytes = 0

    def start(self):
        self.tries += 1
        shutil.rmtree(self.folder, ignore_errors=True)
        self.folder.mkdir(parents=True)
        cmd = download.ytdlp_base() + [
            "--newline", "--socket-timeout", "30", "--retries", "10",
            "--load-info-json", str(self.info_json), "-f", self.format_id,
            "--download-sections", f"*{self.spec['start']:.3f}-{self.spec['end']:.3f}",
            "--merge-output-format", "mp4", "-o", str(self.folder / "piece.%(ext)s")]
        self.proc = download.spawn(cmd)
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc, self.lines), daemon=True).start()
        self.size, self.last_change, self.eof = 0, time.monotonic(), False

    @staticmethod
    def _read(proc, q):
        for line in proc.stdout:
            q.put(line)
        q.put(None)

    def pump(self):
        while True:
            try:
                line = self.lines.get_nowait()
            except queue.Empty:
                break
            if line is None:
                self.eof = True
                break
            if line.strip():
                self.tail.append(line.rstrip())
        size = download._dir_size(self.folder)
        if size != self.size:
            self.size, self.last_change = size, time.monotonic()

    def kill(self):
        if self.proc is not None:
            download._kill_tree(self.proc)


def download_parallel(info: dict, start: float, end: float, work: Path, n: int = PIECES) -> list[dict]:
    """Download the section as up to n overlapping pieces at the same time. Returns the piece
    specs with 'path' set."""
    info_json = work / "info.json"
    info_json.write_text(json.dumps(info), encoding="utf-8")
    specs = plan_pieces(start, end, n)
    pieces = [Piece(s, work / f"piece{s['index'] + 1:02d}", info_json, info["format_id"]) for s in specs]
    tbr = info.get("tbr") or sum((f.get("tbr") or 0) for f in info.get("requested_formats") or [])
    total_len = sum(s["end"] - s["start"] for s in specs)
    estimate = tbr * 125 * total_len if tbr else None
    print(f"Downloading {fmt_ts(start)}-{fmt_ts(end)} as {len(pieces)} pieces at the same time...")
    for p in pieces:
        p.start()

    history: deque[tuple[float, int]] = deque(maxlen=20)
    last_draw = 0.0
    try:
        while not all(p.done for p in pieces):
            time.sleep(0.25)
            for p in pieces:
                if p.done:
                    continue
                p.pump()
                problem = None
                if p.eof and p.proc.poll() is not None:
                    if p.proc.returncode == 0:
                        try:
                            path = download.finished_file(p.folder, "piece")
                            want = p.spec["end"] - p.spec["start"]
                            got = probe(path)["duration"]
                            if got < want - 1.0:
                                problem = f"came out short ({got:.1f} of {want:.1f} s)"
                            else:
                                p.done, p.path, p.final_bytes = True, path, path.stat().st_size
                        except ClipperError as e:
                            problem = str(e).splitlines()[0]
                    else:
                        problem = "yt-dlp failed: " + (p.tail[-1] if p.tail else f"exit code {p.proc.returncode}")
                elif time.monotonic() - p.last_change > PIECE_STALL_SECONDS:
                    p.kill()
                    problem = f"no progress for {PIECE_STALL_SECONDS} s"
                if problem:
                    sys.stdout.write("\n")
                    if p.tries >= PIECE_ATTEMPTS:
                        raise ClipperError(
                            f"Piece {p.spec['index'] + 1} ({fmt_ts(p.spec['start'])}-{fmt_ts(p.spec['end'])}) "
                            f"failed {PIECE_ATTEMPTS} times: {problem}\n" + "\n".join(list(p.tail)[-5:]) +
                            "\nRun the same command again, or use --full-download.")
                    print(f"  ! piece {p.spec['index'] + 1}: {problem} - restarting it "
                          f"(try {p.tries + 1}/{PIECE_ATTEMPTS})")
                    p.start()
            now = time.monotonic()
            got = sum(p.final_bytes if p.done else p.size for p in pieces)
            history.append((now, got))
            if now - last_draw >= 0.5 or all(p.done for p in pieces):
                last_draw = now
                t0, b0 = history[0]
                speed = (got - b0) / (now - t0) if now - t0 > 0.5 else None
                eta = (estimate - got) / speed if estimate and speed and estimate > got else None
                done = sum(p.done for p in pieces)
                line = (f"  pieces {done}/{len(pieces)} done " +
                        download.format_progress(got, estimate, speed, eta).strip())
                sys.stdout.write("\r  " + line.strip().ljust(70))
                sys.stdout.flush()
        sys.stdout.write("\n")
    finally:
        for p in pieces:
            if not p.done:
                p.kill()
    return [dict(p.spec, path=p.path) for p in pieces]


def fetch_youtube_section(info: dict, start: float, end: float, work: Path, out: Path,
                          n: int = PIECES) -> float:
    pieces = download_parallel(info, start, end, work, n)
    return join_pieces(pieces, out, end)
