#!/usr/bin/env python3
"""Twitch audio analyzer using Helix API and streamlink.

Fetch stream info via Helix API, get HLS URL via streamlink, process audio,
and calculate average dB and peak dB.

Usage:
    python twitch_audio_test.py <channel> [--sample-seconds N]
    python twitch_audio_test.py --vod-url <url> [--start-time HH:MM:SS] [--sample-seconds N]
    python twitch_audio_test.py --input-file <path> [--start-time HH:MM:SS] [--sample-seconds N]
    python twitch_audio_test.py <channel> [--quality-analysis]

Credentials are supplied via the config file (`twitch_tokens.json`) or
via `TWITCH_CLIENT_ID` / `TWITCH_OAUTH_TOKEN` environment variables.

Requirements:
    pip install requests streamlink

    Download ffmpeg-release-full.7z from: https://www.gyan.dev/ffmpeg/builds/
    Extract to: C:\\ffmpeg
    Ensure ffmpeg.exe is at: C:\\ffmpeg\\bin\\ffmpeg.exe
    or add the installation directory to your PATH environment variable.
    
"""

import argparse
from array import array
import math
import os
import re
import shutil
import subprocess
import sys
import datetime
import json
import time
import tempfile
from typing import Optional

import requests

try:
    from streamlink import Streamlink
except ImportError:
    print("streamlink not installed. Install it with: pip install streamlink")
    sys.exit(1)

# -----------------------------
# defaults and configuration
# -----------------------------
DEFAULT_CHANNEL = "willowstephens"
DEFAULT_SAMPLE_SECONDS = 30
DEFAULT_FFMPEG_PATH = r"C:\ffmpeg\bin\ffmpeg.exe"
MAX_SAMPLE_SECONDS = 360  # 6 minutes
DEFAULT_FILE_ANALYSIS_LIMIT_SECONDS = 900  # 15 minutes safety cap when duration is omitted
FILE_MODE_MAX_SAMPLE_SECONDS = 1800  # 30 minutes hard cap for local file mode
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "twitch_tokens.json")
APP_NAME = "chirpaudio"
TOKEN_NAME = "audiotest"

# Ad detection settings (Twitch HLS playlist markers)
AD_DETECTION_ENABLED = True
AD_POLL_INTERVAL_SECONDS = 5
AD_MAX_WAIT_SECONDS = 300
AD_TAG_PATTERNS = [
    r"twitch-stitched-ad",
    r"stitched-ad",
    r"ad-break",
    r"EXT-X-DATERANGE:.*CLASS=\"twitch-stitched-ad\"",
]

HELIX_STREAMS_URL = "https://api.twitch.tv/helix/streams"
HELIX_VIDEOS_URL = "https://api.twitch.tv/helix/videos"
RESULT_JSON_PREFIX = "CHIRPAUDIO_RESULT_JSON:"
DEBUG = False


def debug_print(message: str) -> None:
    if DEBUG:
        print(message)


def parse_hhmmss(value: str) -> int:
    """Parse HH:MM:SS into total seconds."""
    m = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d)", value.strip())
    if not m:
        raise argparse.ArgumentTypeError("start-time must be in HH:MM:SS format")
    hours = int(m.group(1))
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    return hours * 3600 + minutes * 60 + seconds


def format_hhmmss(total_seconds: int) -> str:
    if total_seconds < 0:
        total_seconds = 0
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def extract_vod_id(vod_url: str) -> str:
    """Extract Twitch VOD id from common URL formats."""
    if not vod_url:
        return ""

    # Formats:
    # https://www.twitch.tv/videos/123456789
    # https://www.twitch.tv/<channel>/v/123456789 (legacy)
    # https://www.twitch.tv/videos/123456789?t=1h2m3s
    m = re.search(r"twitch\.tv/videos/(\d+)", vod_url, re.IGNORECASE)
    if m:
        return m.group(1)

    m = re.search(r"twitch\.tv/.+/v/(\d+)", vod_url, re.IGNORECASE)
    if m:
        return m.group(1)

    return ""


def get_vod_info(vod_url: str, client_id: str, token: str) -> tuple:
    """Fetch VOD metadata (title, channel/user_name, created/published date).

    Returns (info_dict_or_none, error_text_or_none)
    """
    vod_id = extract_vod_id(vod_url)
    if not vod_id:
        return None, "Could not parse VOD id from URL"

    headers = {"Client-ID": client_id, "Authorization": f"Bearer {token}"}
    params = {"id": vod_id}

    print(f"Fetching VOD info for id '{vod_id}' from Helix API...")
    r = requests.get(HELIX_VIDEOS_URL, headers=headers, params=params, timeout=10)
    if r.status_code != 200:
        return None, (r.text or f"HTTP {r.status_code}")

    data = r.json() if r.content else {}
    items = data.get("data") if isinstance(data, dict) else None
    if not items:
        return None, "VOD not found"

    v = items[0]
    info = {
        "id": v.get("id", vod_id),
        "title": v.get("title") or "(VOD)",
        "channel": v.get("user_name") or "(unknown)",
        "created_at": v.get("created_at"),
        "published_at": v.get("published_at"),
        "url": v.get("url") or vod_url,
    }
    return info, None


def parse_args():
    # argparse parses positional channel and optional --sample-seconds
    # Usage: python twitch_audio_test.py <channel> [--sample-seconds N]
    # Defaults: channel=willowstephens, sample_seconds=30
    # Example: python twitch_audio_test.py pokimane --sample-seconds 60
    parser = argparse.ArgumentParser(
        description="Twitch audio analyzer: fetch stream info and analyze audio"
    )
    parser.add_argument("channel", nargs="?", default=None,
                        help="Twitch channel name")
    parser.add_argument("--vod-url", default=None,
                        help="Twitch VOD URL to analyze instead of live channel")
    parser.add_argument("--input-file", default=None,
                        help="Local audio/video file path to analyze (development/testing mode)")
    parser.add_argument("--start-time", type=parse_hhmmss, default=None,
                        help="Start offset for VOD analysis in HH:MM:SS (default: 00:00:00)")
    parser.add_argument("--sample-seconds", type=int,
                        default=None,
                        help="number of seconds of audio to analyze")
    parser.add_argument("--debug", action="store_true",
                        help="enable debug logging, including potentially sensitive stream URL diagnostics")
    parser.add_argument("--quality-analysis", action="store_true",
                        help="enable optional quality diagnostics for clipping/limiter stress signals")
    return parser.parse_args()


def resolve_input_file_path(input_file: str) -> Optional[str]:
    """Resolve --input-file robustly across cwd/script-dir and slash styles."""
    if input_file is None:
        return None

    raw_value = str(input_file).strip().strip('"').strip("'")
    if not raw_value:
        return None

    expanded = os.path.expandvars(os.path.expanduser(raw_value))
    normalized = os.path.normpath(expanded)
    normalized_alt = os.path.normpath(expanded.replace("\\", os.sep).replace("/", os.sep))

    script_dir = os.path.dirname(os.path.abspath(__file__))
    cwd = os.getcwd()

    candidates = []

    def _add_candidate(value: str) -> None:
        if value and value not in candidates:
            candidates.append(value)

    if os.path.isabs(normalized) or os.path.isabs(normalized_alt):
        _add_candidate(normalized)
        _add_candidate(normalized_alt)
    else:
        for base in (cwd, script_dir):
            _add_candidate(os.path.normpath(os.path.join(base, normalized)))
            _add_candidate(os.path.normpath(os.path.join(base, normalized_alt)))

    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)

    return None


def load_config(config_path: str) -> dict:
    # Loads JSON config from twitch_tokens.json if present.
    # Returns {} if file missing or error.
    # Expected structure:
    # {
    #   "apps": {
    #     "chirpaudio": {
    #       "client_id": "...",
    #       "tokens": {
    #         "audiotest": {
    #           "access_token": "..."
    #         }
    #       }
    #     }
    #   }
    # }
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"Error reading config file: {config_path} ({exc})", file=sys.stderr)
        return {}


def resolve_credentials() -> tuple:
    # Priority: ENV > config file
    # Looks for TWITCH_CLIENT_ID and TWITCH_OAUTH_TOKEN in environment.
    # If not found, loads config and looks up:
    #   client_id = config["apps"][APP_NAME]["client_id"]
    #   token = config["apps"][APP_NAME]["tokens"][TOKEN_NAME]["access_token"]
    # Returns (client_id, token)
    client_id = os.getenv("TWITCH_CLIENT_ID")
    token = os.getenv("TWITCH_OAUTH_TOKEN")

    if client_id and token:
        return client_id, token

    config = load_config(CONFIG_PATH)
    apps = config.get("apps", {}) if isinstance(config, dict) else {}
    app = apps.get(APP_NAME) if isinstance(apps, dict) else None
    if app is None:
        return client_id, token

    if not client_id:
        client_id = app.get("client_id")

    tokens = app.get("tokens", {}) if isinstance(app, dict) else {}
    token_entry = tokens.get(TOKEN_NAME) if isinstance(tokens, dict) else None
    if not token and isinstance(token_entry, dict):
        token = token_entry.get("access_token")

    return client_id, token


def check_ffmpeg():
    """Check if ffmpeg is available on PATH or at DEFAULT_FFMPEG_PATH."""
    ffmpeg_cmd = shutil.which("ffmpeg")
    if ffmpeg_cmd:
        return ffmpeg_cmd
    
    if os.path.exists(DEFAULT_FFMPEG_PATH):
        return DEFAULT_FFMPEG_PATH
    
    error_msg = f"""
ffmpeg not found. Please install it:

1. Download ffmpeg-release-full.7z from:
   https://www.gyan.dev/ffmpeg/builds/

2. Extract to: C:\\ffmpeg
   (or elsewhere and update DEFAULT_FFMPEG_PATH in this script)

3. Ensure ffmpeg.exe is at: {DEFAULT_FFMPEG_PATH}
   or add the installation directory to your PATH environment variable.

After installation, rerun this script.
"""
    sys.exit(error_msg)


def get_stream_info(channel, client_id, token):
    # Calls Twitch Helix API:
    #   GET https://api.twitch.tv/helix/streams?user_login=<channel>
    # Headers:
    #   Client-ID: <client_id>
    #   Authorization: Bearer <token>
    # Returns stream info dict if live, else None.
    url = HELIX_STREAMS_URL
    headers = {"Client-ID": client_id, "Authorization": f"Bearer {token}"}
    params = {"user_login": channel}
    
    r = requests.get(url, headers=headers, params=params, timeout=10)

    # debugging: rate limit headers (commented out by default)
    # Typical Helix limits are hundreds of requests per minute per client ID;
    # These rate headers indicate the actual quota remaining.
    # rate_headers = {
    #     "limit": r.headers.get("Ratelimit-Limit") or r.headers.get("RateLimit-Limit"),
    #     "remaining": r.headers.get("Ratelimit-Remaining") or r.headers.get("RateLimit-Remaining"),
    #     "reset": r.headers.get("Ratelimit-Reset") or r.headers.get("RateLimit-Reset"),
    # }
    # print("Rate headers:", rate_headers)
    
    if r.status_code != 200:
        response_text = r.text or ""
        is_token_error = r.status_code == 401 and "invalid oauth token" in response_text.lower()
        if DEBUG or not is_token_error:
            print(f"Error: HTTP {r.status_code}")
            print(f"Response: {response_text}")
        return None, response_text
    
    data = r.json()
    if not data.get("data"):
        print(f"Stream '{channel}' is currently offline.")
        return None, None
    
    stream = data["data"][0]
    print(f"✓ Stream is LIVE")
    print(f"  Title: {stream['title']}")
    print(f"  Game: {stream['game_name']}")
    print(f"  Viewers: {stream['viewer_count']}")
    # Twitch Helix returns `started_at` as an ISO 8601 UTC timestamp
    # (e.g. 2026-03-04T01:30:51Z) indicating when the stream began.
    # Compute and display both the start time (UTC) and the uptime duration.
    started_at = stream.get("started_at")
    if started_at:
        try:
            # Parse ISO 8601 UTC timestamp ending with 'Z'
            started_dt = datetime.datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
            now = datetime.datetime.now(datetime.timezone.utc)
            delta = now - started_dt
            total_seconds = int(delta.total_seconds())
            hours, remainder = divmod(total_seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            uptime_str = f"{hours}:{minutes:02d}:{seconds:02d}"
            print(f"  Started at (UTC): {started_dt.isoformat()}")
            print(f"  Uptime: {uptime_str}\n")
        except Exception:
            # Fallback: print the raw value if parsing fails
            print(f"  Uptime/Started at: {started_at}\n")
    else:
        print("  Uptime: (not available)\n")
    
    return stream, None


def refresh_token_via_script() -> bool:
    """Attempt to refresh the OAuth token using get_oauth_token.py --refresh."""
    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "get_oauth_token.py")
    if not os.path.exists(script_path):
        print(f"Refresh script not found: {script_path}", file=sys.stderr)
        return False

    cmd = [
        sys.executable,
        script_path,
        "--app-name",
        APP_NAME,
        "--token-name",
        TOKEN_NAME,
        "--refresh",
        "--config-path",
        CONFIG_PATH,
    ]

    print("Invalid OAuth token detected. Attempting refresh via get_oauth_token.py...")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except Exception as exc:
        print(f"Failed to run refresh script: {exc}", file=sys.stderr)
        return False

    if result.returncode != 0:
        if DEBUG and result.stdout:
            print(result.stdout)
        if DEBUG and result.stderr:
            print(result.stderr, file=sys.stderr)
        return False

    if DEBUG and result.stdout:
        print(result.stdout)
    return True


def obtain_new_token_via_script() -> bool:
    """Attempt to obtain a fresh OAuth token using get_oauth_token.py."""
    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "get_oauth_token.py")
    if not os.path.exists(script_path):
        print(f"Token script not found: {script_path}", file=sys.stderr)
        return False

    cmd = [
        sys.executable,
        script_path,
        "--app-name",
        APP_NAME,
        "--token-name",
        TOKEN_NAME,
        "--config-path",
        CONFIG_PATH,
    ]

    print("Refresh failed. Attempting to obtain new token via get_oauth_token.py...")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except Exception as exc:
        print(f"Failed to run token script: {exc}", file=sys.stderr)
        return False

    if result.returncode != 0:
        if DEBUG and result.stdout:
            print(result.stdout)
        if DEBUG and result.stderr:
            print(result.stderr, file=sys.stderr)
        return False

    if DEBUG and result.stdout:
        print(result.stdout)
    return True


# Fixed Unix/macOS candidate paths checked in order.
_CHROMIUM_UNIX_CANDIDATES = [
    # Wrapper script that adds --no-sandbox (needed on headless Linux servers)
    "/usr/local/bin/chromium-nosandbox",
    # Common Linux locations
    "/usr/bin/chromium-browser",
    "/usr/bin/chromium",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/snap/bin/chromium",
    # macOS
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]

# Relative paths appended under each Windows env-var root at runtime.
_CHROMIUM_WIN_RELATIVE_PATHS = [
    r"Google\Chrome\Application\chrome.exe",
    r"Chromium\Application\chrome.exe",
    r"Google\Chrome Beta\Application\chrome.exe",
]

_CHROMIUM_WIN_ENV_ROOTS = [
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "LOCALAPPDATA",
]


def _find_chromium() -> Optional[str]:
    """Return the first Chromium-compatible executable found on this system.

    Checks known fixed paths on Unix/macOS, builds Windows paths from
    environment variables at runtime, then falls back to a PATH lookup.
    Supports Python 3.9+ and runs on both Windows and Unix without changes.
    """
    candidates: list = list(_CHROMIUM_UNIX_CANDIDATES)

    # Build Windows candidate paths dynamically from environment variables so
    # we handle per-user installs (LOCALAPPDATA) and non-default drive letters.
    if os.name == "nt":
        for env_var in _CHROMIUM_WIN_ENV_ROOTS:
            root = os.environ.get(env_var, "")
            if root:
                for rel in _CHROMIUM_WIN_RELATIVE_PATHS:
                    candidates.append(os.path.join(root, rel))

    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    # Fall back to PATH lookup — handles any install location and Windows
    # installs that register chrome/chromium on the system PATH.
    for name in ("chromium-browser", "chromium", "google-chrome", "google-chrome-stable", "chrome"):
        found = shutil.which(name)
        if found:
            return found

    return None


def _wrap_chromium_for_linux(browser_path: str, extra_flags: Optional[str] = None) -> str:
    """Return a Linux wrapper that launches Chromium with required flags."""
    if not browser_path:
        return browser_path
    if os.name == "nt":
        return browser_path
    if not sys.platform.startswith("linux"):
        return browser_path
    if os.path.basename(browser_path) == "chromium-nosandbox":
        return browser_path

    flags = (extra_flags or "--no-sandbox").strip()
    if not flags:
        flags = "--no-sandbox"

    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(browser_path))
    safe_flags = re.sub(r"[^A-Za-z0-9._-]", "_", flags)
    wrapper_path = os.path.join(tempfile.gettempdir(), f"chirpaudio-{safe_name}-{safe_flags}")
    wrapper_content = f"#!/bin/sh\nexec \"{browser_path}\" {flags} \"$@\"\n"

    try:
        with open(wrapper_path, "w", encoding="utf-8") as handle:
            handle.write(wrapper_content)
        os.chmod(wrapper_path, 0o755)
        return wrapper_path
    except Exception as exc:
        debug_print(f"  Could not create Linux Chromium wrapper: {exc}")
        return browser_path


def get_hls_url(source, client_id=None, token=None, is_vod=False):
    """Get HLS URL for a channel or VOD using streamlink with optional authentication."""
    session = Streamlink()

    # Point streamlink at a real browser when one is available so Twitch's
    # client-integrity token can be obtained (needed to avoid
    # PersistedQueryNotFound errors on recent streamlink/Twitch combinations).
    # Fall back gracefully when no browser is present — some streams still work.
    browser = _find_chromium()
    if browser:
        browser = _wrap_chromium_for_linux(browser)
        session.set_option("webbrowser-executable", browser)
        debug_print(f"  Chromium found: {browser}")
    else:
        session.set_option("webbrowser", False)
        debug_print("  No Chromium found; client-integrity token unavailable")

    # Authenticate streamlink with Twitch OAuth token to reduce pre-roll ads
    if client_id and token:
        session.set_option("http-headers", {
            "Client-ID": client_id,
            "Authorization": f"Bearer {token}"
        })
        print(f"✓ Using authenticated session (may reduce ads)")

    source_url = source if is_vod else f"https://twitch.tv/{source}"

    streams = None
    browser_errors = []
    if browser:
        browser_candidates = [browser]
        if sys.platform.startswith("linux"):
            # First try a light wrapper, then a hardened profile for low-memory VPS hosts.
            browser_candidates = [
                _wrap_chromium_for_linux(browser, "--no-sandbox"),
                _wrap_chromium_for_linux(
                    browser,
                    "--no-sandbox --disable-setuid-sandbox --disable-dev-shm-usage --no-zygote",
                ),
            ]

        # Keep order but remove duplicates.
        seen = set()
        ordered_candidates = []
        for candidate in browser_candidates:
            if candidate and candidate not in seen:
                seen.add(candidate)
                ordered_candidates.append(candidate)

        for candidate in ordered_candidates:
            session.set_option("webbrowser-executable", candidate)
            debug_print(f"  Trying Chromium launch profile: {candidate}")
            try:
                streams = session.streams(source_url)
                break
            except Exception as e:
                error_str = str(e)
                browser_failure = (
                    "127.0.0.1" in error_str
                    or "webbrowser" in error_str.lower()
                    or "integrity" in error_str.lower()
                    or "connection refused" in error_str.lower()
                )
                if browser_failure:
                    browser_errors.append(error_str)
                    continue
                print(f"Error: {e}")
                return None

    if streams is None:
        if browser and browser_errors:
            print("Browser CDP launch failed for all Chromium profiles, retrying without browser...")
            if DEBUG:
                for idx, err in enumerate(browser_errors, 1):
                    print(f"  Browser attempt {idx}: {err}")
        session.set_option("webbrowser", False)
        try:
            streams = session.streams(source_url)
        except Exception as e:
            print(f"Error: {e}")
            return None
    
    if not streams:
        label = "VOD" if is_vod else source
        print(f"No streams available for '{label}'")
        return None
    
    # prefer audio_only, then best quality
    if "audio_only" in streams:
        stream = streams["audio_only"]
        print(f"✓ Using audio_only stream")
    elif "best" in streams:
        stream = streams["best"]
        print(f"✓ Using best quality stream")
    else:
        stream = list(streams.values())[0]
        print(f"✓ Using available stream")
    
    # get the URL from the stream object
    try:
        url = stream.url
        debug_print(f"  URL: {url[:80]}...")
        if DEBUG:
            print()
        return url
    except Exception as e:
        print(f"Error getting stream URL: {e}")
        return None


def analyze_audio(hls_url, ffmpeg_cmd, sample_seconds, log_start=True, start_seconds=None):
    """Pipe audio through ffmpeg and calculate average/peak dB."""
    
    cmd = [
        ffmpeg_cmd,
        "-hide_banner",
        "-loglevel", "error",
    ]

    if start_seconds is not None and start_seconds > 0:
        cmd.extend(["-ss", str(start_seconds)])

    cmd.extend([
        "-i", hls_url,
        "-vn",  # no video
        "-ac", "2",  # stereo
        "-ar", "48000",  # 48kHz
        "-f", "s16le",  # 16-bit PCM
        "pipe:1",
    ])
    
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    
    if proc.stdout is None:
        print("ffmpeg stdout pipe not available", file=sys.stderr)
        return None
    
    bytes_to_read = sample_seconds * 48000 * 2 * 2  # 48kHz, stereo, 16-bit
    raw = proc.stdout.read(bytes_to_read)
    
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
    
    if not raw:
        print("No audio received.")
        return None
    
    # Keep samples in a compact int16 container to avoid large Python-int memory overhead.
    samples = array("h")
    samples.frombytes(raw)
    return samples


def capture_audio_from_file(input_file, ffmpeg_cmd, sample_seconds, start_seconds=0):
    """Capture local file audio by decoding to the same PCM format as stream mode."""
    samples = analyze_audio(
        input_file,
        ffmpeg_cmd,
        sample_seconds,
        log_start=False,
        start_seconds=start_seconds,
    )
    if not samples:
        return None
    return samples, None, {
        "pre_roll_detected": False,
        "pre_roll_wait_seconds": 0,
        "mid_roll_detected": False,
        "mid_roll_wait_seconds": 0,
        "ad_event_count": 0,
        "total_ad_wait_seconds": 0,
    }


def hls_playlist_has_ad(hls_url: str) -> bool:
    """Detect ad markers in Twitch HLS playlist."""
    try:
        r = requests.get(hls_url, timeout=10)
        if r.status_code != 200:
            return False
        text = r.text or ""
        for pattern in AD_TAG_PATTERNS:
            if re.search(pattern, text, re.IGNORECASE):
                return True
        return False
    except Exception:
        return False


def wait_for_no_ads(hls_url: str, context: str, acquired_seconds: int = 0, total_sample_seconds: int = 0) -> dict:
    stats = {
        "detected": False,
        "wait_seconds": 0,
        "context": context,
    }
    if not AD_DETECTION_ENABLED:
        return stats
    if not hls_playlist_has_ad(hls_url):
        return stats

    stats["detected"] = True
    print(f"Ad detected ({context}). Waiting for ad to finish...")
    waited = 0
    while waited < AD_MAX_WAIT_SECONDS:
        if not hls_playlist_has_ad(hls_url):
            stats["wait_seconds"] = waited
            remaining_seconds = total_sample_seconds - acquired_seconds if total_sample_seconds > 0 else 0
            if remaining_seconds > 0:
                print(f"Ad finished after {waited} seconds. Resuming audio capture ({remaining_seconds} seconds remaining)...")
            else:
                print(f"Ad finished after {waited} seconds. Resuming audio capture...")
            return stats
        time.sleep(AD_POLL_INTERVAL_SECONDS)
        waited += AD_POLL_INTERVAL_SECONDS

    stats["wait_seconds"] = waited
    print("Ad still present after max wait; aborting analysis.")
    raise RuntimeError("Ad timeout exceeded; aborting analysis to avoid ad audio.")


def capture_audio_with_ad_handling(hls_url, ffmpeg_cmd, sample_seconds, start_seconds=0, is_vod=False):
    """Capture audio while pausing for detected ads (pre-roll or mid-roll)."""
    samples = array("h")
    sample_start_utc = None
    remaining = sample_seconds
    chunk_seconds = 5
    attempts_without_audio = 0
    ad_stats = {
        "pre_roll_detected": False,
        "pre_roll_wait_seconds": 0,
        "mid_roll_detected": False,
        "mid_roll_wait_seconds": 0,
        "ad_event_count": 0,
        "total_ad_wait_seconds": 0,
    }

    # Handle pre-roll ads
    pre_roll = wait_for_no_ads(hls_url, "pre-roll", acquired_seconds=0, total_sample_seconds=sample_seconds)
    if pre_roll["detected"]:
        ad_stats["pre_roll_detected"] = True
        ad_stats["ad_event_count"] += 1
    ad_stats["pre_roll_wait_seconds"] += int(pre_roll["wait_seconds"])
    ad_stats["total_ad_wait_seconds"] += int(pre_roll["wait_seconds"])

    while remaining > 0:
        # If an ad appears mid-stream, wait before capturing next chunk
        acquired_seconds = len(samples) // (48000 * 2)  # 48kHz, stereo (2 channels)
        mid_roll = wait_for_no_ads(hls_url, "mid-roll", acquired_seconds=acquired_seconds, total_sample_seconds=sample_seconds)
        if mid_roll["detected"]:
            ad_stats["mid_roll_detected"] = True
            ad_stats["ad_event_count"] += 1
        ad_stats["mid_roll_wait_seconds"] += int(mid_roll["wait_seconds"])
        ad_stats["total_ad_wait_seconds"] += int(mid_roll["wait_seconds"])

        current_chunk = min(chunk_seconds, remaining)
        if sample_start_utc is None:
            # First real capture starts after any pre-roll wait.
            sample_start_utc = datetime.datetime.now(datetime.timezone.utc)
        chunk_start = (start_seconds + (sample_seconds - remaining)) if is_vod else None
        chunk = analyze_audio(
            hls_url,
            ffmpeg_cmd,
            current_chunk,
            log_start=False,
            start_seconds=chunk_start,
        )
        if not chunk:
            attempts_without_audio += 1
            if attempts_without_audio >= 3:
                print("No audio received after multiple attempts.")
                return None
            # If audio is missing, check for ads again and retry
            acquired_seconds = len(samples) // (48000 * 2)  # 48kHz, stereo (2 channels)
            retry_mid_roll = wait_for_no_ads(hls_url, "mid-roll", acquired_seconds=acquired_seconds, total_sample_seconds=sample_seconds)
            if retry_mid_roll["detected"]:
                ad_stats["mid_roll_detected"] = True
                ad_stats["ad_event_count"] += 1
            ad_stats["mid_roll_wait_seconds"] += int(retry_mid_roll["wait_seconds"])
            ad_stats["total_ad_wait_seconds"] += int(retry_mid_roll["wait_seconds"])
            continue

        attempts_without_audio = 0
        samples.extend(chunk)
        remaining -= current_chunk

    return samples, sample_start_utc, ad_stats


def calculate_db(samples):
    """Calculate average and peak dB from audio samples."""
    if not samples:
        return None, None
    
    # RMS (Root Mean Square) for average level
    rms = math.sqrt(sum(s**2 for s in samples) / len(samples))
    
    # Peak is the maximum absolute value
    peak = max(abs(s) for s in samples)
    
    # Convert to dB (normalize to 16-bit max = 32768)
    ref = 32768  # 16-bit full scale
    avg_db = 20 * math.log10(rms / ref) if rms > 0 else -float('inf')
    peak_db = 20 * math.log10(peak / ref) if peak > 0 else -float('inf')
    
    return avg_db, peak_db


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _classify_flat_top_run(run_len, run_min_abs, run_max_abs, clipping_like_min_abs, clipping_like_spread_max, limited_like_spread_max):
    if run_len < 3:
        return None

    run_spread = run_max_abs - run_min_abs
    if run_min_abs >= clipping_like_min_abs and run_spread <= clipping_like_spread_max:
        return "clipping_like"
    if run_spread <= limited_like_spread_max:
        return "limited_like"
    return None


def compute_quality_metrics(samples, avg_db, peak_db, lufs):
    """Compute optional quality diagnostics from existing sampled PCM data.

    These are indicators intended to flag probable quality problems quickly
    without additional heavy ffmpeg passes.
    """
    total_samples = len(samples)
    if total_samples <= 0:
        return {}
    if total_samples < 2:
        return {}

    total_frames = total_samples // 2
    if total_frames <= 0:
        return {}

    max_abs_sample = 0
    left_peak_abs = 0
    right_peak_abs = 0
    near_ceiling_threshold = int(round(0.95 * 32768.0))
    near_ceiling_count = 0
    hard_clip_count = 0

    # Consecutive hard-clip samples (flat tops) are stronger clipping evidence than isolated hits.
    hard_clip_run_count = 0
    hard_clip_run_samples = 0
    run_len = 0

    sum_left_sq = 0.0
    sum_right_sq = 0.0
    sum_mono_sq = 0.0
    sum_left = 0.0
    sum_right = 0.0
    sum_left_right = 0.0

    for frame_index in range(total_frames):
        left_sample = int(samples[frame_index * 2])
        right_sample = int(samples[(frame_index * 2) + 1])

        for sample in (left_sample, right_sample):
            abs_sample = abs(sample)
            if abs_sample > max_abs_sample:
                max_abs_sample = abs_sample
            if abs_sample >= near_ceiling_threshold:
                near_ceiling_count += 1
            if sample >= 32767 or sample <= -32768:
                hard_clip_count += 1
                run_len += 1
            else:
                if run_len >= 3:
                    hard_clip_run_count += 1
                    hard_clip_run_samples += run_len
                run_len = 0

        left = float(left_sample)
        right = float(right_sample)
        left_abs = abs(left_sample)
        right_abs = abs(right_sample)
        if left_abs > left_peak_abs:
            left_peak_abs = left_abs
        if right_abs > right_peak_abs:
            right_peak_abs = right_abs

        sum_left += left
        sum_left_sq += left * left
        sum_right += right
        sum_right_sq += right * right
        sum_left_right += left * right
        mono = (left + right) * 0.5
        sum_mono_sq += mono * mono

    if run_len >= 3:
        hard_clip_run_count += 1
        hard_clip_run_samples += run_len

    peak_linear = max_abs_sample / 32768.0
    crest_factor_db = (peak_db - avg_db) if (avg_db is not None and peak_db is not None and math.isfinite(avg_db) and math.isfinite(peak_db)) else None

    # Near-ceiling occupancy helps identify hard limiting and possible clipped source.
    near_ceiling_percent = (near_ceiling_count / total_samples) * 100.0

    hard_clip_percent = (hard_clip_count / total_samples) * 100.0
    hard_clip_run_percent = (hard_clip_run_samples / total_samples) * 100.0

    left_rms = math.sqrt(sum_left_sq / total_frames) if sum_left_sq > 0 else 0.0
    right_rms = math.sqrt(sum_right_sq / total_frames) if sum_right_sq > 0 else 0.0
    mono_rms = math.sqrt(sum_mono_sq / total_frames) if sum_mono_sq > 0 else 0.0

    left_rms_db = 20 * math.log10(left_rms / 32768.0) if left_rms > 0 else -float('inf')
    right_rms_db = 20 * math.log10(right_rms / 32768.0) if right_rms > 0 else -float('inf')
    lr_balance_db = abs(left_rms_db - right_rms_db) if math.isfinite(left_rms_db) and math.isfinite(right_rms_db) else None

    mean_left = sum_left / total_frames
    mean_right = sum_right / total_frames
    covariance = (sum_left_right / total_frames) - (mean_left * mean_right)
    variance_left = (sum_left_sq / total_frames) - (mean_left * mean_left)
    variance_right = (sum_right_sq / total_frames) - (mean_right * mean_right)
    if variance_left > 0 and variance_right > 0:
        phase_correlation = covariance / math.sqrt(variance_left * variance_right)
        phase_correlation = max(-1.0, min(1.0, phase_correlation))
    else:
        phase_correlation = None

    reference_rms = max(left_rms, right_rms)
    if mono_rms > 0 and reference_rms > 0:
        mono_loss_db = 20 * math.log10(mono_rms / reference_rms)
    else:
        mono_loss_db = None

    true_peak = None
    true_peak_clip_events = 0
    if isinstance(lufs, dict):
        true_peak = lufs.get("true_peak")
        true_peak_clip_events = int(lufs.get("true_peak_clip_count", 0) or 0)

    crest_deficit = 0.0
    if crest_factor_db is not None and math.isfinite(crest_factor_db):
        crest_deficit = max(0.0, 9.0 - crest_factor_db)

    limiter_pressure_score = (
        (_clamp01(crest_deficit / 9.0) * 0.60)
        + (_clamp01(near_ceiling_percent / 0.40) * 0.30)
        + (_clamp01(hard_clip_run_percent / 0.05) * 0.10)
    ) * 100.0

    digital_clipping_present = bool(
        hard_clip_run_count > 0
        or (hard_clip_percent >= 0.001)
        or (isinstance(true_peak, (int, float)) and true_peak >= 0.0)
        or true_peak_clip_events > 0
    )

    clipping_like_flat_top_run_count = 0
    clipping_like_flat_top_samples = 0
    limited_like_flat_top_run_count = 0
    limited_like_flat_top_samples = 0
    channel_peak_floor = int(round(0.25 * 32768.0))

    for channel_name, channel_peak_abs in (("left", left_peak_abs), ("right", right_peak_abs)):
        if channel_peak_abs < channel_peak_floor:
            continue

        clipping_like_min_abs = int(round(channel_peak_abs * 0.995))
        limited_like_min_abs = int(round(channel_peak_abs * 0.98))
        clipping_like_spread_max = max(2, int(round(channel_peak_abs * 0.002)))
        limited_like_spread_max = max(8, int(round(channel_peak_abs * 0.01)))

        flat_run_len = 0
        flat_run_min_abs = 0
        flat_run_max_abs = 0
        flat_run_sign = 0

        for frame_index in range(total_frames):
            sample = int(samples[frame_index * 2]) if channel_name == "left" else int(samples[(frame_index * 2) + 1])
            abs_sample = abs(sample)
            sample_sign = 1 if sample > 0 else (-1 if sample < 0 else 0)
            in_flat_top_region = bool(sample_sign != 0 and abs_sample >= limited_like_min_abs)

            if in_flat_top_region and sample_sign == flat_run_sign:
                flat_run_len += 1
                if abs_sample < flat_run_min_abs:
                    flat_run_min_abs = abs_sample
                if abs_sample > flat_run_max_abs:
                    flat_run_max_abs = abs_sample
                continue

            if flat_run_len > 0:
                run_type = _classify_flat_top_run(
                    flat_run_len,
                    flat_run_min_abs,
                    flat_run_max_abs,
                    clipping_like_min_abs,
                    clipping_like_spread_max,
                    limited_like_spread_max,
                )
                if run_type == "clipping_like":
                    clipping_like_flat_top_run_count += 1
                    clipping_like_flat_top_samples += flat_run_len
                elif run_type == "limited_like":
                    limited_like_flat_top_run_count += 1
                    limited_like_flat_top_samples += flat_run_len

            if in_flat_top_region:
                flat_run_len = 1
                flat_run_min_abs = abs_sample
                flat_run_max_abs = abs_sample
                flat_run_sign = sample_sign
            else:
                flat_run_len = 0
                flat_run_min_abs = 0
                flat_run_max_abs = 0
                flat_run_sign = 0

        if flat_run_len > 0:
            run_type = _classify_flat_top_run(
                flat_run_len,
                flat_run_min_abs,
                flat_run_max_abs,
                clipping_like_min_abs,
                clipping_like_spread_max,
                limited_like_spread_max,
            )
            if run_type == "clipping_like":
                clipping_like_flat_top_run_count += 1
                clipping_like_flat_top_samples += flat_run_len
            elif run_type == "limited_like":
                limited_like_flat_top_run_count += 1
                limited_like_flat_top_samples += flat_run_len

    clipping_like_flat_top_percent = (clipping_like_flat_top_samples / total_samples) * 100.0
    limited_like_flat_top_percent = (limited_like_flat_top_samples / total_samples) * 100.0
    flat_top_waveform_percent = ((clipping_like_flat_top_samples + limited_like_flat_top_samples) / total_samples) * 100.0

    attenuated_clipping_like_suspected = bool(
        not digital_clipping_present
        and (
            clipping_like_flat_top_run_count >= 2
            or clipping_like_flat_top_percent >= 0.01
        )
    )

    hard_limited_flat_top_suspected = bool(
        (
            limited_like_flat_top_run_count >= 4
            and crest_factor_db is not None
            and crest_factor_db < 9.0
        )
        or (
            limited_like_flat_top_percent >= 0.05
            and limiter_pressure_score >= 15.0
        )
    )

    flat_top_waveform_suspected = bool(
        clipping_like_flat_top_run_count > 0
        or limited_like_flat_top_run_count > 0
    )

    limiter_abuse_suspected = bool(
        (crest_factor_db is not None and crest_factor_db < 8.0 and near_ceiling_percent >= 0.03)
        or limiter_pressure_score >= 60.0
    )

    stereo_imbalance_suspected = bool(lr_balance_db is not None and lr_balance_db > 1.5)
    stereo_imbalance_severe = bool(lr_balance_db is not None and lr_balance_db > 3.0)
    phase_cancellation_suspected = bool(
        (phase_correlation is not None and phase_correlation < -0.10)
        or (mono_loss_db is not None and mono_loss_db <= -3.0)
    )
    phase_cancellation_severe = bool(
        (phase_correlation is not None and phase_correlation < -0.30)
        or (mono_loss_db is not None and mono_loss_db <= -6.0)
    )

    return {
        "crest_factor_db": crest_factor_db,
        "peak_linear": peak_linear,
        "left_rms_db": left_rms_db,
        "right_rms_db": right_rms_db,
        "lr_balance_db": lr_balance_db,
        "phase_correlation": phase_correlation,
        "mono_loss_db": mono_loss_db,
        "near_ceiling_count": int(near_ceiling_count),
        "near_ceiling_percent": near_ceiling_percent,
        "hard_clip_count": int(hard_clip_count),
        "hard_clip_percent": hard_clip_percent,
        "hard_clip_run_count": int(hard_clip_run_count),
        "hard_clip_run_percent": hard_clip_run_percent,
        "digital_clipping_present": digital_clipping_present,
        "clipping_like_flat_top_run_count": int(clipping_like_flat_top_run_count),
        "clipping_like_flat_top_percent": clipping_like_flat_top_percent,
        "limited_like_flat_top_run_count": int(limited_like_flat_top_run_count),
        "limited_like_flat_top_percent": limited_like_flat_top_percent,
        "flat_top_waveform_percent": flat_top_waveform_percent,
        "flat_top_waveform_suspected": flat_top_waveform_suspected,
        "attenuated_clipping_like_suspected": attenuated_clipping_like_suspected,
        "hard_limited_flat_top_suspected": hard_limited_flat_top_suspected,
        "limiter_pressure_score": limiter_pressure_score,
        "true_peak_db": true_peak,
        "true_peak_clip_events": int(true_peak_clip_events),
        "limiter_abuse_suspected": limiter_abuse_suspected,
        "upstream_clipping_suspected": digital_clipping_present,
        "stereo_imbalance_suspected": stereo_imbalance_suspected,
        "stereo_imbalance_severe": stereo_imbalance_severe,
        "phase_cancellation_suspected": phase_cancellation_suspected,
        "phase_cancellation_severe": phase_cancellation_severe,
    }


def compute_lufs(hls_url, ffmpeg_cmd, sample_seconds, start_seconds=None):
    """Run ffmpeg's ebur128 filter to compute LUFS, LRA and true peak.

    Returns a dict with keys: 'integrated_loudness' (LUFS), 'loudness_range' (LU),
    'true_peak' (dBTP or dBFS), 'true_peak_clip_count' or None if not available.
    """
    cmd = [
        ffmpeg_cmd,
        "-hide_banner",
        "-nostats",
        "-t", str(sample_seconds),
    ]

    if start_seconds is not None and start_seconds > 0:
        cmd.extend(["-ss", str(start_seconds)])

    cmd.extend([
        "-i", hls_url,
        "-filter_complex", "ebur128=peak=true",
        "-f", "null",
        "-",
    ])

    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError:
        print("ffmpeg not found when computing LUFS", file=sys.stderr)
        return {}

    stderr = proc.stderr or ""

    # Try to extract Integrated Loudness (summary block) using robust patterns
    integrated = None
    # Pattern: Summary\n\n  Integrated loudness:\n    I:         -17.2 LUFS
    m = re.search(r"Integrated loudness:\s*\n\s*I:\s*([\-\d\.]+)\s*LUFS", stderr, re.IGNORECASE)
    if m:
        try:
            integrated = float(m.group(1))
        except ValueError:
            integrated = None
    else:
        # fallback to inline I: ... LUFS occurrences
        m2 = re.search(r"\bI:\s*([\-\d\.]+)\s*LUFS\b", stderr)
        if m2:
            try:
                integrated = float(m2.group(1))
            except ValueError:
                integrated = None

    # Loudness Range (LRA) from summary block
    lra = None
    m = re.search(r"Loudness range:\s*\n[\s\S]*?LRA:\s*([\-\d\.]+)\s*LU", stderr, re.IGNORECASE)
    if m:
        try:
            lra = float(m.group(1))
        except ValueError:
            lra = None
    else:
        m2 = re.search(r"\bLRA:\s*([\-\d\.]+)\s*LU\b", stderr)
        if m2:
            try:
                lra = float(m2.group(1))
            except ValueError:
                lra = None

    # True peak: look in the summary block under 'True peak' -> 'Peak:  -4.6 dBFS'
    true_peak = None
    m = re.search(r"True peak:\s*\n[\s\S]*?Peak:\s*([\-\d\.]+)\s*dBFS", stderr, re.IGNORECASE)
    if m:
        try:
            true_peak = float(m.group(1))
        except ValueError:
            true_peak = None
    else:
        # fallback: sometimes 'TPK:' or 'TPK' lines exist with values like 'TPK:  -4.6  -4.6 dBFS'
        m2 = re.search(r"TPK:\s*([\-\d\.]+)\s*[\-\d\.]*\s*dBFS", stderr)
        if m2:
            try:
                true_peak = float(m2.group(1))
            except ValueError:
                true_peak = None

    # Count true-peak clips: parse all TPK lines and count values >= 0.0 dB
    true_peak_clip_count = 0
    for line in stderr.splitlines():
        # Look for lines like: TPK:  -4.6  -4.6 dBFS
        m = re.search(r"TPK:\s*([\-\d\.]+)\s*([\-\d\.]+)?\s*dBFS", line)
        if m:
            try:
                left_peak = float(m.group(1))
                if left_peak >= 0.0:
                    true_peak_clip_count += 1
                if m.group(2):
                    right_peak = float(m.group(2))
                    if right_peak >= 0.0:
                        true_peak_clip_count += 1
            except (ValueError, TypeError):
                pass

    return {
        "integrated_loudness": integrated,
        "loudness_range": lra,
        "true_peak": true_peak,
        "true_peak_clip_count": true_peak_clip_count,
        "raw_stderr": stderr,
    }


def _round_metric(value, digits=2):
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return round(numeric, digits)


def build_result_payload(args, is_vod, stream_info, start_seconds, sample_start_time, sample_start_time_utc, samples, avg_db, peak_db, clip_count, clip_pct, clip_rate_per_sec, lufs, ad_stats):
    integrated_loudness = lufs.get("integrated_loudness") if lufs else None
    loudness_range = lufs.get("loudness_range") if lufs else None
    true_peak = lufs.get("true_peak") if lufs else None
    true_peak_clip_count = int(lufs.get("true_peak_clip_count", 0)) if lufs else 0
    dynamic_range = peak_db - avg_db
    true_peak_clip_rate_per_sec = (true_peak_clip_count / args.sample_seconds) if args.sample_seconds > 0 else 0.0
    true_peak_clipping_detected = bool(true_peak_clip_count or (true_peak is not None and true_peak >= 0.0))
    true_peak_near_limit = bool(true_peak is not None and -1.0 <= true_peak < 0.0)
    true_peak_available = true_peak is not None

    if true_peak_clipping_detected:
        true_peak_status = "clipping"
    elif true_peak_near_limit:
        true_peak_status = "near_limit"
    elif true_peak_available:
        true_peak_status = "ok"
    else:
        true_peak_status = "unavailable"

    is_file_mode = bool(getattr(args, "input_file", None))
    source_mode = "local_file" if is_file_mode else ("vod" if is_vod else "live")

    source = {
        "mode": source_mode,
        "channel": (stream_info.get("channel") if stream_info else None) or args.channel,
        "title": stream_info.get("title") if stream_info else None,
        "sampleStartTime": sample_start_time,
        "sampleStartTimeUtc": sample_start_time_utc,
    }
    if is_file_mode:
        source.update({
            "inputFile": os.path.abspath(args.input_file),
            "startOffsetSeconds": int(start_seconds),
            "startOffset": format_hhmmss(start_seconds),
        })
    elif is_vod:
        source.update({
            "vodUrl": args.vod_url,
            "vodId": stream_info.get("vod_id") if stream_info else None,
            "publishedAt": stream_info.get("published_at") if stream_info else None,
            "startOffsetSeconds": int(start_seconds),
            "startOffset": format_hhmmss(start_seconds),
        })

    return {
        "schemaVersion": 1,
        "meterConfigUrl": "/meter_config.json",
        "meterSvgUrl": "/loudness_meter.svg",
        "source": source,
        "analysis": {
            "sampleSeconds": int(args.sample_seconds),
            "totalSamples": int(len(samples)),
            "rms": {
                "averageDb": _round_metric(avg_db),
                "dynamicRangeDb": _round_metric(dynamic_range),
                "peakDb": _round_metric(peak_db),
            },
            "sampleClipping": {
                "detected": bool(clip_count),
                "noClippingDetected": not bool(clip_count),
                "count": int(clip_count),
                "percent": _round_metric(clip_pct, 6),
                "ratePerSecond": _round_metric(clip_rate_per_sec),
            },
            "adHandling": {
                "preRollDetected": bool(ad_stats.get("pre_roll_detected")),
                "preRollWaitSeconds": int(ad_stats.get("pre_roll_wait_seconds", 0)),
                "midRollDetected": bool(ad_stats.get("mid_roll_detected")),
                "midRollWaitSeconds": int(ad_stats.get("mid_roll_wait_seconds", 0)),
                "adEventCount": int(ad_stats.get("ad_event_count", 0)),
                "totalAdWaitSeconds": int(ad_stats.get("total_ad_wait_seconds", 0)),
            },
            "loudness": {
                "available": bool(lufs),
                "integratedLufs": _round_metric(integrated_loudness),
                "integrated_loudness": _round_metric(integrated_loudness),
                "loudnessRangeLu": _round_metric(loudness_range),
                "lraLu": _round_metric(loudness_range),
                "loudness_range": _round_metric(loudness_range),
                "truePeakDb": _round_metric(true_peak),
                "true_peak": _round_metric(true_peak),
                "truePeakAvailable": true_peak_available,
                "truePeakClipEventCount": true_peak_clip_count,
                "true_peak_clip_count": true_peak_clip_count,
                "truePeakClipRatePerSecond": _round_metric(true_peak_clip_rate_per_sec),
                "truePeakClippingDetected": true_peak_clipping_detected,
                "noTruePeakClippingDetected": true_peak_available and not true_peak_clipping_detected and not true_peak_near_limit,
                "truePeakNearLimit": true_peak_near_limit,
                "truePeakStatus": true_peak_status,
            },
        },
    }


def emit_result_payload(payload):
    print(f"{RESULT_JSON_PREFIX}{json.dumps(payload, ensure_ascii=True, separators=(',', ':'))}", flush=True)


def main():
    # Enable line-buffering for real-time output (equivalent to python -u or perl $| = 1)
    sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace', line_buffering=True)
    
    args = parse_args()
    global DEBUG
    DEBUG = bool(args.debug)
    is_file_mode = bool(args.input_file)
    is_vod = bool(args.vod_url) and not is_file_mode

    if is_file_mode and args.vod_url:
        print("Cannot use --input-file together with --vod-url.", file=sys.stderr)
        sys.exit(1)

    start_seconds = int(args.start_time or 0)
    file_default_duration_used = False

    if is_file_mode:
        resolved_input_file = resolve_input_file_path(args.input_file)
        if not resolved_input_file:
            print(f"Input file not found: {args.input_file}", file=sys.stderr)
            sys.exit(1)
        args.input_file = resolved_input_file

        if args.sample_seconds is None:
            args.sample_seconds = DEFAULT_FILE_ANALYSIS_LIMIT_SECONDS
            file_default_duration_used = True

        if args.sample_seconds > FILE_MODE_MAX_SAMPLE_SECONDS:
            print(
                f"sample_seconds must be <= {FILE_MODE_MAX_SAMPLE_SECONDS // 60} minutes ({FILE_MODE_MAX_SAMPLE_SECONDS} seconds) in --input-file mode",
                file=sys.stderr,
            )
            sys.exit(1)

        if not args.channel:
            args.channel = "(local-file)"
    else:
        if args.sample_seconds is None:
            args.sample_seconds = DEFAULT_SAMPLE_SECONDS
        if args.sample_seconds > MAX_SAMPLE_SECONDS:
            print(f"sample_seconds must be <= {MAX_SAMPLE_SECONDS // 60} minutes ({MAX_SAMPLE_SECONDS} seconds)", file=sys.stderr)
            sys.exit(1)
        if not args.channel:
            args.channel = DEFAULT_CHANNEL

    client_id = None
    token = None
    if not is_file_mode:
        client_id, token = resolve_credentials()
        if not client_id or not token:
            print(
                "client id and token must be provided via environment variables or config file",
                file=sys.stderr,
            )
            print(
                f"Config path: {CONFIG_PATH} | app-name: {APP_NAME} | token-name: {TOKEN_NAME}",
                file=sys.stderr,
            )
            sys.exit(1)

    ffmpeg_cmd = check_ffmpeg()

    stream_info = None
    if is_file_mode:
        stream_info = {
            "title": os.path.basename(args.input_file),
            "channel": "(local-file)",
            "published_at": None,
            "vod_id": None,
        }
    elif not is_vod:
        # Get stream info via Helix API for live channel mode
        print(f"Fetching stream info for '{args.channel}' from Helix API...", flush=True)
        stream_info, error_text = get_stream_info(args.channel, client_id, token)
        if not stream_info:
            if error_text and "invalid oauth token" in error_text.lower():
                if refresh_token_via_script():
                    # Reload credentials after refresh and retry once
                    client_id, token = resolve_credentials()
                    stream_info, error_text = get_stream_info(args.channel, client_id, token)
                    if not stream_info:
                        print("Token refresh did not resolve the API error.", file=sys.stderr)
                        sys.exit(1)
                else:
                    if obtain_new_token_via_script():
                        client_id, token = resolve_credentials()
                        stream_info, error_text = get_stream_info(args.channel, client_id, token)
                        if not stream_info:
                            print("Obtaining a new token did not resolve the API error.", file=sys.stderr)
                            sys.exit(1)
                    else:
                        print("Token refresh and new token generation both failed; aborting.", file=sys.stderr)
                        sys.exit(1)
            else:
                sys.exit(1)
    else:
        print(f"Processing VOD: {args.vod_url}")
        print(f"Start Offset: {format_hhmmss(start_seconds)} ({start_seconds} seconds)\n")
        vod_info, vod_err = get_vod_info(args.vod_url, client_id, token)
        if vod_info:
            stream_info = {
                "title": vod_info.get("title") or "(VOD)",
                "channel": vod_info.get("channel") or "(unknown)",
                "published_at": vod_info.get("published_at") or vod_info.get("created_at"),
                "vod_id": vod_info.get("id"),
            }
        else:
            if vod_err:
                print(f"Warning: could not fetch VOD metadata: {vod_err}")
            stream_info = {
                "title": "(VOD)",
                "channel": "(unknown)",
                "published_at": None,
                "vod_id": extract_vod_id(args.vod_url) or "(unknown)",
            }
    
    if is_file_mode:
        print(f"Processing input file: {args.input_file}")
        if start_seconds > 0:
            print(f"Start Offset: {format_hhmmss(start_seconds)} ({start_seconds} seconds)")
        if file_default_duration_used:
            print(
                "sample-seconds not provided; using safe default limit "
                f"{DEFAULT_FILE_ANALYSIS_LIMIT_SECONDS} seconds."
            )
        print(f"Starting ffmpeg local-file decode ({args.sample_seconds} seconds)...", flush=True)
        capture_result = capture_audio_from_file(
            args.input_file,
            ffmpeg_cmd,
            args.sample_seconds,
            start_seconds=start_seconds,
        )
        analysis_source = args.input_file
    else:
        # Get HLS URL via streamlink (pass credentials for authentication)
        source = args.vod_url if is_vod else args.channel
        print(f"Fetching HLS URL via streamlink...", flush=True)
        hls_url = get_hls_url(source, client_id, token, is_vod=is_vod)
        if not hls_url:
            sys.exit(1)

        # Capture and analyze audio (with ad detection)
        print(f"Starting ffmpeg audio capture ({args.sample_seconds} seconds)...", flush=True)
        capture_result = capture_audio_with_ad_handling(
            hls_url,
            ffmpeg_cmd,
            args.sample_seconds,
            start_seconds=start_seconds,
            is_vod=is_vod,
        )
        analysis_source = hls_url

    if not capture_result:
        sys.exit(1)
    samples, live_sample_start_utc, ad_stats = capture_result

    if is_file_mode:
        sample_start_time = format_hhmmss(start_seconds) if start_seconds > 0 else "00:00:00"
        sample_start_time_utc = None
    elif is_vod:
        sample_start_time = format_hhmmss(start_seconds)
        sample_start_time_utc = None
    else:
        sample_start_time_utc = (
            live_sample_start_utc.isoformat().replace("+00:00", "Z")
            if live_sample_start_utc else None
        )
        sample_start_time = sample_start_time_utc
    
    avg_db, peak_db = calculate_db(samples)
    # sample-level clipping detection (raw PCM hard clips)
    clip_count = sum(1 for s in samples if s >= 32767 or s <= -32768)
    clip_pct = (clip_count / len(samples) * 100.0) if samples else 0.0
    clip_rate_per_sec = (clip_count / args.sample_seconds) if args.sample_seconds > 0 else 0.0

    # Also run ffmpeg's ebur128 to compute LUFS / LRA / True Peak
    lufs = compute_lufs(
        analysis_source,
        ffmpeg_cmd,
        args.sample_seconds,
        start_seconds=start_seconds if (is_vod or is_file_mode) else None,
    )

    print("=" * 60, flush=True)
    print("AUDIO ANALYSIS RESULTS", flush=True)
    print("=" * 60, flush=True)
    if is_file_mode:
        print(f"Input File: {os.path.abspath(args.input_file)}")
        print(f"Start Offset: {format_hhmmss(start_seconds)} ({start_seconds} seconds)")
    elif is_vod:
        print(f"VOD URL: {args.vod_url}")
        if stream_info.get("vod_id"):
            print(f"VOD ID: {stream_info['vod_id']}")
        if stream_info.get("channel"):
            print(f"Channel: {stream_info['channel']}")
        if stream_info.get("published_at"):
            print(f"VOD Date (UTC): {stream_info['published_at']}")
        print(f"Start Offset: {format_hhmmss(start_seconds)} ({start_seconds} seconds)")
    else:
        print(f"Channel: {args.channel}")
    if sample_start_time:
        print(f"Sample Start Time: {sample_start_time}")
    print(f"Sample Duration: {args.sample_seconds} seconds")
    if is_file_mode:
        print("Ad Wait: not applicable for local-file mode")
    else:
        print(
            "Ad Wait: "
            f"pre-roll={ad_stats['pre_roll_wait_seconds']}s, "
            f"mid-roll={ad_stats['mid_roll_wait_seconds']}s, "
            f"total={ad_stats['total_ad_wait_seconds']}s, "
            f"events={ad_stats['ad_event_count']}"
        )
    print(f"Total Samples: {len(samples)}")
    print(f"\nRMS Average Level: {avg_db:.2f} dB")
    print(f"RMS Dynamic Range: {peak_db - avg_db:.2f} dB")
    print(f"RMS Peak Level: {peak_db:.2f} dB")
    if clip_count:
        print(
            f"*** SAMPLE HARD-CLIPS: {clip_count} samples "
            f"({clip_pct:.6f}% | {clip_rate_per_sec:.2f}/sec) ***"
        )
    else:
        print("No sample-level clipping detected.")

    if lufs:
        il = lufs.get("integrated_loudness")
        lra = lufs.get("loudness_range")
        tp = lufs.get("true_peak")
        tp_clip_count = lufs.get("true_peak_clip_count", 0)
        tp_clip_rate_per_sec = (tp_clip_count / args.sample_seconds) if args.sample_seconds > 0 else 0.0
        raw = lufs.get("raw_stderr", "")
        print("\nLUFS / Loudness Range / True Peak (via ffmpeg ebur128):")
        if il is not None:
            print(f"  Integrated Loudness (I): {il:.2f} LUFS")
        else:
            print("  Integrated Loudness (I): (not available)")
        if lra is not None:
            print(f"  Loudness Range: {lra:.2f} LU")
        else:
            print("  Loudness Range (LRA): (not available)")
        if tp is not None:
            print(f"  True Peak (TPK): {tp:.2f} dB")
            if tp >= 0.0:
                print(
                    "  *** TRUE-PEAK CLIP EVENTS: "
                    f"{tp_clip_count} frame events >= 0 dBTP "
                    f"({tp_clip_rate_per_sec:.2f}/sec) ***"
                )
            elif tp >= -1.0:
                print("  *** TRUE-PEAK NEAR LIMIT: (>= -1.0 dBTP) Clipping Risk. ***")
            else:
                print("  No True-peak clipping detected")
        else:
            print("  True Peak: (not available)")

        # If values look suspicious or true peak is missing, show ffmpeg's stderr for debugging
        suspicious = (
            tp is None or
            il is None or
            (isinstance(il, float) and il < -60) or
            (isinstance(lra, float) and lra == 0)
        )
        if suspicious:
            print("\n[DEBUG] ffmpeg ebur128 output (for debugging):")
            # print a reasonable amount
            for line in raw.splitlines()[-200:]:
                print("  ", line)
    else:
        print("\nLUFS metrics not available (ffmpeg ebur128 failed).")

    if args.quality_analysis:
        quality = compute_quality_metrics(samples, avg_db, peak_db, lufs)
        print("\nQuality Diagnostics (experimental):")
        if not quality:
            print("  Not enough data to compute quality diagnostics.")
        else:
            crest_factor_db = quality.get("crest_factor_db")
            print("  Focus: foundational dynamics, clipping/flat-top evidence, limiter stress, and stereo integrity")
            if crest_factor_db is not None:
                print(f"  Crest Factor: {crest_factor_db:.2f} dB")
            else:
                print("  Crest Factor: (not available)")
            print(
                "  Near-Ceiling Samples (>=95% FS): "
                f"{quality['near_ceiling_count']} ({quality['near_ceiling_percent']:.6f}%)"
            )
            print(
                "  Hard-Clip Samples: "
                f"{quality['hard_clip_count']} ({quality['hard_clip_percent']:.6f}%)"
            )
            print(
                "  Hard-Clip Runs (>=3 consecutive samples): "
                f"{quality['hard_clip_run_count']} ({quality['hard_clip_run_percent']:.6f}% samples)"
            )

            tp_dbg = quality.get("true_peak_db")
            if isinstance(tp_dbg, (int, float)):
                print(
                    "  True-Peak Reference: "
                    f"{tp_dbg:.2f} dBTP, clip events={quality['true_peak_clip_events']}"
                )
            else:
                print("  True-Peak Reference: unavailable")

            print(
                "  Clipping-Like Flat-Top Runs: "
                f"{quality['clipping_like_flat_top_run_count']} ({quality['clipping_like_flat_top_percent']:.6f}% samples)"
            )
            print(
                "  Limited-Like Flat-Top Runs: "
                f"{quality['limited_like_flat_top_run_count']} ({quality['limited_like_flat_top_percent']:.6f}% samples)"
            )
            print(f"  Limiter Pressure Score: {quality['limiter_pressure_score']:.1f}/100")

            left_rms_db = quality.get("left_rms_db")
            right_rms_db = quality.get("right_rms_db")
            lr_balance_db = quality.get("lr_balance_db")
            if isinstance(left_rms_db, (int, float)) and isinstance(right_rms_db, (int, float)):
                print(f"  Left Channel RMS: {left_rms_db:.2f} dB")
                print(f"  Right Channel RMS: {right_rms_db:.2f} dB")
            else:
                print("  Left/Right Channel RMS: unavailable")
            if isinstance(lr_balance_db, (int, float)):
                print(f"  L/R Balance Difference: {lr_balance_db:.2f} dB")
            else:
                print("  L/R Balance Difference: unavailable")

            phase_correlation = quality.get("phase_correlation")
            mono_loss_db = quality.get("mono_loss_db")
            if isinstance(phase_correlation, (int, float)):
                print(f"  Stereo Phase Correlation: {phase_correlation:.3f}")
            else:
                print("  Stereo Phase Correlation: unavailable")
            if isinstance(mono_loss_db, (int, float)):
                print(f"  Mono Fold-Down Loss: {mono_loss_db:.2f} dB")
            else:
                print("  Mono Fold-Down Loss: unavailable")

            # Interpret quality signals with warnings
            if quality["digital_clipping_present"]:
                print("  [WARNING] Surviving digital clipping evidence is present.")
            else:
                print("  [OK] No surviving digital clipping evidence detected.")

            if quality["attenuated_clipping_like_suspected"]:
                print("  [WARNING] Flat-top peaks suggest possible upstream clipping that was later attenuated.")

            if quality["hard_limited_flat_top_suspected"]:
                print("  [WARNING] Flat-top / peak-shaved structure suggests possible aggressive hard limiting.")

            if not quality["attenuated_clipping_like_suspected"] and not quality["hard_limited_flat_top_suspected"]:
                print("  [OK] No strong flat-top peak-shaving signal detected.")

            if quality["limiter_abuse_suspected"]:
                print("  [WARNING] Limiter abuse / over-limiting suspected (moderate confidence).")
            else:
                print("  [OK] No strong over-limiting signal detected.")

            if quality["phase_cancellation_severe"]:
                print("  [WARNING] Severe stereo phase cancellation risk for mono fold-down.")
            elif quality["phase_cancellation_suspected"]:
                print("  [WARNING] Stereo phase cancellation risk detected (moderate confidence).")
            else:
                print("  [OK] No strong mono compatibility issue detected.")

            if quality["stereo_imbalance_severe"]:
                print("  [WARNING] Severe left/right channel imbalance detected.")
            elif quality["stereo_imbalance_suspected"]:
                print("  [WARNING] Left/right channel imbalance detected.")
            else:
                print("  [OK] Left/right channel balance is within normal range.")

    emit_result_payload(
        build_result_payload(
            args,
            is_vod,
            stream_info,
            start_seconds,
            sample_start_time,
            sample_start_time_utc,
            samples,
            avg_db,
            peak_db,
            clip_count,
            clip_pct,
            clip_rate_per_sec,
            lufs,
            ad_stats,
        )
    )

    print("=" * 60)


if __name__ == "__main__":
    main()
