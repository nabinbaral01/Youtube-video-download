# 4K Video Downloader

A free, no-signup web app to download videos in up to **4K** from YouTube, TikTok, Facebook, X (Twitter) and Instagram — with a live progress bar, a CapCut-style trim/cut tool, thumbnail & A/B-test thumbnail grabbing, and transcript export.

Powered by [yt-dlp](https://github.com/yt-dlp/yt-dlp) + [ffmpeg](https://ffmpeg.org/) on a small Flask backend, with a responsive single-page frontend (vanilla HTML/CSS/JS). The page and API are served from the same origin, so it works on every device on your network — phone, tablet, or desktop.

## Features

- **Up to 4K (2160p) downloads** — correct quality detection for any aspect ratio (landscape, ultrawide, vertical/Shorts) by reading the platform's own quality label, with the exact stream merged to MP4.
- **Live progress** — real-time %, speed and ETA streamed from the server, plus a merge/convert stage.
- **Trim / cut** — a dual-handle timeline (drag both ends) or HH:MM:SS fields to download only part of a video; works for audio extraction too.
- **Multi-language audio** — when a video carries alternate audio tracks (YouTube's original + auto-dubbed languages), pick which one to download, and play it inline first to check it's the right one. Works for merged video and for MP3/M4A extraction.
- **Audio extraction** — MP3 (192 kbps) and M4A.
- **Thumbnails** — download the HD cover in every available resolution.
- **A/B-test thumbnails** — surface a YouTube creator's tested thumbnail variants (Option 1/2/3).
- **Transcript** — view captions inline and export as plain `.txt` or timestamped `.srt`.
- **Responsive, mobile-first UI** with a dark/light theme toggle.

## Requirements

- Python 3.9+
- [ffmpeg](https://ffmpeg.org/download.html) on your `PATH` (needed for 4K video+audio merging and MP3/transcript conversion)

## Setup

```bash
pip install -r requirements.txt
python server.py
```

Then open the printed URL:

- On this PC: `http://127.0.0.1:8000`
- On another device on the same Wi-Fi/LAN: `http://<your-lan-ip>:8000`

## Disclaimer

This tool is for downloading content **you own or that is licensed for download**. Downloading copyrighted material without permission may violate the rights of the content owner and the terms of service of the source platform. You are solely responsible for how you use this tool.
