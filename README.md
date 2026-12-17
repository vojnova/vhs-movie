
# VHS Movie script

## What it does

- Finds every video in a folder (including subfolders) and sorts them by when they were recorded.
- Gets each clip's start time from its metadata: iPhone local time, then the container creation time converted to your timezone, then a date in the filename like *VID_20260824_115300*. As a last resort it uses the file date minus the clip length.
- Burns a white stamp like *24 AUG 2026 11:53* into the bottom-right corner. It starts at the clip's real start time and the minute changes at the right moment as the clip plays, so a 4-minute clip will show 4 different minutes. There are no seconds.
- Gives the picture a soft, slightly noisy, saturated tape look, with a short fade through black between clips.
- Optionally inserts a black title card with the date whenever the day changes (`--day-cards`).
- Joins everything into one MP4. Each processed clip is cached, so if it stops halfway you can re-run it and it carries on.

## Setup

- Install Python 3 and ffmpeg (Windows: `winget install ffmpeg`; Mac: `brew install ffmpeg`; Linux: `apt install ffmpeg`).
- Optional but worth it: use the VCR OSD Mono, the classic camcorder font - the .ttf is available in the project (use it with `--font "VCR OSD Mono" --fontsdir /path/to/folder`).

## Usage

### 1. Check order and detected times first (fast, creates nothing)
```
python vhs_movie.py /path/to/clips --dry-run
```

### 2. Build it
```
python vhs_movie.py /path/to/clips -o baby.mp4 --day-cards --tz Europe/Sofia \
    --font "VCR OSD Mono" --fontsdir /path/to/fontfolder
```    

### Tips

- Always run `--dry-run` first. It prints each clip's detected time and where it came from. Clips marked *file-mtime* had no real recording metadata, so their time is a guess.
- Videos that were sent through WhatsApp, Telegram or similar usually lose their metadata. Their timestamps may then be wrong or come from the filename.
- If times look shifted by a few hours, adjust `--tz`. Some Android phones store local time labelled as UTC.
- Test on small period first with `--from-date 2026-08-01 --to-date 2026-08-31`. I'd suggest making one movie per 1-2 hours, since that is easier to rewatch and share than one 40-hour file.
- For faster encoding, use `--encoder h264_nvenc` (Nvidia) or `--encoder h264_videotoolbox` (Mac).
- Other options: `--12h`, `--corner tl`, `--no-look` (clean image), `--fade 0` (hard cuts like a camcorder) and `--font-scale`.
- Don't delete your originals until you've watched the result and are happy with it.