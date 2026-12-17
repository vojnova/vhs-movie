#!/usr/bin/env python3
"""
vhs_movie.py - Turn a big folder of phone clips into one continuous
VHS-style movie with a running date/time stamp (e.g. "24 AUG 2026 11:53").

The stamp is NOT the file's date. It starts at the moment each clip began
recording and ticks forward minute by minute as the clip plays.

Requires: Python 3.8+ and ffmpeg/ffprobe (with libass, which standard builds have).

Examples:
  python vhs_movie.py /path/to/clips --dry-run          # just list order + times
  python vhs_movie.py /path/to/clips -o baby.mp4        # make the movie
  python vhs_movie.py /path/to/clips -o baby.mp4 --day-cards --tz Europe/Sofia
"""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".mkv", ".avi", ".mts", ".m2ts", ".mpg", ".mpeg", ".webm"}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
FPS = 30


# ----------------------------------------------------------------- helpers
def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def probe(path):
    r = run(["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def parse_iso(s):
    s = s.strip().replace("Z", "+00:00")
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


FILENAME_RE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})[-_ T]?(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})")


def get_start(path, info, tz):
    """Return (naive local start datetime, source label)."""
    tags = {}
    for k, v in (info.get("format", {}).get("tags") or {}).items():
        tags[k.lower()] = v

    # 1) iPhone: local time with offset, exactly when recording began
    v = tags.get("com.apple.quicktime.creationdate")
    if v:
        dt = parse_iso(v)
        if dt:
            return dt.replace(tzinfo=None), "apple-local"

    # 2) Container creation_time (usually UTC) -> convert to local time
    v = tags.get("creation_time")
    if v:
        dt = parse_iso(v)
        if dt and dt.year >= 2000:
            if dt.tzinfo is None:
                return dt, "creation_time"
            local = dt.astimezone(tz) if tz else dt.astimezone()
            return local.replace(tzinfo=None), "creation_time"

    # 3) Date/time in the file name (VID_20260824_115300.mp4, etc.)
    m = FILENAME_RE.search(path.stem)
    if m:
        try:
            return datetime(*map(int, m.groups())), "filename"
        except ValueError:
            pass

    # 4) Last resort: file modified time minus duration (mtime = end of recording)
    dur = float(info.get("format", {}).get("duration") or 0)
    dt = datetime.fromtimestamp(path.stat().st_mtime) - timedelta(seconds=dur)
    return dt, "file-mtime"


def has_audio(info):
    return any(s.get("codec_type") == "audio" for s in info.get("streams", []))


def ass_time(t):
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def esc(p):
    """Escape a path for use inside an ffmpeg filter argument."""
    return str(p).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def make_formatter(use_12h):
    def fmt(dt):
        if use_12h:
            t = dt.strftime("%I:%M %p")
        else:
            t = dt.strftime("%H:%M")
        return f"{dt.day:02d} {MONTHS[dt.month - 1]} {dt.year} {t}"
    return fmt


def ass_header(W, H, font, size, align, margin, outline, shadow):
    return (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {W}\nPlayResY: {H}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
        f"0,0,0,0,100,100,1,0,1,{outline},{shadow},{align},{margin},{margin},{margin},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )


def stamp_events(start, dur, fmt):
    """One subtitle event per displayed minute, switching exactly when the real minute changes."""
    events, t = [], 0.0
    while t < dur - 0.001:
        cur = start + timedelta(seconds=t + 0.001)
        nxt = t + (60 - cur.second - cur.microsecond / 1e6)
        end = min(nxt, dur)
        if end <= t:
            break
        events.append((t, end, fmt(cur)))
        t = nxt
    return events


# ----------------------------------------------------------------- encoding
def video_encode_args(args):
    if args.encoder == "libx264":
        return ["-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf)]
    return ["-c:v", args.encoder, "-b:v", args.bitrate]


def fade_filters(dur, d):
    if dur < 2 * d + 0.2:
        return "", ""
    v = f",fade=t=in:st=0:d={d},fade=t=out:st={dur - d:.3f}:d={d}"
    a = f"afade=t=in:st=0:d={d},afade=t=out:st={dur - d:.3f}:d={d}"
    return v, a


def render_clip(src, info, start, out, work, args, fmt):
    W, H = args.width, args.height
    dur = float(info["format"]["duration"])
    size = int(H * args.font_scale)
    align = {"br": 3, "bl": 1, "tr": 9, "tl": 7}[args.corner]
    margin = int(H * 0.05)

    ass = work / (out.stem + ".ass")
    with open(ass, "w", encoding="utf-8") as f:
        f.write(ass_header(W, H, args.font, size, align, margin, 2, 2))
        for s, e, text in stamp_events(start, dur, fmt):
            f.write(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Default,,0,0,0,,{text}\n")

    vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
          f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={FPS},format=yuv420p")
    if not args.no_look:
        # soft, slightly noisy, saturated "tape" look
        vf += ",gblur=sigma=0.7,noise=alls=9:allf=t,eq=saturation=1.2:contrast=1.06:brightness=0.01"
        vf += ",rgbashift=rh=2:bh=-2"
    sub = f"subtitles=filename='{esc(ass)}'"
    if args.fontsdir:
        sub += f":fontsdir='{esc(args.fontsdir)}'"
    vf += "," + sub
    fv, fa = fade_filters(dur, args.fade)
    vf += fv

    audio = has_audio(info)
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
    if not audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    cmd += ["-map", "0:v:0", "-map", "0:a:0" if audio else "1:a:0",
            "-vf", vf]
    if fa:
        cmd += ["-af", fa]
    cmd += ["-t", f"{dur:.3f}", "-r", str(FPS), "-pix_fmt", "yuv420p"]
    cmd += video_encode_args(args)
    cmd += ["-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", str(out)]
    r = run(cmd)
    ass.unlink(missing_ok=True)
    return r.returncode == 0, r.stderr


def render_day_card(date, out, work, args):
    W, H = args.width, args.height
    ass = work / (out.stem + ".ass")
    text = f"{date.day:02d} {MONTHS[date.month - 1]} {date.year}"
    with open(ass, "w", encoding="utf-8") as f:
        f.write(ass_header(W, H, args.font, int(H * 0.09), 5, 0, 2, 3))
        f.write(f"Dialogue: 0,{ass_time(0)},{ass_time(args.card_seconds)},Default,,0,0,0,,{text}\n")
    sub = f"subtitles=filename='{esc(ass)}'"
    if args.fontsdir:
        sub += f":fontsdir='{esc(args.fontsdir)}'"
    d = args.card_seconds
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r={FPS}:d={d}",
           "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
           "-vf", f"format=yuv420p,{sub}", "-t", str(d), "-pix_fmt", "yuv420p"]
    cmd += video_encode_args(args)
    cmd += ["-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", str(out)]
    r = run(cmd)
    ass.unlink(missing_ok=True)
    return r.returncode == 0


# ----------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Build a VHS-style movie with running timestamps.")
    ap.add_argument("folder", help="Folder with video clips (searched recursively)")
    ap.add_argument("-o", "--output", default="vhs_movie.mp4")
    ap.add_argument("--dry-run", action="store_true", help="List clips in order with detected start times, then stop")
    ap.add_argument("--from-date", help="Only clips on/after this date (YYYY-MM-DD)")
    ap.add_argument("--to-date", help="Only clips on/before this date (YYYY-MM-DD)")
    ap.add_argument("--tz", help="Timezone for converting UTC metadata, e.g. Europe/Sofia (default: this computer's)")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--corner", choices=["br", "bl", "tr", "tl"], default="br", help="Timestamp corner (default bottom-right)")
    ap.add_argument("--12h", dest="h12", action="store_true", help="Use 12-hour clock with AM/PM")
    ap.add_argument("--font", default="Courier New", help='Font name, e.g. "VCR OSD Mono"')
    ap.add_argument("--fontsdir", help="Folder containing a custom .ttf font")
    ap.add_argument("--font-scale", type=float, default=0.05, help="Font size as fraction of video height")
    ap.add_argument("--fade", type=float, default=0.4, help="Fade-through-black seconds at clip edges (0 = hard cuts)")
    ap.add_argument("--day-cards", action="store_true", help="Insert a short black title card with the date when the day changes")
    ap.add_argument("--card-seconds", type=float, default=2.0)
    ap.add_argument("--no-look", action="store_true", help="Disable the soft/noisy VHS image look")
    ap.add_argument("--encoder", default="libx264", help="e.g. libx264, h264_nvenc, h264_videotoolbox")
    ap.add_argument("--crf", type=int, default=21)
    ap.add_argument("--preset", default="veryfast")
    ap.add_argument("--bitrate", default="8M", help="Used for non-libx264 encoders")
    ap.add_argument("--work-dir", default=None, help="Cache folder for processed clips (lets you resume)")
    args = ap.parse_args()

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"ERROR: {tool} not found. Install ffmpeg first (https://ffmpeg.org/download.html).")

    tz = None
    if args.tz:
        if not ZoneInfo:
            sys.exit("--tz needs Python 3.9+")
        tz = ZoneInfo(args.tz)

    folder = Path(args.folder).expanduser().resolve()
    files = sorted(p for p in folder.rglob("*") if p.suffix.lower() in EXTS and p.is_file())
    if not files:
        sys.exit("No video files found.")

    print(f"Scanning {len(files)} files...")
    clips = []
    for p in files:
        info = probe(p)
        if not info or not any(s.get("codec_type") == "video" for s in info.get("streams", [])):
            print(f"  skip (unreadable): {p.name}")
            continue
        if not float(info.get("format", {}).get("duration") or 0) > 0:
            print(f"  skip (no duration): {p.name}")
            continue
        start, source = get_start(p, info, tz)
        clips.append((start, p, info, source))

    if args.from_date:
        d = datetime.strptime(args.from_date, "%Y-%m-%d")
        clips = [c for c in clips if c[0] >= d]
    if args.to_date:
        d = datetime.strptime(args.to_date, "%Y-%m-%d") + timedelta(days=1)
        clips = [c for c in clips if c[0] < d]

    clips.sort(key=lambda c: (c[0], c[1].name))
    fmt = make_formatter(args.h12)
    total = sum(float(c[2]["format"]["duration"]) for c in clips)
    print(f"{len(clips)} clips, total running time {timedelta(seconds=int(total))}\n")

    if args.dry_run:
        for start, p, info, source in clips:
            dur = float(info["format"]["duration"])
            print(f"{fmt(start)}  {dur:7.1f}s  [{source:12}]  {p.relative_to(folder)}")
        weak = sum(1 for c in clips if c[3] == "file-mtime")
        if weak:
            print(f"\nNote: {weak} clip(s) had no recording metadata; their time was guessed from the file date.")
        return

    work = Path(args.work_dir).expanduser().resolve() if args.work_dir else folder / "_vhs_work"
    work.mkdir(parents=True, exist_ok=True)

    settings = f"{args.width}{args.height}{args.corner}{args.h12}{args.font}{args.font_scale}" \
               f"{args.fade}{args.no_look}{args.encoder}{args.crf}{args.preset}{args.bitrate}{args.fontsdir}"
    parts, last_date = [], None
    for i, (start, p, info, source) in enumerate(clips, 1):
        if args.day_cards and start.date() != last_date:
            card = work / f"card_{start.date()}_{hashlib.md5(settings.encode()).hexdigest()[:8]}.mp4"
            if not card.exists():
                render_day_card(start, card, work, args)
            if card.exists():
                parts.append(card)
        last_date = start.date()

        st = p.stat()
        key = hashlib.md5(f"{p}|{st.st_size}|{st.st_mtime}|{start}|{settings}".encode()).hexdigest()[:16]
        out = work / f"clip_{key}.mp4"
        if out.exists():
            print(f"[{i}/{len(clips)}] cached  {p.name}")
            parts.append(out)
            continue
        print(f"[{i}/{len(clips)}] {fmt(start)}  {p.name}")
        ok, err = render_clip(p, info, start, out, work, args, fmt)
        if ok:
            parts.append(out)
        else:
            out.unlink(missing_ok=True)
            print(f"   FAILED, skipped. ffmpeg said:\n{err[-600:]}")

    if not parts:
        sys.exit("Nothing was rendered.")

    listfile = work / "concat.txt"
    with open(listfile, "w", encoding="utf-8") as f:
        for part in parts:
            f.write("file '" + part.as_posix().replace("'", "'\\''") + "'\n")

    print("\nJoining everything into the final movie...")
    r = run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listfile),
             "-c", "copy", "-movflags", "+faststart", args.output])
    if r.returncode != 0:
        sys.exit("Join failed:\n" + r.stderr[-800:])
    print(f"Done: {Path(args.output).resolve()}")
    print(f"You can delete the cache folder when happy: {work}")


if __name__ == "__main__":
    main()
