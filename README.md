# clipper

Free, local tool that turns streamer VODs (Twitch, Kick, YouTube) into vertical **9:16 clips**
(1080x1920) for Instagram Reels and YouTube Shorts, with:

- a **hook** at the top (bold white text, black outline, max 2 lines), and
- **word-by-word captions** (2-4 words at a time, current word in yellow).

It runs in three steps so you can check each one:

```
1. fetch   ->  download + transcribe        ->  jobs/<job_id>/transcript.txt
2. (you)   ->  paste transcript into Claude ->  jobs/<job_id>/moments.json
   captions ->  (optional) fix wrong words   ->  jobs/<job_id>/captions/01.txt ...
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

- `--start` / `--end` (HH:MM:SS) keep only that part of the VOD. Strongly recommended: a 30-minute
  section transcribes in roughly 5-15 minutes on a laptop CPU; a whole 6-hour VOD takes hours.
- Leave them out to grab the whole VOD.
- `--job kai_dec07` names the job folder (default: date + time, e.g. `20261207_153012_vod`).
- You can also pass a video file that's already on your PC instead of a URL. With `--start/--end`
  the section is cut out of it without re-encoding (takes seconds).
- `--language en` skips language detection.
- **Noisy streams** (game audio, music, loud alerts behind the voice): `small` misses speech.
  - **`--model large-v3-turbo` is the most accurate option.** ~1.6 GB download and several times
    slower than `small` on a laptop CPU, so it's best on 15-30 minute sections.
  - `--model medium` is in between (~1.5 GB, roughly 2-3x slower than `small`).
- `--no-vad` turns the voice filter off (see below). Try it if speech is missing from the transcript.

### Transcription settings

- A voice-activity filter (VAD) skips silent stretches so Whisper doesn't invent text there. It's
  tuned to be gentle (threshold 0.2, only pauses of 1 s+ are cut, 0.4 s padding around speech), so
  quiet or music-covered talking is kept. `--no-vad` turns it off completely.
- Whisper does not condition on the previous text (`condition_on_previous_text=False`), which stops
  it skipping or looping over speech when there's music or game audio behind it.
- The settings used are saved in `job.json` under `transcription`.

To re-transcribe a job with other settings (the video is **not** downloaded again):

```bash
python clipper.py fetch "<same URL>" --job <job_id> --model large-v3-turbo --no-vad
```

### How downloading works

By default (`--fast-section`) fetch picks **720p, preferring 30 fps** (720p60 only if there's no 720p30;
H.264/AAC when available) and downloads with **8 parallel connections** using yt-dlp's own downloader:

- **VOD up to 3 hours**: the whole VOD is downloaded, then the section is cut out locally with
  FFmpeg stream copy (no re-encode, a few seconds).
- **VOD over 3 hours** (Twitch/Kick serve VODs as HLS segments): only the segments that cover your
  section are downloaded, then cut the same way. If a site doesn't allow that, it falls back to
  downloading the whole VOD.
- `-N 16` changes the number of parallel connections; `--keep-source` keeps the full download
  (`full_vod.mp4` in the job folder) so you can cut other sections from it later with
  `python clipper.py fetch jobs\<job_id>\full_vod.mp4 --start ... --end ...`.

While downloading you see one progress line:

```
  412.3 MB / ~1.9 GB   23.4 MB/s   ETA 00:01:05
```

**Stall check:** if no data arrives for 60 seconds, the download is stopped and started again
(up to 3 attempts). A download that comes out shorter than the VOD/section is retried the same way
and never used.

`--legacy-section` uses the old method instead (yt-dlp `--download-sections`, where FFmpeg pulls
the stream over a single connection - slow, about 1-2x real time). If it stalls, fetch switches to
the fast method automatically.

**Timestamps.** A cut without re-encoding has to start on a keyframe, so `video.mp4` begins on the
keyframe just before `--start` (usually 0-2 s earlier). fetch records that exact time, and **all
times stay VOD times** (what you see on Twitch/YouTube): `transcript.txt`, `words.json`,
`moments.json` and `frame --at` all use the same clock, even if you only downloaded a section.

It creates `jobs/<job_id>/`:

| file | what |
|---|---|
| `video.mp4` | the video (720p max) |
| `words.json` | every word with start/end time in seconds (VOD time) |
| `transcript.txt` | one line per ~10 s, like `[01:20:31] no way he just did that...` |
| `job.json` | source URL, title, and `offset` = VOD time of the first frame of `video.mp4` |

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

## Step 2b (optional) - review the captions

Fix wrong words before rendering:

```bash
python clipper.py captions 20261207_153012_vod
```

This writes one file per moment, `jobs/<job_id>/captions/01.txt`, `02.txt`, ... with every word
from `words.json` inside that moment, one per line, in VOD time:

```
# moment 01  01:22:31.00-01:22:58.00  kai was NOT ready for this
[01:22:31.20] no
[01:22:31.45] way
[01:22:31.80] bro
```

Open it in Notepad and:

- **fix a word**: change the text, keep the timestamp (`[01:22:31.80] bruh`)
- **remove words**: delete the lines, e.g. game/NPC dialogue you don't want captioned
- **add words**: add a line `[HH:MM:SS.ss] word`, or just type words on a line **without** a
  timestamp: they're spread evenly between the timed words before and after them. Several words on
  one timed line share the time until the next timed line the same way.
- lines starting with `#` are ignored; keep the lines in time order.

`cut` uses `captions/NN.txt` when it exists (it says "from captions/01.txt (edited)"), otherwise
`words.json` as before. Running `captions` again never overwrites files you've edited; use
`--force` (all moments) or `--force --only 3` to regenerate from `words.json`. If you change a
moment's times in `moments.json` afterwards, `cut` warns that the file is out of date.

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

## Missing captions? Run check

```bash
python clipper.py check 20261207_153012_vod
```

For each moment in `moments.json` it prints how many words `words.json` has inside it and every
stretch of more than 3 seconds with no words, and confirms that the captions include every word:

```
#01 01:22:31-01:22:58 (27s)  kai was NOT ready for this
     words: 61 (2.3/s)
     gap 01:22:40.120 - 01:22:45.900  (5.8s with no words)
     captions: every word is included
```

- **A gap where the streamer is talking** means Whisper missed that speech. Re-transcribe with
  `--model large-v3-turbo` and/or `--no-vad` (command above), then `check` again - or type the
  missing words into the moment's caption file (see Step 2b).
- **"words would be missing from the captions"** would mean the renderer dropped words. That should
  never happen (`cut` checks this for every clip too and prints a warning), so please report it.

Captions show 2-4 words at a time. Pauses up to 1.5 s keep the last words on screen; during longer
silences no caption is shown. Every word inside the moment, including words right at its start or
end, is shown at least briefly.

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
| streamer talks but no captions for a while | `python clipper.py check <job_id>`, then re-transcribe with `--model large-v3-turbo` / `--no-vad` (see "Missing captions?"), or type the missing words into `captions/NN.txt` |
| wrong words in the captions | `python clipper.py captions <job_id>`, edit `captions/NN.txt`, run `cut` again |
| `Unknown Whisper model` | check the spelling: `small`, `medium`, `large-v3-turbo` |
| `ffmpeg was not found` | `winget install -e --id Gyan.FFmpeg`, then open a **new** terminal |
| `Bad --start: ...` / `Bad start of moment #2` | use `HH:MM:SS`, e.g. `01:05:09` |
| `moments.json not found` | save Claude's answer as `jobs/<job_id>/moments.json` |
| `Moment #1 starts at ..., outside the downloaded video` | times must be inside the section you fetched; copy them from `transcript.txt` |
| `The facecam box ... does not fit` | re-measure with the `frame` command |
| `Could not read the VOD` / `yt-dlp failed` | check the URL; `python -m pip install -U yt-dlp`; sub-only VODs need you to be logged in and are not supported |
| `No download progress for 60 s ... Gave up after 3 attempts` | connection problem; run the same command again. If one method keeps failing, try the other (`--legacy-section`), or `-N 4` |

## Development

Tests use a generated test-pattern video, a fake transcript and a local HLS server (which also
simulates a stalled segment), so they need FFmpeg but no internet:

```bash
python -m pip install pytest
```

```bash
python -m pytest -q
```

Code layout: `clipper.py` (command line) and `cliplib/` with `fetch.py` (fetch command + faster-whisper),
`download.py` (yt-dlp downloads, progress, stall check, keyframe-exact stream-copy cuts),
`captions.py` (.ass hook + word captions), `layouts.py` (presets and FFmpeg filter graphs),
`cut.py` (rendering), `review.py` (editable caption files), `check.py` (words/gaps per moment), `frame.py` (still frame + grid), `util.py` (timestamps, FFmpeg helpers).
