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
import time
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


def base_ydl_opts(all_audio=False):
    """Shared yt-dlp options.

    all_audio=True additionally asks YouTube's iOS player for the full audio
    track list. YouTube only hands the alternate/dubbed tracks to some clients —
    the ones that answer by default return the single default track — and those
    extra streams come back flagged "MISSING POT" (no proof-of-origin token), so
    they must be opted into explicitly. Used when enumerating tracks and when a
    specific language was picked; the plain path is left untouched.
    """
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    if all_audio:
        opts["extractor_args"] = {"youtube": {
            "player_client": ["default", "ios"],
            "formats": ["missing_pot"],
        }}
    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR
    return opts


def missing_pot(f):
    """True for streams YouTube served without a proof-of-origin token. They are
    fine to list, but a token-bearing stream is always the better download."""
    return "MISSING POT" in (f.get("format_note") or "")


# Human names for the audio-track language codes yt-dlp reports. Only a fallback:
# when the platform supplies its own track name (YouTube does) we prefer that.
LANG_NAMES = {
    "ar": "Arabic", "bn": "Bengali", "cs": "Czech", "da": "Danish", "de": "German",
    "el": "Greek", "en": "English", "es": "Spanish", "fa": "Persian", "fi": "Finnish",
    "fil": "Filipino", "fr": "French", "he": "Hebrew", "hi": "Hindi", "hu": "Hungarian",
    "id": "Indonesian", "it": "Italian", "ja": "Japanese", "ko": "Korean", "ms": "Malay",
    "nl": "Dutch", "no": "Norwegian", "pl": "Polish", "pt": "Portuguese", "ro": "Romanian",
    "ru": "Russian", "sv": "Swedish", "ta": "Tamil", "te": "Telugu", "th": "Thai",
    "tr": "Turkish", "uk": "Ukrainian", "ur": "Urdu", "vi": "Vietnamese", "zh": "Chinese",
}


def lang_name(code):
    """'es-US' -> 'Spanish (es-US)', 'hi' -> 'Hindi', unknown -> the code itself."""
    if not code:
        return "Original"
    base = re.split(r"[-_]", code)[0].lower()
    name = LANG_NAMES.get(base)
    if not name:
        return code
    return name if name.lower() == code.lower() or base == code.lower() else "%s (%s)" % (name, code)


def track_label(fmt, code):
    """A clean display name for one audio track.

    YouTube puts its own track name first in format_note, e.g.
    "English original (default), medium" or "Spanish (Latin America), low".
    We take that leading segment and strip the bookkeeping suffixes, falling
    back to a language-code lookup for platforms that don't label tracks.
    """
    note = (fmt.get("format_note") or "").split(", ")[0].strip()
    note = re.sub(r"\s*\(default\)\s*$", "", note).strip()
    note = re.sub(r"\s+original$", "", note, flags=re.I).strip()
    # A bare quality word ("low"/"medium") means there was no track name at all.
    if not note or note.lower() in ("low", "medium", "high", "ultralow"):
        return lang_name(code)
    return note


def audio_tracks_of(formats):
    """Group audio streams by language into the picker list for the UI.

    Videos with alternate/dubbed audio (YouTube's multi-language audio tracks)
    expose one audio stream per language. yt-dlp tags each with `language` and a
    `language_preference` of 10 (original), 5 (default) or -10 (descriptive).
    Returns [] when the video has only a single track — nothing to choose.
    """
    tracks = {}
    for f in formats:
        if f.get("acodec") in (None, "none") or f.get("vcodec") not in (None, "none"):
            continue
        code = f.get("language")
        if not code:
            continue
        pref = f.get("language_preference")
        pref = -1 if pref is None else pref
        size = f.get("filesize") or f.get("filesize_approx") or 0
        t = tracks.get(code)
        if t is None:
            tracks[code] = {
                "code": code,
                "label": track_label(f, code),
                "original": pref >= 10,
                "descriptive": pref <= -10 or code.endswith("-desc"),
                "default": pref == 5,
                "size": size,
            }
        else:
            # Keep the richest label and the largest stream size for the estimate.
            t["original"] = t["original"] or pref >= 10
            t["default"] = t["default"] or pref == 5
            t["size"] = max(t["size"], size)

    if len(tracks) < 2:
        return []

    out = sorted(
        tracks.values(),
        key=lambda t: (not t["original"], not t["default"], t["descriptive"], t["label"].lower()),
    )
    for t in out:
        if t["descriptive"] and "descriptive" not in t["label"].lower():
            t["label"] += " (descriptive)"
        if t["descriptive"]:
            t["note"] = "Audio description"
        elif t["original"]:
            t["note"] = "Original"
        elif t["default"]:
            t["note"] = "Default"
        else:
            t["note"] = "Dubbed"
        t["size_text"] = human_size(t["size"])
        t.pop("size", None)
    return out


def youtube_id(url):
    """Extract an 11-char YouTube video id from watch/shorts/youtu.be/embed URLs."""
    m = re.search(r"(?:v=|/shorts/|youtu\.be/|/embed/|/v/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def curate_thumbnails(info):
    """Distinct still thumbnails, largest first — one per underlying image.

    Sites like YouTube list the same picture many times as cropped CDN variants
    (e.g. hqdefault at 480×360, 336×188, 246×138 …). We dedupe by the base file
    path (ignoring the ?sqp crop query) and drop tiny ones so the gallery shows
    only genuinely different sizes.
    """
    seen_paths, seen_dims, out = set(), set(), []
    thumbs = info.get("thumbnails") or []
    for t in sorted(thumbs, key=lambda x: (x.get("width") or 0) * (x.get("height") or 0), reverse=True):
        u = t.get("url")
        if not u:
            continue
        w, h = t.get("width") or 0, t.get("height") or 0
        if not (w and h) or w < 320:          # need real dims; skip tiny crops
            continue
        base = u.split("?", 1)[0]
        if base in seen_paths or (w, h) in seen_dims:
            continue
        seen_paths.add(base)
        seen_dims.add((w, h))
        label = ("%d×%d" % (w, h)) if (w and h) else (t.get("id") or "thumb")
        out.append({"url": u, "label": label, "width": w, "height": h})
    return out


def is_safe_public_url(url):
    """Block non-http(s) and obvious internal/private targets (basic SSRF guard)."""
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = p.hostname.lower()
    if host in ("localhost",) or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
    except ValueError:
        pass  # hostname, not a literal IP — fine
    return True


def _probe_url(url):
    """Return content-length if the URL exists (HTTP 200), else None."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            if r.status == 200:
                return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return None
    return None


@app.route("/")
def index():
    return send_file(os.path.join(HERE, "index.html"))


@app.route("/config.js")
def config_js():
    # Served locally → same-origin API. On Vercel a static config.js (pointing at
    # the tunnel) is served instead, so the same index.html works in both places.
    return Response('window.API_BASE = "";\n', mimetype="application/javascript")


@app.after_request
def add_cors(resp):
    # Allow the Vercel-hosted frontend to call this tunneled backend cross-origin.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


@app.route("/api/info")
def api_info():
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify({"error": "No URL provided."}), 400

    try:
        with yt_dlp.YoutubeDL(base_ydl_opts(all_audio=True)) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:  # noqa: BLE001 - surface a clean message to the UI
        return jsonify({"error": "Couldn't resolve that link: " + str(e).splitlines()[-1][:200]}), 502

    if info.get("_type") == "playlist" and info.get("entries"):
        info = next((e for e in info["entries"] if e), info)

    formats = info.get("formats") or []

    # Best audio-only filesize, for an MP3/M4A size estimate, and to top up the
    # size of video-only streams (which need a separate audio track merged in).
    audio_only = [
        f for f in formats
        if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    best_audio_size = max(
        (f.get("filesize") or f.get("filesize_approx") or 0
         for f in audio_only if not missing_pot(f)),
        default=0,
    ) or max(
        (f.get("filesize") or f.get("filesize_approx") or 0 for f in audio_only),
        default=0,
    )

    # Group video streams by their *quality rung* (e.g. 1080, 2160) using the
    # platform's own label — NOT raw pixel height, which is wrong for ultrawide
    # (3840x1920 = "2160p") or vertical/Shorts (1080x1920 = "1080p") videos.
    def rung_of(f):
        m = re.search(r"(\d{3,4})p", f.get("format_note") or "")
        if m:
            return int(m.group(1))
        w, h = f.get("width") or 0, f.get("height") or 0
        if w and h:
            return round(w * 9 / 16) if w >= h else w  # landscape keys off width
        return h or 0

    by_rung = {}
    for f in formats:
        if f.get("vcodec") in (None, "none"):
            continue
        r = rung_of(f)
        if r:
            by_rung.setdefault(r, []).append(f)

    def _vc(f):
        return (f.get("vcodec") or "").lower()

    def is_h264(f):
        return _vc(f).startswith("avc") or "h264" in _vc(f)

    def is_hevc(f):
        return _vc(f).startswith(("hev", "hvc")) or "hevc" in _vc(f) or "h265" in _vc(f)

    def pick_best(cands):
        # Prefer H.264 (plays on every device/OS with no extra codec), then mp4
        # container; actively avoid HEVC/H.265 (needs a paid codec on Windows).
        # Only when no H.264 exists (e.g. YouTube 4K) do we fall back to AV1/VP9.
        # A token-bearing stream outranks all of that: listing the audio tracks
        # pulls in POT-less video streams too, and those are the least reliable.
        return sorted(cands, key=lambda f: (
            not missing_pot(f),
            is_h264(f),
            f.get("ext") == "mp4",
            not is_hevc(f),
            f.get("tbr") or 0,
        ))[-1]

    options = []
    for rung, label, note in VIDEO_RUNGS:
        if rung not in by_rung:
            continue
        best = pick_best(by_rung[rung])
        size = best.get("filesize") or best.get("filesize_approx") or 0
        # video-only stream → add an audio track's size for a realistic estimate
        if size and best.get("acodec") in (None, "none"):
            size += best_audio_size
        options.append({
            "sel": str(best.get("format_id")),
            "label": label,
            "note": "MP4 · " + note,
            "size": human_size(size),
            "type": "video",
            "k4": rung >= 2160,
            "ext": "mp4",
        })

    # Always offer audio extractions if the source has audio.
    if audio_only or any(f.get("acodec") not in (None, "none") for f in formats):
        options.append({
            "sel": "mp3", "label": "MP3", "note": "Audio · 192 kbps",
            "size": human_size(best_audio_size), "type": "audio", "k4": False, "ext": "mp3",
        })
        options.append({
            "sel": "m4a", "label": "M4A", "note": "Audio · best",
            "size": human_size(best_audio_size), "type": "audio", "k4": False, "ext": "m4a",
        })

    if not options:
        return jsonify({"error": "No downloadable formats found for that link."}), 422

    thumbs = curate_thumbnails(info)
    return jsonify({
        "title": info.get("title") or "Untitled",
        "channel": info.get("uploader") or info.get("channel") or "",
        "duration": fmt_duration(info.get("duration")),
        "duration_seconds": int(info.get("duration") or 0),
        "thumbnail": info.get("thumbnail") or (thumbs[0]["url"] if thumbs else ""),
        "formats": options,
        "thumbnails": thumbs,
        "video_id": info.get("id"),
        "youtube": (info.get("extractor_key") or "").lower().startswith("youtube"),
        "has_subs": bool((info.get("subtitles") or {}) or (info.get("automatic_captions") or {})),
        "audio_tracks": audio_tracks_of(formats),
    })


@app.route("/api/abthumbs")
def api_abthumbs():
    """YouTube A/B-test thumbnail variants (the creator's 'Test & Compare' set).

    Only the genuine designed variants are returned — maxres1/2/3 and the active
    maxresdefault. The hq1/2/3 'frames' are auto-generated stills from the video
    (effectively random) and are intentionally excluded.
    """
    url = (request.args.get("url") or "").strip()
    vid = youtube_id(url)
    if not vid:
        return jsonify({"video_id": None, "options": []})

    base = "https://i.ytimg.com/vi/%s/" % vid
    # The creator's tested designs live at maxres1/2/3. maxresdefault is just the
    # currently-active one (a re-encoded duplicate of the winner), so it's excluded.
    files = ["maxres1.jpg", "maxres2.jpg", "maxres3.jpg"]
    urls = [base + f for f in files]
    with ThreadPoolExecutor(max_workers=3) as ex:
        sizes = list(ex.map(_probe_url, urls))

    distinct, seen_sizes = [], set()
    for fname, size in zip(files, sizes):
        if size is None or size < 1024:     # missing / tiny placeholder
            continue
        if size in seen_sizes:              # same image served under two names
            continue
        seen_sizes.add(size)
        distinct.append(base + fname)

    # It's only an A/B test if the creator published more than one design.
    options = []
    if len(distinct) >= 2:
        for i, u in enumerate(distinct, 1):
            options.append({"url": u, "label": "Option %d" % i})
    return jsonify({"video_id": vid, "options": options})


@app.route("/api/thumb")
def api_thumb():
    """Force-download an image (cross-origin) with an attachment filename."""
    u = (request.args.get("url") or "").strip()
    name = (request.args.get("name") or "thumbnail").strip()
    if not is_safe_public_url(u):
        return jsonify({"error": "Invalid image URL."}), 400
    try:
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            ctype = r.headers.get("Content-Type", "image/jpeg")
            if not ctype.startswith("image/"):
                return jsonify({"error": "Not an image."}), 400
            data = r.read()
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": "Couldn't fetch image: " + str(e)[:120]}), 502

    ext = ".png" if "png" in ctype else (".webp" if "webp" in ctype else ".jpg")
    fname = safe_name(name) + ext
    return Response(
        data,
        mimetype=ctype,
        headers={"Content-Disposition": 'attachment; filename="%s"' % fname},
    )


def vtt_to_text(path):
    """Turn a WebVTT caption file into a clean, de-duplicated plain transcript."""
    with open(path, encoding="utf-8", errors="ignore") as fh:
        raw = fh.read().splitlines()
    out = []
    for ln in raw:
        ln = ln.strip()
        if not ln or "-->" in ln:
            continue
        if ln.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or ln.isdigit():
            continue
        ln = re.sub(r"<[^>]+>", "", ln)       # <00:00:01.000><c> inline tags
        ln = re.sub(r"\{[^}]+\}", "", ln)
        ln = html.unescape(ln).strip()         # &gt;&gt; → >>
        if not ln or (out and out[-1] == ln):  # drop consecutive duplicate lines
            continue
        out.append(ln)
    return "\n".join(out)


def ascii_filename(name):
    s = re.sub(r"[^\x20-\x7e]", "", name).strip()
    return s or "transcript"


def caption_langs(info):
    """Map of available caption language code -> 'manual' | 'auto'."""
    av = {}
    for lg in (info.get("subtitles") or {}):
        av[lg] = "manual"
    for lg in (info.get("automatic_captions") or {}):
        av.setdefault(lg, "auto")
    return av


def choose_lang(av, want):
    if want and want in av:
        return want
    for cand in ("en", "en-US", "en-GB", "en-orig"):
        if cand in av:
            return cand
    for lg in av:
        if lg.startswith("en"):
            return lg
    return sorted(av)[0] if av else None


# Resolved audio stream URLs, keyed by (video url, language). YouTube's media
# URLs stay valid for hours, and re-running the extractor on every seek would
# make the player unusable, so hold them briefly.
AUDIO_CACHE = {}
AUDIO_CACHE_LOCK = threading.Lock()
AUDIO_CACHE_TTL = 1800  # seconds


def _audio_mime(fmt):
    ext = (fmt.get("ext") or "").lower()
    if ext in ("m4a", "mp4"):
        return "audio/mp4"
    if ext == "webm":
        return "audio/webm"
    if ext == "mp3":
        return "audio/mpeg"
    return "application/octet-stream"


def resolve_audio_stream(url, alang=None):
    """Direct media URL for one audio track, ready to proxy to an <audio> tag.

    Prefers m4a/AAC: every browser plays it, whereas Opus-in-WebM does not work
    in Safari. Falls back to whatever the track offers.
    """
    key = (url, alang or "")
    now = time.time()
    with AUDIO_CACHE_LOCK:
        hit = AUDIO_CACHE.get(key)
        if hit and now - hit["ts"] < AUDIO_CACHE_TTL:
            return hit

    with yt_dlp.YoutubeDL(base_ydl_opts(all_audio=bool(alang))) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next((e for e in info["entries"] if e), info)

    cands = [
        f for f in (info.get("formats") or [])
        if f.get("acodec") not in (None, "none")
        and f.get("vcodec") in (None, "none")
        and f.get("url")
    ]
    if alang:
        exact = [f for f in cands if f.get("language") == alang]
        cands = exact or cands
    if not cands:
        raise ValueError("No playable audio stream for that track.")

    best = sorted(cands, key=lambda f: (
        (f.get("ext") or "").lower() in ("m4a", "mp4"),
        f.get("abr") or f.get("tbr") or 0,
    ))[-1]

    entry = {
        "url": best["url"],
        "mime": _audio_mime(best),
        "headers": dict(best.get("http_headers") or {}),
        "ts": now,
    }
    with AUDIO_CACHE_LOCK:
        AUDIO_CACHE[key] = entry
    return entry


@app.route("/api/audio")
def api_audio():
    """Stream one audio track so the page can play it before downloading.

    The media URL cannot be handed to the browser directly (it is bound to the
    server's IP and sends no CORS headers), so the bytes are proxied. Range
    requests are passed straight through, which is what lets the player seek.
    """
    url = (request.args.get("url") or "").strip()
    alang = (request.args.get("alang") or "").strip()
    if not url:
        return jsonify({"error": "No URL provided."}), 400
    if alang and not re.fullmatch(r"[A-Za-z0-9_\-]{1,20}", alang):
        return jsonify({"error": "Invalid audio language."}), 400

    try:
        stream = resolve_audio_stream(url, alang or None)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": "Couldn't open that track: " + str(e).splitlines()[-1][:160]}), 502

    if not is_safe_public_url(stream["url"]):
        return jsonify({"error": "Refusing to proxy that stream."}), 400

    headers = dict(stream["headers"])
    headers.setdefault("User-Agent", "Mozilla/5.0")
    rng = request.headers.get("Range")
    if rng:
        headers["Range"] = rng

    try:
        upstream = urllib.request.urlopen(
            urllib.request.Request(stream["url"], headers=headers), timeout=20)
    except Exception as e:  # noqa: BLE001
        with AUDIO_CACHE_LOCK:                     # URL may have expired — force a refresh
            AUDIO_CACHE.pop((url, alang or ""), None)
        return jsonify({"error": "Audio stream unavailable: " + str(e)[:160]}), 502

    out = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    for h in ("Content-Length", "Content-Range"):
        v = upstream.headers.get(h)
        if v:
            out[h] = v

    def pump():
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            upstream.close()

    return Response(pump(), status=upstream.status, mimetype=stream["mime"], headers=out)


@app.route("/api/transcript")
def api_transcript():
    """Download a video's transcript: plain .txt or timestamped .srt."""
    url = (request.args.get("url") or "").strip()
    want = (request.args.get("lang") or "").strip()
    kind = (request.args.get("kind") or "txt").strip().lower()
    if not url:
        return jsonify({"error": "No URL provided."}), 400

    try:
        with yt_dlp.YoutubeDL(base_ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": "Couldn't resolve that link: " + str(e).splitlines()[-1][:160]}), 502

    subs = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    available = {}
    for lg in subs:
        available[lg] = "manual"
    for lg in auto:
        available.setdefault(lg, "auto")
    if not available:
        return jsonify({"error": "No transcript or captions available for this video."}), 404

    def pick_lang():
        if want and want in available:
            return want
        for cand in ("en", "en-US", "en-GB", "en-orig"):
            if cand in available:
                return cand
        for lg in available:
            if lg.startswith("en"):
                return lg
        return sorted(available)[0]

    lang = pick_lang()
    tmpdir = tempfile.mkdtemp(prefix="sub_")

    @after_this_request
    def _cleanup(response):
        threading.Timer(20.0, lambda: shutil.rmtree(tmpdir, ignore_errors=True)).start()
        return response

    opts = base_ydl_opts()
    opts.update({
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": [lang],
        "subtitlesformat": "vtt/best",
        "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
    })
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": "Couldn't fetch captions: " + str(e).splitlines()[-1][:160]}), 502

    vtts = glob.glob(os.path.join(tmpdir, "*.vtt"))
    if not vtts:
        return jsonify({"error": "Captions could not be downloaded."}), 502
    vtt = vtts[0]

    base = safe_name(info.get("title")) + " - transcript (" + lang + ")"
    if kind == "srt":
        srt = os.path.splitext(vtt)[0] + ".conv.srt"
        try:
            subprocess.run([FFMPEG_EXE, "-y", "-i", vtt, srt], capture_output=True, timeout=60)
        except Exception:
            srt = None
        if srt and os.path.isfile(srt):
            with open(srt, encoding="utf-8", errors="ignore") as fh:
                body = fh.read()
        else:
            body = vtt_to_text(vtt)  # fallback
        fname, mime = base + ".srt", "application/x-subrip"
    else:
        body = vtt_to_text(vtt)
        fname, mime = base + ".txt", "text/plain"

    return Response(
        body,
        mimetype=mime,
        headers={"Content-Disposition": 'attachment; filename="%s"' % ascii_filename(fname)},
    )


def _fmt_ts(sec):
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return ("%d:%02d:%02d" % (h, m, s)) if h else ("%d:%02d" % (m, s))


@app.route("/api/transcript_json")
def api_transcript_json():
    """Return the transcript as timestamped segments for the on-page viewer."""
    url = (request.args.get("url") or "").strip()
    want = (request.args.get("lang") or "").strip()
    if not url:
        return jsonify({"error": "No URL provided."}), 400

    try:
        with yt_dlp.YoutubeDL(base_ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": "Couldn't resolve that link: " + str(e).splitlines()[-1][:160]}), 502

    available = caption_langs(info)
    if not available:
        return jsonify({"error": "No transcript or captions available for this video."}), 404
    lang = choose_lang(available, want)

    tmpdir = tempfile.mkdtemp(prefix="subj_")

    @after_this_request
    def _cleanup(response):
        threading.Timer(20.0, lambda: shutil.rmtree(tmpdir, ignore_errors=True)).start()
        return response

    opts = base_ydl_opts()
    opts.update({
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": [lang],
        "subtitlesformat": "json3/vtt/best",
        "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
    })
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": "Couldn't fetch captions: " + str(e).splitlines()[-1][:160]}), 502

    raw = []  # (start_seconds, text)
    j3 = glob.glob(os.path.join(tmpdir, "*.json3")) + glob.glob(os.path.join(tmpdir, "*.json"))
    if j3:
        try:
            data = json.loads(open(j3[0], encoding="utf-8", errors="ignore").read())
            for ev in data.get("events", []):
                segs = ev.get("segs")
                if not segs:
                    continue
                text = re.sub(r"\s+", " ", "".join(s.get("utf8", "") for s in segs)).strip()
                if not text or (raw and raw[-1][1] == text):
                    continue
                raw.append(((ev.get("tStartMs") or 0) / 1000.0, text))
        except Exception:
            raw = []
    if not raw:  # fallback: parse a VTT
        vtts = glob.glob(os.path.join(tmpdir, "*.vtt"))
        if vtts:
            start = None
            for ln in open(vtts[0], encoding="utf-8", errors="ignore").read().splitlines():
                if "-->" in ln:
                    ts = ln.split("-->")[0].strip().split(".")[0]
                    parts = [int(p) for p in ts.split(":")]
                    while len(parts) < 3:
                        parts.insert(0, 0)
                    start = parts[0] * 3600 + parts[1] * 60 + parts[2]
                elif ln.strip() and not ln.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
                    txt = html.unescape(re.sub(r"<[^>]+>", "", ln)).strip()
                    if txt and start is not None and not (raw and raw[-1][1] == txt):
                        raw.append((start, txt))

    if not raw:
        return jsonify({"error": "Captions could not be parsed."}), 502

    # group lines into readable ~14s blocks
    segments, cur = [], None
    for t, text in raw:
        if cur is None or t - cur["t"] >= 14:
            cur = {"t": t, "time": _fmt_ts(t), "text": text}
            segments.append(cur)
        else:
            cur["text"] += " " + text

    full = "\n".join(s["text"] for s in segments)
    return jsonify({
        "title": info.get("title") or "",
        "lang": lang,
        "langs": sorted(available.keys()),
        "segments": segments,
        "word_count": len(full.split()),
        "char_count": len(full),
    })


def make_hooks(job_id):
    """Progress + post-processing hooks that push state into JOBS[job_id]."""
    def progress_hook(d):
        job = JOBS.get(job_id)
        if not job:
            return
        status = d.get("status")
        if status == "downloading":
            info = d.get("info_dict") or {}
            v, a = info.get("vcodec"), info.get("acodec")
            phase = ""
            if v and v != "none" and (not a or a == "none"):
                phase = "video"
            elif a and a != "none" and (not v or v == "none"):
                phase = "audio"
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = (downloaded / total * 100) if total else 0
            job.update(
                status="downloading",
                phase=phase,
                percent=round(pct, 1),
                speed=d.get("speed") or 0,
                eta=d.get("eta"),
                downloaded=downloaded,
                total=total,
            )
        elif status == "finished":
            # one stream finished; a merge/convert step may still follow
            job.update(status="processing", percent=100)

    def pp_hook(d):
        job = JOBS.get(job_id)
        if not job:
            return
        if d.get("status") == "started":
            job.update(status="processing")

    return progress_hook, pp_hook


def build_download_opts(sel, outtmpl, job_id=None, alang=None):
    opts = base_ydl_opts(all_audio=bool(alang))
    opts["outtmpl"] = outtmpl
    if job_id:
        progress_hook, pp_hook = make_hooks(job_id)
        opts["progress_hooks"] = [progress_hook]
        opts["postprocessor_hooks"] = [pp_hook]

    # On multi-language videos, pin the audio stream to the chosen track. Every
    # selector keeps an unfiltered fallback last, so a language that turns out to
    # be unavailable degrades to the default audio instead of failing the job.
    lang = "[language=%s]" % alang if alang else ""

    def chain(*parts):
        """Join format alternatives, dropping the empties and any duplicate that
        an absent language filter would otherwise produce."""
        seen, out = set(), []
        for part in parts:
            if part and part not in seen:
                seen.add(part)
                out.append(part)
        return "/".join(out)

    if sel == "mp3":
        opts["format"] = chain("bestaudio" + lang, "bestaudio", "best")
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    elif sel == "m4a":
        opts["format"] = chain(
            "bestaudio%s[ext=m4a]" % lang, "bestaudio" + lang,
            "bestaudio[ext=m4a]", "bestaudio", "best",
        )
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "m4a",
        }]
    else:
        # sel is an explicit yt-dlp format_id. Merge it with the best audio;
        # fall back to the format alone if it is already progressive (has audio).
        opts["format"] = chain(
            "%s+bestaudio%s[ext=m4a]" % (sel, lang), "%s+bestaudio%s" % (sel, lang),
            "%s+bestaudio[ext=m4a]" % sel, "%s+bestaudio" % sel, sel,
        )
        opts["merge_output_format"] = "mp4"
    return opts



def trim_file(src, start, end):
    """Cut [start, end] from a downloaded media file with a fast stream copy.

    Returns the trimmed path on success, or None to fall back to the full file.
    """
    root, ext = os.path.splitext(src)
    dst = root + " [cut]" + ext
    cmd = [
        FFMPEG_EXE, "-y", "-ss", str(start), "-to", str(end),
        "-i", src, "-c", "copy", "-avoid_negative_ts", "make_zero", dst,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=600)
    except Exception:
        return None
    if r.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0:
        return dst
    return None


def video_codec(path):
    """Return the video stream's codec name (lowercase), or '' if unknown."""
    try:
        r = subprocess.run(
            [FFPROBE_EXE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name", "-of", "default=nw=1:nokey=1", path],
            capture_output=True, text=True, timeout=60,
        )
        return r.stdout.strip().lower()
    except Exception:
        return ""


def maybe_transcode_h264(job_id, src):
    """If the file is HEVC/H.265 (won't play on Windows without a paid codec),
    re-encode to H.264 so it plays everywhere. Leaves H.264/AV1/VP9 as-is.
    Returns the new path, or None if no transcode happened."""
    if video_codec(src) not in ("hevc", "h265"):
        return None
    root, ext = os.path.splitext(src)
    dst = root + " [h264]" + (ext or ".mp4")
    JOBS[job_id].update(status="processing")
    cmd = [
        FFMPEG_EXE, "-y", "-i", src,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "aac", "-movflags", "+faststart", dst,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=1800)
    except Exception:
        return None
    if r.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0:
        return dst
    return None


def run_job(job_id, url, sel, start=None, end=None, alang=None):
    """Background worker: download + merge (+ optional trim), updating JOBS."""
    tmpdir = tempfile.mkdtemp(prefix="dl_")
    JOBS[job_id]["tmpdir"] = tmpdir
    outtmpl = os.path.join(tmpdir, "%(title).80s.%(ext)s")
    try:
        with yt_dlp.YoutubeDL(build_download_opts(sel, outtmpl, job_id, alang)) as ydl:
            ydl.download([url])
        files = [
            f for f in glob.glob(os.path.join(tmpdir, "*"))
            if os.path.isfile(f) and not f.endswith((".part", ".ytdl"))
        ]
        if not files:
            JOBS[job_id].update(status="error", error="Produced no output file.")
            return
        produced = max(files, key=os.path.getsize)

        # Trim locally after the full format is fetched (YouTube throttles partial
        # range downloads, so a normal download + instant copy-cut is reliable).
        if start is not None and end is not None and end > start:
            JOBS[job_id].update(status="processing")
            cut = trim_file(produced, start, end)
            if cut:
                produced = cut

        # Ensure the result plays everywhere: transcode HEVC/H.265 (common on
        # TikTok) to H.264. H.264/AV1/VP9 pass through untouched.
        h264 = maybe_transcode_h264(job_id, produced)
        if h264:
            produced = h264

        name = safe_name(os.path.splitext(os.path.basename(produced))[0]) + os.path.splitext(produced)[1]
        JOBS[job_id].update(
            status="finished", percent=100, filepath=produced, filename=name
        )
    except Exception as e:  # noqa: BLE001
        JOBS[job_id].update(status="error", error=str(e).splitlines()[-1][:200])


@app.route("/api/start")
def api_start():
    url = (request.args.get("url") or "").strip()
    sel = (request.args.get("sel") or "").strip()
    if not url or not sel:
        return jsonify({"error": "Missing url or sel."}), 400
    # mp3/m4a tokens, or a yt-dlp format_id (e.g. "401", "137", "hls-1080")
    if not re.fullmatch(r"[A-Za-z0-9_.+\-]{1,40}", sel):
        return jsonify({"error": "Invalid format selector."}), 400

    # Optional audio-track language (multi-language / dubbed audio), e.g. "es",
    # "pt-BR" or YouTube's descriptive-audio codes like "en-desc".
    alang = (request.args.get("alang") or "").strip()
    if alang and not re.fullmatch(r"[A-Za-z0-9_\-]{1,20}", alang):
        return jsonify({"error": "Invalid audio language."}), 400

    # Optional trim/cut range.
    start = end = None
    raw_start = request.args.get("start")
    raw_end = request.args.get("end")
    if raw_start or raw_end:
        start, end = parse_time(raw_start), parse_time(raw_end)
        if start is None or end is None:
            return jsonify({"error": "Trim times must look like 0:30 or 1:02:03."}), 400
        if end <= start:
            return jsonify({"error": "Trim end must be after the start time."}), 400

    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {
            "status": "starting", "percent": 0, "phase": "",
            "speed": 0, "eta": None, "downloaded": 0, "total": 0,
        }
    threading.Thread(
        target=run_job, args=(job_id, url, sel, start, end, alang or None), daemon=True
    ).start()
    return jsonify({"job_id": job_id})


@app.route("/api/progress/<job_id>")
def api_progress(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "Unknown job."}), 404
    return jsonify({
        "status": job.get("status"),
        "percent": job.get("percent", 0),
        "phase": job.get("phase", ""),
        "speed": job.get("speed", 0),
        "eta": job.get("eta"),
        "downloaded": job.get("downloaded", 0),
        "total": job.get("total", 0),
        "filename": job.get("filename"),
        "error": job.get("error"),
        "ready": job.get("status") == "finished" and bool(job.get("filepath")),
    })


@app.route("/api/file/<job_id>")
def api_file(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "Unknown job."}), 404
    if job.get("status") != "finished" or not job.get("filepath"):
        return jsonify({"error": "File not ready."}), 409

    filepath = job["filepath"]
    tmpdir = job.get("tmpdir")
    download_name = job.get("filename") or os.path.basename(filepath)

    @after_this_request
    def _cleanup(response):
        def rm():
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
            JOBS.pop(job_id, None)
        threading.Timer(60.0, rm).start()  # let the stream finish first
        return response

    return send_file(filepath, as_attachment=True, download_name=download_name)


def lan_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    ip = lan_ip()
    print("=" * 60)
    print(" 4K Video Downloader — real backend")
    print("  ffmpeg:", FFMPEG_DIR or "NOT FOUND (4K merge / MP3 will fail)")
    print("  On this PC : http://127.0.0.1:%d" % port)
    print("  On phones  : http://%s:%d   (same Wi-Fi/LAN)" % (ip, port))
    print("=" * 60)
    # Prefer waitress (production WSGI) when available — it faces the internet
    # via the tunnel; fall back to Flask's dev server if it isn't installed.
    try:
        from waitress import serve
        print("  server : waitress (production)")
        serve(app, host="0.0.0.0", port=port, threads=8, channel_timeout=1800)
    except ImportError:
        print("  server : flask dev (install waitress for production)")
        app.run(host="0.0.0.0", port=port, threaded=True)
