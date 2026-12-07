#!/usr/bin/env python
"""clipper - turn streamer VODs into vertical 9:16 clips with hooks and captions.

  python clipper.py fetch <VOD_URL or video file> [--start HH:MM:SS --end HH:MM:SS] [--legacy-section]
  python clipper.py captions <job_id>      (optional: edit captions/NN.txt before cut)
  python clipper.py cut   <job_id> --layout full|facecam|<preset> [--preset NAME] [--only N]
  python clipper.py check <job_id>
  python clipper.py frame <job_id> --at HH:MM:SS
"""
from __future__ import annotations

import argparse
import sys

from cliplib.util import ClipperError, job_dir, parse_ts


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="clipper.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    f = sub.add_parser("fetch", help="download a VOD (or part of it) and transcribe it")
    f.add_argument("source", help="Twitch/Kick/YouTube URL, or a video file on disk")
    f.add_argument("--start", help="only download from here (HH:MM:SS)")
    f.add_argument("--end", help="only download up to here (HH:MM:SS)")
    f.add_argument("--job", help="job folder name (default: date_time_name)")
    f.add_argument("--model", default="small",
                   help="Whisper model: small (default, fast), medium, or large-v3-turbo "
                        "(most accurate with game audio/music, slower)")
    f.add_argument("--no-vad", dest="vad", action="store_false",
                   help="turn the voice-activity filter off (try this if speech is missing)")
    f.add_argument("--language", help="force a language code, e.g. en (default: auto-detect)")
    m = f.add_mutually_exclusive_group()
    m.add_argument("--fast-section", dest="method", action="store_const", const="fast",
                   help="(default) download with 8 parallel connections, then cut the section "
                        "locally without re-encoding")
    m.add_argument("--legacy-section", dest="method", action="store_const", const="legacy",
                   help="old method: yt-dlp --download-sections (one slow connection); "
                        "switches to the fast method if it stalls")
    f.set_defaults(method="fast")
    f.add_argument("-N", "--connections", type=int, default=8,
                   help="parallel downloads: connections, or YouTube section pieces (default: 8)")
    f.add_argument("--full-download", action="store_true",
                   help="download the whole VOD and cut the section locally (any site), instead of "
                        "YouTube parallel pieces / Twitch-Kick segment download")
    f.add_argument("--keep-source", action="store_true",
                   help="keep the full downloaded VOD (full_vod.mp4) after cutting a section")

    c = sub.add_parser("cut", help="render the moments in moments.json as vertical clips")
    c.add_argument("job_id")
    c.add_argument("--layout", default="full",
                   help="'full', 'facecam', or the name of a preset in presets.json (default: full)")
    c.add_argument("--preset", help="preset to use with --layout facecam (default: 'default')")
    c.add_argument("--only", type=int, help="render only moment number N (1 = first)")
    c.add_argument("--font", default="Arial Black", help="font for hook and captions")
    c.add_argument("--flash", action="store_true",
                   help="2-frame white flash at each jump cut (default: plain hard cut)")
    c.add_argument("--trim-silence", action="store_true",
                   help="cut out pauses over 2.5 s with no words (keeps 0.4 s around words)")

    cp = sub.add_parser("captions", help="write editable caption files (captions/NN.txt) per moment")
    cp.add_argument("job_id")
    cp.add_argument("--force", action="store_true",
                    help="overwrite existing captions/NN.txt (your edits are lost)")
    cp.add_argument("--only", type=int, help="only moment number N")

    ch = sub.add_parser("check", help="count words per moment and show gaps (missed speech?)")
    ch.add_argument("job_id")

    fr = sub.add_parser("frame", help="save a still frame + pixel grid to measure crop boxes")
    fr.add_argument("job_id")
    fr.add_argument("--at", required=True, help="time in the VOD (HH:MM:SS, as in transcript.txt)")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:  # never crash on emoji in titles when the Windows console isn't UTF-8
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        if args.command == "fetch":
            from cliplib.fetch import cmd_fetch
            start = parse_ts(args.start, "--start") if args.start else None
            end = parse_ts(args.end, "--end") if args.end else None
            cmd_fetch(args.source, start, end, args.job, args.model, args.language,
                      args.method, max(1, args.connections), args.keep_source, args.vad,
                      args.full_download)
        elif args.command == "cut":
            from cliplib.cut import cmd_cut
            from cliplib.layouts import resolve_layout
            job = job_dir(args.job_id)
            preset = resolve_layout(args.layout, args.preset)
            cmd_cut(job, preset, args.only, args.font, args.flash, args.trim_silence)
        elif args.command == "captions":
            from cliplib.review import cmd_captions
            cmd_captions(job_dir(args.job_id), args.force, args.only)
        elif args.command == "check":
            from cliplib.check import cmd_check
            cmd_check(job_dir(args.job_id))
        elif args.command == "frame":
            from cliplib.frame import cmd_frame
            cmd_frame(job_dir(args.job_id), parse_ts(args.at, "--at"))
    except ClipperError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
