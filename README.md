# clipper

Free, local tool that turns streamer VODs (Twitch, Kick, YouTube) into vertical **9:16 clips**
(1080x1920) for Instagram Reels and YouTube Shorts, with:

- a **hook** at the top (bold white text, black outline, max 2 lines), and
- **word-by-word captions** (2-4 words at a time, current word in yellow).

It runs in three steps so you can check each one:

```
1. fetch   ->  download + transcribe        ->  jobs/<job_id>/transcript.txt
2. (you)   ->  paste transcript into Claude ->  jobs/<job_id>/moments.json
3. cut     ->  render the clips             ->  jobs/<job_id>/clips/01_<name>.mp4
```

---

## Windows setup (once)

Open **PowerShell** or **Windows Terminal** and install the tools with winget:

```bash
winget install -e --id Python.Python.3.11
```

```bash
winget install -e --id Gyan.FFmpeg
```

```bash
winget install -e --id Git.Git
```

**Close the terminal and open a new one** (so `python`, `ffmpeg` and `git` are on the PATH), then check:

```bash
python --version
```

```bash
ffmpeg -version
```

Get the code and install the Python packages (a virtual environment keeps them separate):

```bash
git clone https://github.com/sidcodes77sys/clipper.git
```

```bash
cd clipper
```

```bash
python -m venv .venv
```

```bash
.venv\Scripts\activate
```

```bash
python -m pip install -r requirements.txt
```

Next time, just `cd clipper` and run `.venv\Scripts\activate` before using it.

> The first `fetch` downloads the Whisper "small" model (~500 MB) from huggingface.co. After that it works offline.
> If downloads from a site start failing, update yt-dlp: `python -m pip install -U yt-dlp`

---

## Step 1 - fetch: download and transcribe

```bash
python clipper.py fetch "https://www.twitch.tv/videos/1234567890" --start 01:20:00 --end 01:50:00
```

- `--start` / `--end` (HH:MM:SS) download only that part of the VOD. Strongly recommended: a 30-minute
  section transcribes in roughly 5-15 minutes on a laptop CPU; a whole 6-hour VOD takes hours.
- Leave them out to grab the whole VOD.
- `--job kai_dec07` names the job folder (default: date + time, e.g. `20261207_153012_vod`).
- You can also pass a video file that's already on your PC instead of a URL.
- `--language en` skips language detection; `--model medium` is more accurate but slower.

It creates `jobs/<job_id>/`:

| file | what |
|---|---|
| `video.mp4` | the video (720p max) |
| `words.json` | every word with start/end time in seconds |
| `transcript.txt` | one line per ~10 s, like `[01:20:31] no way he just did that...` |
| `job.json` | source URL, title, and the section offset |

**All times are VOD times** (what you see on Twitch/YouTube), even if you only downloaded a section.
`transcript.txt`, `moments.json` and `frame --at` all use the same clock.

If transcription fails (e.g. no internet for the model download), the video is kept. Re-run the same
command with `--job <job_id>` to redo only the transcription.

## Step 2 - pick moments with Claude

Open `transcript.txt`, paste it into a Claude chat with a prompt like this:

```
Here's a transcript of a stream (format: [HH:MM:SS] text). Find the 5 best moments for
Instagram Reels / YouTube Shorts: funny, hype, rage, wholesome, or a great story. Each clip
20-60 seconds, starting right before the action and ending after the payoff.
For each, write a short hook (max ~8 words, lowercase casual, the kind of thing that stops
the scroll) and a title. Answer ONLY with JSON in this exact format:

[{"start":"00:12:31","end":"00:12:58","hook":"kai was NOT ready for this","title":"..."}]
```

Save Claude's answer as **`jobs/<job_id>/moments.json`**. Format (copy this):

```json
[
  {"start": "00:12:31", "end": "00:12:58", "hook": "kai was NOT ready for this", "title": "Kai gets jumpscared"},
  {"start": "01:05:10", "end": "01:05:44", "hook": "chat called it 5 minutes ago", "title": "The prediction"}
]
```

- `start`, `end`: required, `HH:MM:SS` (`MM:SS` and `HH:MM:SS.5` also work).
- `hook`: the text at the top of the clip. `title`: for the file name and `captions.txt` (defaults to the hook).
- If you paste the whole reply including the ` ```json ` fence, that's fine too.

## Step 3 - cut: render the clips

```bash
python clipper.py cut 20261207_153012_vod --layout full
```

```bash
python clipper.py cut 20261207_153012_vod --layout example_streamer
```

Layouts:

- `--layout full`: the whole frame, centre-cropped and zoomed to fill 9:16. Works for any stream,
  no setup.
- `--layout <preset name>`: facecam layout using that streamer's entry in `presets.json`: facecam
  scaled into the top 40%, gameplay in the bottom 60%.
- `--layout facecam`: same as above with the preset called `default` (or `--preset <name>`).

Other options: `--only 3` re-renders just moment #3; `--font "Impact"` changes the caption font
(default Arial Black, which ships with Windows).

Output:

- `jobs/<job_id>/clips/01_<title>.mp4`, `02_...`: 1080x1920, H.264 (`-preset veryfast`), AAC audio.
- `jobs/<job_id>/clips/captions.txt`: each clip's hook and title, to copy into your post.
- `jobs/<job_id>/clips/work/*.ass`: the subtitle files (handy if you want to tweak one in Aegisub).

---

## Setting up a facecam preset

1. Save a frame where the facecam is visible:

   ```bash
   python clipper.py frame 20261207_153012_vod --at 01:22:10
   ```

   This writes `frame_01-22-10.png` and `frame_01-22-10_grid.png` into the job folder, and prints
   the video size (e.g. `1280x720`). The grid has lines every 50 px and `x,y` labels every 100 px.

2. Open the grid image and read off the facecam's top-left corner (`x`, `y`) and its width/height
   (`w`, `h`). Do the same for the part of the gameplay you want in the bottom of the clip
   (it gets centre-cropped to fill, so a box roughly 3:4 or wider is good).

3. Add an entry to `presets.json`:

   ```json
   "kai": {
     "source_width": 1280,
     "source_height": 720,
     "facecam_height": 0.4,
     "facecam":  {"x": 960, "y": 500, "w": 320, "h": 220},
     "gameplay": {"x": 240, "y": 0,   "w": 800, "h": 720}
   }
   ```

   - `source_width` / `source_height`: the size of the video you measured on. If a later download
     is a different size (e.g. 1080p), the boxes are scaled automatically.
   - `facecam_height`: share of the 9:16 frame for the facecam (0.4 = top 40%).

4. Render with it: `python clipper.py cut <job_id> --layout kai`

---

## Troubleshooting

| message | fix |
|---|---|
| `ffmpeg was not found` | `winget install -e --id Gyan.FFmpeg`, then open a **new** terminal |
| `Bad --start: ...` / `Bad start of moment #2` | use `HH:MM:SS`, e.g. `01:05:09` |
| `moments.json not found` | save Claude's answer as `jobs/<job_id>/moments.json` |
| `Moment #1 starts at ..., outside the downloaded video` | times must be inside the section you fetched; copy them from `transcript.txt` |
| `The facecam box ... does not fit` | re-measure with the `frame` command |
| `Download failed` | check the URL; `python -m pip install -U yt-dlp`; sub-only VODs need you to be logged in and are not supported |

## Development

Tests use a generated test-pattern video and a fake transcript, so they need FFmpeg but no internet:

```bash
python -m pip install pytest
```

```bash
python -m pytest -q
```

Code layout: `clipper.py` (command line) and `cliplib/` with `fetch.py` (yt-dlp + faster-whisper),
`captions.py` (.ass hook + word captions), `layouts.py` (presets and FFmpeg filter graphs),
`cut.py` (rendering), `frame.py` (still frame + grid), `util.py` (timestamps, FFmpeg helpers).
