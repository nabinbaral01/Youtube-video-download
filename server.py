"""
4K Video Downloader — real backend.

Resolves and downloads video/audio streams with yt-dlp + ffmpeg, and serves the
single-page UI (index.html) from the same origin so it works on every device on
your network (phone, tablet, other PCs) with no CORS setup.

Run:
    python server.py
Then open the printed URL on any device on the same Wi-Fi/LAN.

LEGAL: Only download content you own or that is licensed for download.
"""

import os
import re
import glob
import html
import json
import uuid
import shutil
import tempfile
import threading
import subprocess
import ipaddress
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, send_file, jsonify, Response, after_this_request

import yt_dlp

# In-memory job registry for live progress. job_id -> dict of state.
JOBS = {}
JOBS_LOCK = threading.Lock()

# --------------------------------------------------------------------------- #
# ffmpeg location (installed via winget; not on PATH in some shells).
# We add it to PATH for this process and also pass it explicitly to yt-dlp.
# --------------------------------------------------------------------------- #
def _find_ffmpeg_dir():
    # 1) already on PATH?
    found = shutil.which("ffmpeg")
    if found:
        return os.path.dirname(found)
    # 2) common winget install location
    base = os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        "Microsoft", "WinGet", "Packages",
    )
    hits = glob.glob(os.path.join(base, "Gyan.FFmpeg*", "**", "ffmpeg.exe"), recursive=True)
    if hits:
        return os.path.dirname(hits[0])
    return None


FFMPEG_DIR = _find_ffmpeg_dir()
if FFMPEG_DIR:
    os.environ["PATH"] = FFMPEG_DIR + os.pathsep + os.environ.get("PATH", "")
FFMPEG_EXE = os.path.join(FFMPEG_DIR, "ffmpeg.exe") if FFMPEG_DIR else "ffmpeg"
FFPROBE_EXE = os.path.join(FFMPEG_DIR, "ffprobe.exe") if FFMPEG_DIR else "ffprobe"

HERE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=None)

# Standard quality rungs we expose when the source actually offers them.
VIDEO_RUNGS = [
    (2160, "2160p", "4K Ultra HD"),
    (1440, "1440p", "2K QHD"),
    (1080, "1080p", "Full HD"),
    (720,  "720p",  "HD"),
    (480,  "480p",  "SD"),
    (360,  "360p",  "Low"),
]


def human_size(num):
    if not num:
        return ""
    for unit in ["B", "KB", "MB", "GB"]:
        if num < 1024 or unit == "GB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (num, unit)
        num /= 1024.0


def fmt_duration(seconds):
    if not seconds:
        return ""
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return ("%d:%02d:%02d" % (h, m, s)) if h else ("%d:%02d" % (m, s))


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|]+', "", s or "video")
    return re.sub(r"\s+", " ", s).strip()[:80] or "video"


def parse_time(s):
    """Parse 'SS', 'M:SS', 'H:MM:SS' (or plain float seconds) → seconds, else None."""
    s = (s or "").strip()
    if not s:
        return None
    parts = s.split(":")
    if not all(re.fullmatch(r"\d+(\.\d+)?", p) for p in parts):
        return None
    sec = 0.0
    for p in parts:
        sec = sec * 60 + float(p)
    return sec


def base_ydl_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR
    return opts


def youtube_id(url):
    """Extract an 11-char YouTube video id from watch/shorts/youtu.be/embed URLs."""
    m = re.search(r"(?:v=|/shorts/|youtu\.be/|/embed/|/v/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


