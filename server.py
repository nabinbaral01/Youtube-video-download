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
