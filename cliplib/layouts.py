"""Presets (crop boxes per streamer) and the FFmpeg filter graphs for each layout."""
from __future__ import annotations

import json
from pathlib import Path

from .util import ROOT, ClipperError

OUT_W, OUT_H = 1080, 1920
PRESETS_FILE = ROOT / "presets.json"


def load_presets(path: Path = PRESETS_FILE) -> dict:
    if not path.exists():
        raise ClipperError(f"{path} not found. It holds the facecam/gameplay crop boxes; "
                           "see the README for the format.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ClipperError(f"{path} is not valid JSON (line {e.lineno}, column {e.colno}): {e.msg}")
    return {k: v for k, v in data.items() if not k.startswith("_")}


def resolve_layout(layout: str, preset_name: str | None, presets_path: Path = PRESETS_FILE) -> dict:
    """Turn --layout/--preset into {'layout': 'full'} or {'layout': 'facecam', ...preset}.

    --layout full              -> whole frame, centre-cropped to 9:16
    --layout facecam [--preset NAME]  -> facecam layout using preset NAME (default: "default")
    --layout NAME              -> facecam layout using preset NAME from presets.json
    """
    if layout == "full":
        return {"layout": "full"}
    presets = load_presets(presets_path)
    name = (preset_name or "default") if layout == "facecam" else layout
    if name not in presets:
        raise ClipperError(f"Preset '{name}' not found in {presets_path}. "
                           f"Available: full, facecam, {', '.join(presets) or '(none)'}")
    p = dict(presets[name])
    p.setdefault("layout", "facecam")
    p["name"] = name
    if p["layout"] == "facecam":
        for key in ("facecam", "gameplay"):
            box = p.get(key)
            if not isinstance(box, dict) or not all(k in box for k in ("x", "y", "w", "h")):
                raise ClipperError(f"Preset '{name}' needs a \"{key}\" box like "
                                   '{"x": 0, "y": 0, "w": 320, "h": 180}.')
    elif p["layout"] != "full":
        raise ClipperError(f"Preset '{name}' has unknown layout '{p['layout']}' (use facecam or full).")
    return p


def _even(n: float) -> int:
    return max(2, int(round(n / 2)) * 2)


def scaled_box(box: dict, preset: dict, src_w: int, src_h: int, label: str) -> tuple[int, int, int, int]:
    """Scale a preset box to this video's size (if the preset says which size it was measured on)
    and clamp it inside the frame."""
    sx = src_w / preset["source_width"] if preset.get("source_width") else 1.0
    sy = src_h / preset["source_height"] if preset.get("source_height") else 1.0
    x, y = int(box["x"] * sx), int(box["y"] * sy)
    w, h = _even(box["w"] * sx), _even(box["h"] * sy)
    if w < 16 or h < 16 or x >= src_w or y >= src_h or x < 0 or y < 0:
        raise ClipperError(
            f"The {label} box {box} does not fit the {src_w}x{src_h} video. "
            "Use 'python clipper.py frame <job_id> --at HH:MM:SS' to read the right coordinates."
        )
    w, h = min(w, (src_w - x) // 2 * 2), min(h, (src_h - y) // 2 * 2)
    return x, y, w, h


def fill(w: int, h: int) -> str:
    """Scale to cover w x h, then centre-crop to exactly w x h."""
    return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"


def filter_graph(preset: dict, src_w: int, src_h: int, ass_name: str) -> str:
    """Filter graph producing [v] at 1080x1920 with subtitles burned in."""
    subs = f"subtitles=filename={ass_name}"
    if preset["layout"] == "full":
        return f"[0:v]{fill(OUT_W, OUT_H)},{subs}[v]"
    top_h = _even(OUT_H * float(preset.get("facecam_height", 0.4)))
    bot_h = OUT_H - top_h
    fx, fy, fw, fh = scaled_box(preset["facecam"], preset, src_w, src_h, "facecam")
    gx, gy, gw, gh = scaled_box(preset["gameplay"], preset, src_w, src_h, "gameplay")
    return (
        "[0:v]split=2[cam][game];"
        f"[cam]crop={fw}:{fh}:{fx}:{fy},{fill(OUT_W, top_h)}[top];"
        f"[game]crop={gw}:{gh}:{gx}:{gy},{fill(OUT_W, bot_h)}[bot];"
        f"[top][bot]vstack=inputs=2,{subs}[v]"
    )
