"""Save a still frame plus a copy with a labelled pixel grid, to measure crop boxes."""
from __future__ import annotations

from pathlib import Path

from .util import ClipperError, fmt_ts, load_job_meta, probe, require_tool, run


def draw_grid(src: Path, dst: Path, step: int = 50) -> None:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise ClipperError("Pillow is not installed. Run:  pip install -r requirements.txt")
    img = Image.open(src).convert("RGB")
    w, h = img.size
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    try:
        font = ImageFont.load_default(size=14)
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    for x in range(0, w, step):
        major = x % (step * 2) == 0
        d.line([(x, 0), (x, h)], fill=(255, 255, 0, 170) if major else (0, 255, 255, 90), width=1)
    for y in range(0, h, step):
        major = y % (step * 2) == 0
        d.line([(0, y), (w, y)], fill=(255, 255, 0, 170) if major else (0, 255, 255, 90), width=1)
    for x in range(0, w, step * 2):
        for y in range(0, h, step * 2):
            label = f"{x},{y}"
            d.rectangle(d.textbbox((x + 2, y + 2), label, font=font), fill=(0, 0, 0, 170))
            d.text((x + 2, y + 2), label, fill=(255, 255, 255, 255), font=font)
    Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB").save(dst)


def cmd_frame(job: Path, at: float) -> tuple[Path, Path]:
    require_tool("ffmpeg")
    video = job / "video.mp4"
    if not video.exists():
        raise ClipperError(f"{video} is missing. Run 'fetch' first.")
    offset = float(load_job_meta(job).get("offset", 0.0))
    info = probe(video)
    t = at - offset
    if t < 0 or t >= info["duration"]:
        raise ClipperError(f"--at {fmt_ts(at)} is outside the video "
                           f"({fmt_ts(offset)} - {fmt_ts(offset + info['duration'])}).")
    tag = fmt_ts(at).replace(":", "-")
    frame = job / f"frame_{tag}.png"
    grid = job / f"frame_{tag}_grid.png"
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.3f}",
         "-i", str(video), "-frames:v", "1", str(frame)], "Grabbing frame")
    draw_grid(frame, grid)
    print(f"Video size: {info['width']}x{info['height']} "
          f"(put this in presets.json as source_width/source_height)")
    print(f"Frame: {frame}\nGrid:  {grid}")
    print("Read the top-left corner (x, y) and the width/height of the facecam and the gameplay\n"
          "area off the grid (lines every 50 px, labels every 100 px), then edit presets.json.")
    return frame, grid
