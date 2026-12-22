#!/usr/bin/env python3
import json, os, re, shutil, signal, subprocess, sys, threading, time
from collections import deque
from datetime import datetime
from http.cookiejar import MozillaCookieJar

import api_server
import youtube_upload
from ytdlp_log_summary import summarize_ytdlp_log

# Upload helpers import this name; point it at the running script module.
if __name__ == "__main__":
    sys.modules["livemonitor_server"] = sys.modules[__name__]

log_level = api_server.log_level

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PROJECT_DIR, "config.json")
# deploy/setup.sh installs yt-dlp into this venv and ffmpeg with apt.  Keep
# fallbacks so `python3 livemonitor_server.py` also remains useful outside it.
YTDLP_BIN = (os.path.join(PROJECT_DIR, ".venv", "bin", "yt-dlp")
             if os.path.isfile(os.path.join(PROJECT_DIR, ".venv", "bin", "yt-dlp"))
             else (shutil.which("yt-dlp") or os.path.expanduser("~/.local/bin/yt-dlp")))
FFMPEG_BIN = "/usr/bin/ffmpeg" if os.path.isfile("/usr/bin/ffmpeg") else (shutil.which("ffmpeg") or "ffmpeg")
FFPROBE_BIN = "/usr/bin/ffprobe" if os.path.isfile("/usr/bin/ffprobe") else (shutil.which("ffprobe") or "ffprobe")
LOG_BUFFER = deque(maxlen=2000)
LOG_LOCK = threading.Lock()
STATE = {}
STATE_LOCK = threading.Lock()
CONFIG_LOCK = threading.Lock()
CONTROL = {}
STOP_GRACE_SECONDS = 120
STOP_TERM_SECONDS = 15
STARTED_AT = int(time.time())
GLOBALS = {}
GLOBALS["youtube_upload"] = {"enabled": False, "privacy": "private"}
GLOBALS["youtube_upload_state_file"] = ""
BLOCKED_PAGE_CHECKS = {}
FALLBACK_CHECK_AT = {}
FALLBACK_NOT_LIVE_AT = {}
FALLBACK_LAST_SUMMARY = {}
FALLBACK_FAILURE_KIND = {}
WORKING_CLIENTS = {}
LIVE_CHECK_PROXY_FAILURES = {}
PLAYER_CLIENTS = ("default", "tv", "mweb", "android_vr")


def server_version():
    """Return the checked-out git revision without making startup depend on git."""
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"],
                                       cwd=os.path.dirname(CONFIG_PATH), text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def load_config():
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)


def youtube_backlog_config(config):
    settings = {"enabled": False, "per_day": 4, "file": "youtube_backlog.json"}
    settings.update(config.get("youtube_backlog") or {})
    path = settings.get("file", "youtube_backlog.json")
    if not os.path.isabs(path):
        path = os.path.join(PROJECT_DIR, path)
    settings["file"] = path
    return settings


def save_channels_to_config(channels_list):
    with CONFIG_LOCK:
        cfg = load_config()
        cfg["channels"] = channels_list
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, CONFIG_PATH)


def log(channel_name, message):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{channel_name}] {message}"
    with LOG_LOCK:
        LOG_BUFFER.append(line)
    print(line, flush=True)


def log_ytdlp_summary(channel_name, debug_path):
    """Write a short summary of the yt-dlp debug log into the server log."""
    try:
        for line in summarize_ytdlp_log(debug_path):
            log(channel_name, line)
    except Exception as error:
        log(channel_name, f"Could not summarise the yt-dlp debug log: {error}")


def get_logs(limit):
    with LOG_LOCK:
        return list(LOG_BUFFER)[-limit:]


def clear_logs():
    with LOG_LOCK:
        removed = len(LOG_BUFFER)
        LOG_BUFFER.clear()
        LOG_BUFFER.append("Server log cleared from the app.")
        return removed


def set_state(name, **kwargs):
    with STATE_LOCK:
        STATE.setdefault(name, {}).update(kwargs)


def _safe_proxy_error(error, proxy):
    """Keep proxy diagnostics useful without exposing configured proxy details."""
    message = str(error)
    if proxy:
        message = message.replace(str(proxy), "[proxy]")
    message = re.sub(r"(?i)https?://[^\s/@]+(?::[^\s/@]*)?@[^\s,)]+", "[proxy]", message)
    message = re.sub(r"(?i)https?://[^\s,)]+", "[proxy]", message)
    return message[:200]


def get_status():
    with STATE_LOCK:
        channels = [dict(v, name=k) for k, v in STATE.items()]
    for c in channels:
        c.pop("base_name", None)
        c.setdefault("last_check_at", 0.0)
        c.setdefault("last_live_at", 0.0)
        c.setdefault("blocked_since", 0.0)
        # Android displays JSON null literally.  These fields are always text.
        for field in ("title", "last_error", "video_id"):
            c[field] = c.get(field) or ""
    return {"server_time": int(time.time()), "started_at": STARTED_AT,
            "version": GLOBALS.get("version", "unknown"), "channels": channels}


def active_prefixes():
    with STATE_LOCK:
        return [s["base_name"] for s in STATE.values()
                if s.get("base_name") and s.get("status") in ("recording", "finalizing")]


def sanitize_filename(name, max_len=100):
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
    return name[:max_len] if name else "Live_Stream"


def format_selector(quality):
    quality = (quality or "480p").lower()
    if quality == "best":
        return "bestvideo+bestaudio/best"
    heights = {"360p": 360, "480p": 480, "720p": 720, "1080p": 1080}
    h = heights.get(quality, 480)
    return f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"


def extract_balanced_json(html, marker):
    idx = html.find(marker)
    if idx == -1:
        return None
    start = html.find("{", idx)
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(html)):
        ch = html[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start:i + 1])
                except json.JSONDecodeError:
                    return None
    return None


def extract_player_response(html):
    """Parse only an actual ytInitialPlayerResponse assignment."""
    match = re.search(r"ytInitialPlayerResponse\s*=\s*\{", html)
    if not match:
        return None
    return extract_balanced_json(html[match.start():], "=")


STREAM_PROP_KEYS = (
    "latencyClass", "isLowLatencyLiveStream", "isLiveDvrEnabled",
    "isLiveContent", "startTimestamp",
)


def extract_stream_props(html):
    """Extract selected stream properties from YouTube HTML without parsing the page."""
    values = {}
    for key in STREAM_PROP_KEYS:
        match = re.search(
            r'"' + re.escape(key) + r'"\s*:\s*("(?:\\.|[^"\\])*"|true|false|null|-?\d+(?:\.\d+)?)',
            html,
        )
        if not match:
            values[key] = "n/a"
            continue
        raw = match.group(1)
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        values[key] = "n/a" if value is None else str(value)
    return values


def _stream_props_worker(channel_name, video_id, proxy):
    """Fetch and log stream properties off the recording thread."""
    try:
        import requests

        url = f"https://www.youtube.com/watch?v={video_id}"
        options = {
            "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            "timeout": 20,
        }
        cookie_path = GLOBALS.get("cookies_file", "")
        if cookie_path and os.path.isfile(cookie_path):
            cookie_jar = MozillaCookieJar(cookie_path)
            cookie_jar.load(ignore_discard=True, ignore_expires=True)
            options["cookies"] = cookie_jar

        def request(using_proxy):
            request_options = dict(options)
            if using_proxy:
                request_options["proxies"] = {"http": proxy, "https": proxy}
            response = requests.get(url, **request_options)
            if response.status_code != 200:
                raise RuntimeError(f"HTTP {response.status_code}")
            return response

        try:
            response = request(bool(proxy))
        except Exception as error:
            if not proxy or ("proxy" not in str(error).lower()
                             and not isinstance(error, requests.exceptions.ProxyError)):
                raise
            response = request(False)

        values = extract_stream_props(response.text)
        log(channel_name, "stream-props: " + " ".join(
            f"{label}={values[key]}" for label, key in (
                ("latencyClass", "latencyClass"),
                ("lowLatency", "isLowLatencyLiveStream"),
                ("dvr", "isLiveDvrEnabled"),
                ("liveContent", "isLiveContent"),
                ("startTimestamp", "startTimestamp"),
            )
        ))
    except Exception as error:
        log(channel_name, f"stream-props: lookup failed ({type(error).__name__})")


def check_live(channel_url, proxy, channel_name):
    import requests
    def request(using_proxy):
        options = dict(request_options)
        if using_proxy:
            options["proxies"] = {"http": proxy, "https": proxy}
        return requests.get(channel_url, **options)

    proxy_failed = False
    try:
        request_options = {
            "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            "timeout": 20,
        }
        resp = request(bool(proxy))
    except Exception as e:
        # A configured proxy gets exactly one direct retry.  This is useful
        # when the local proxy has restarted, but avoids hiding other errors.
        if proxy and ("proxy" in str(e).lower() or isinstance(e, requests.exceptions.ProxyError)):
            proxy_failed = True
            failure = _safe_proxy_error(e, proxy)
            now = time.time()
            state = LIVE_CHECK_PROXY_FAILURES.get(channel_name)
            if state is None:
                LIVE_CHECK_PROXY_FAILURES[channel_name] = {
                    "count": 1, "window_count": 1, "summary_at": now
                }
                log(channel_name, f"live-check via proxy failed: {failure}; retrying directly")
            else:
                state["count"] += 1
                state["window_count"] += 1
                if now - state["summary_at"] >= 3600:
                    log(channel_name, f"live-check: proxy failed {state['window_count']} times in the last 60 min, direct checks OK")
                    state["window_count"] = 0
                    state["summary_at"] = now
            try:
                resp = request(False)
            except Exception as direct_error:
                log(channel_name, f"live-check direct retry failed: {_safe_proxy_error(direct_error, proxy)}")
                set_state(channel_name, last_error=f"request failed: {direct_error}")
                return None
        else:
            log(channel_name, f"live-check request failed: {e}")
            set_state(channel_name, last_error=f"request failed: {e}")
            return None

    if resp.status_code != 200:
        log(channel_name, f"live-check got HTTP {resp.status_code}")
        set_state(channel_name, last_error=f"HTTP {resp.status_code}",
                  backoff_seconds=300 if resp.status_code == 429 else 0)
        return None

    if not proxy_failed and channel_name in LIVE_CHECK_PROXY_FAILURES:
        previous = LIVE_CHECK_PROXY_FAILURES.pop(channel_name)
        if previous["count"]:
            log(channel_name, f"live-check: proxy working again ({previous['count']} failures)")

    data = extract_player_response(resp.text)
    if not data:
        if (resp.status_code == 200
                and "consent.youtube.com" not in getattr(resp, "url", "")
                and "ytInitialData" in resp.text):
            blocked = BLOCKED_PAGE_CHECKS.pop(channel_name, None)
            if blocked:
                log(channel_name, f"page check recovered after {blocked['count']} blocked checks")
            set_state(channel_name, last_error=None, backoff_seconds=0, blocked_since=0.0)
            return None
        _log_blocked_page(channel_name, "unexpected page: no player data (possibly consent or bot-check)")
        set_state(channel_name, last_error="unexpected page: no player data", backoff_seconds=300)
        return None

    video_details = data.get("videoDetails") or {}
    if proxy_failed and video_details.get("isLiveContent"):
        log(channel_name, "live-check succeeded directly after proxy failure")
    playability = data.get("playabilityStatus") or {}
    streaming_data = data.get("streamingData") or {}

    playability_reason = str(playability.get("reason", ""))
    if (playability.get("status") == "LOGIN_REQUIRED"
            or "not a bot" in playability_reason.lower()):
        live_info = fallback_check_live(channel_url, proxy, channel_name)
        if live_info:
            return live_info
        failure_kind = FALLBACK_FAILURE_KIND.get(channel_name, "transient")
        now = time.time()
        if (channel_name in FALLBACK_NOT_LIVE_AT
                and now - FALLBACK_NOT_LIVE_AT[channel_name] <= 120):
            set_state(channel_name, last_error=None, backoff_seconds=0, blocked_since=0.0)
            return None
        if failure_kind == "bot_check":
            set_state(channel_name, blocked_since=STATE.get(channel_name, {}).get("blocked_since") or now)
            _log_blocked_page(channel_name, "blocked by YouTube: sign in to confirm you're not a bot (backoff)")
            set_state(channel_name, last_error="blocked by YouTube (bot check)", backoff_seconds=300)
        else:
            set_state(channel_name, last_error="live check failed (proxy or network)", backoff_seconds=60)
        return None

    video_id = video_details.get("videoId", "")
    if not video_id:
        _log_blocked_page(channel_name, "unexpected page: player data has no video id")
        set_state(channel_name, last_error="unexpected page: no video id", backoff_seconds=300)
        return None

    blocked = BLOCKED_PAGE_CHECKS.pop(channel_name, None)
    if blocked:
        log(channel_name, f"page check recovered after {blocked['count']} blocked checks")

    status_ok = playability.get("status", "") == "OK"
    is_live_content = bool(video_details.get("isLiveContent"))
    has_playable = bool(
        streaming_data.get("hlsManifestUrl")
        or streaming_data.get("formats")
        or streaming_data.get("adaptiveFormats")
    )

    if not (status_ok and is_live_content and has_playable):
        # This is a successful non-live check, not an error.
        set_state(channel_name, last_error=None, backoff_seconds=0, blocked_since=0.0)
        return None

    set_state(channel_name, last_error=None, backoff_seconds=0, blocked_since=0.0)
    return {"video_id": video_id, "title": video_details.get("title", video_id)}


def _cookies_args():
    path = GLOBALS.get("cookies_file", "")
    return ["--cookies", path] if path and os.path.isfile(path) else []


def _run_repair_ytdlp(args, proxy, channel_name=None):
    """Run one repair yt-dlp command with one direct retry for proxy failures."""
    command = [YTDLP_BIN, "--no-update", "--force-ipv4"] + _cookies_args()
    if proxy:
        command += ["--proxy", proxy]
    command += args
    result = subprocess.run(command, capture_output=True, text=True, timeout=180, check=False)
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    if proxy and result.returncode and "proxy" in output.lower():
        if channel_name:
            log(channel_name, "repair: proxy request failed; retrying directly")
        direct = command[:]
        index = direct.index("--proxy")
        del direct[index:index + 2]
        result = subprocess.run(direct, capture_output=True, text=True, timeout=180, check=False)
        if channel_name and result.returncode == 0:
            log(channel_name, "repair: direct retry succeeded")
    return result


def _repair_error_text(error):
    parts = [str(error)]
    for attr in ("stdout", "stderr", "output"):
        value = getattr(error, attr, "")
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        parts.append(str(value or ""))
    return " ".join(parts).lower()


def _finished_video_info(video_id, proxy, channel_name=None):
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        result = _run_repair_ytdlp(
            ["--skip-download", "--no-warnings", "--print", "%(duration)s %(live_status)s", url],
            proxy, channel_name=channel_name)
    except Exception as error:
        if "private" in _repair_error_text(error) or "unavailable" in _repair_error_text(error):
            return None, None, "unavailable"
        raise
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    lowered = output.lower()
    if "private" in lowered or "unavailable" in lowered:
        return None, None, "unavailable"
    if result.returncode:
        return None, None, "error"
    fields = (result.stdout or "").strip().split()
    if len(fields) < 2:
        return None, None, None
    try:
        duration = float(fields[0])
    except (TypeError, ValueError):
        return None, fields[-1], None
    return duration, fields[-1], None


def _audio_length_seconds(path):
    result = subprocess.run(
        [FFPROBE_BIN, "-v", "error", "-select_streams", "a:0", "-count_packets",
         "-show_entries", "stream=nb_read_packets,sample_rate", "-of", "json", path],
        capture_output=True, text=True, timeout=60, check=True)
    streams = json.loads(result.stdout or "{}").get("streams", [])
    if not streams:
        raise ValueError("no audio stream")
    packets = int(streams[0]["nb_read_packets"])
    sample_rate = int(streams[0]["sample_rate"])
    if sample_rate <= 0:
        raise ValueError("invalid audio sample rate")
    return packets * 1024 / sample_rate


def _finished_video_repair_worker(channel_name, video_id, title, proxy, output_dir, quality,
                                  recording_path, initial_wait=300, retry_wait=600, max_tries=36):
    """Repair an incomplete live recording from its finished VOD, off the monitor thread."""
    try:
        original_name = os.path.basename(recording_path)
        stem, ext = os.path.splitext(original_name)
        if stem.endswith("_joined"):
            return
        joined_path = os.path.join(output_dir, f"{stem}_joined{ext}")
        if os.path.isfile(joined_path):
            return
        time.sleep(initial_wait)
        try:
            recorded_seconds = _audio_length_seconds(recording_path)
        except Exception as error:
            log(channel_name, f"repair: cannot read recording audio length ({type(error).__name__})")
            return

        repair_dir = os.path.join(output_dir, ".repair")
        downloads = 0
        for attempt in range(1, max_tries + 1):
            log(channel_name, f"repair: try {attempt}/{max_tries}; downloads {downloads}/3")
            try:
                stated_seconds, live_status, error_kind = _finished_video_info(video_id, proxy, channel_name)
            except Exception as error:
                log(channel_name, f"repair: metadata lookup failed ({type(error).__name__})")
                stated_seconds, live_status, error_kind = None, None, None
            if error_kind == "unavailable":
                log(channel_name, "repair: video not available")
                return
            if live_status != "was_live" or stated_seconds is None:
                duration_text = "n/a" if stated_seconds is None else f"{int(stated_seconds)}s"
                log(channel_name, f"repair: metadata not ready (status={live_status or 'n/a'}; duration={duration_text})")
            else:
                diff = stated_seconds - recorded_seconds
                if diff <= 20:
                    log(channel_name, f"repair: recording complete (diff {int(round(diff))}s)")
                    return
                if downloads >= 3:
                    log(channel_name, "repair: download limit reached (3/3)")
                elif shutil.disk_usage(output_dir).free < 2 * 1024 ** 3:
                    log(channel_name, "repair: download skipped (free disk under 2 GB)")
                else:
                    os.makedirs(repair_dir, exist_ok=True)
                    repaired_path = os.path.join(repair_dir, f"{video_id}.mkv")
                    try:
                        if os.path.exists(repaired_path):
                            os.remove(repaired_path)
                        url = f"https://www.youtube.com/watch?v={video_id}"
                        downloads += 1
                        result = _run_repair_ytdlp(
                            ["--no-warnings", "-f", format_selector(quality), "--remux-video", "mkv",
                             "-o", repaired_path, url], proxy, channel_name=channel_name)
                        output = f"{result.stdout or ''}\n{result.stderr or ''}"
                        if "private" in output.lower() or "unavailable" in output.lower():
                            log(channel_name, "repair: video not available")
                            try:
                                if os.path.exists(repaired_path):
                                    os.remove(repaired_path)
                            except OSError:
                                pass
                            return
                        if result.returncode or not os.path.isfile(repaired_path):
                            log(channel_name, f"repair: download {downloads}/3 failed (exit {result.returncode})")
                        else:
                            try:
                                repaired_seconds = _audio_length_seconds(repaired_path)
                            except Exception as error:
                                repaired_seconds = None
                                log(channel_name, f"repair: download verification failed ({type(error).__name__})")
                            if (repaired_seconds is not None
                                    and abs(stated_seconds - repaired_seconds) <= 20
                                    and repaired_seconds > recorded_seconds):
                                destination = joined_path
                                suffix = 1
                                while os.path.exists(destination):
                                    destination = os.path.join(output_dir, f"{stem}_joined_{suffix}{ext}")
                                    suffix += 1
                                os.replace(repaired_path, destination)
                                log(channel_name, f"repair: saved {os.path.basename(destination)} ({int(repaired_seconds)} s vs original {int(recorded_seconds)} s)")
                                return
                            if repaired_seconds is not None:
                                reason = (f"length {int(repaired_seconds)}s differs from stated {int(stated_seconds)}s"
                                          if abs(stated_seconds - repaired_seconds) > 20
                                          else f"length {int(repaired_seconds)}s is not longer than recording {int(recorded_seconds)}s")
                                log(channel_name, f"repair: download verification failed ({reason})")
                        try:
                            if os.path.exists(repaired_path):
                                os.remove(repaired_path)
                        except OSError:
                            pass
                    except Exception as error:
                        if "private" in _repair_error_text(error) or "unavailable" in _repair_error_text(error):
                            log(channel_name, "repair: video not available")
                            try:
                                if os.path.exists(repaired_path):
                                    os.remove(repaired_path)
                            except OSError:
                                pass
                            return
                        log(channel_name, f"repair: download or save failed ({type(error).__name__})")
                        try:
                            if os.path.exists(repaired_path):
                                os.remove(repaired_path)
                        except OSError:
                            pass
            if attempt < max_tries:
                time.sleep(retry_wait)
        log(channel_name, f"repair: stopped after {max_tries}/{max_tries} tries")
    except Exception as error:
        log(channel_name, f"repair: worker failed ({type(error).__name__})")


def _start_finished_video_repair(channel_name, video_id, title, proxy, output_dir, quality, recording_path):
    channel = next((c for c in GLOBALS.get("channels", []) if c.get("name") == channel_name), {})
    if (GLOBALS.get("youtube_upload", {}).get("enabled") and channel.get("youtube_upload", True)
            and recording_path and recording_path.lower().endswith((".mkv", ".mp4"))):
        watch_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else channel.get("url", "")
        youtube_upload.start_upload(channel_name, watch_url, recording_path)
    if not GLOBALS.get("repair_with_finished_video", True):
        return
    if not recording_path or not recording_path.lower().endswith(".mkv"):
        return
    log(channel_name, "repair: scheduled (first try in 300s; up to 36 tries)")
    worker = threading.Thread(
        target=_finished_video_repair_worker,
        args=(channel_name, video_id, title, proxy, output_dir, quality, recording_path),
        daemon=True,
    )
    try:
        worker.start()
    except Exception as error:
        log(channel_name, f"repair: could not start worker ({type(error).__name__})")


def _looks_like_bot_check(text):
    text = (text or "").lower()
    return ("login_required" in text or "not a bot" in text
            or "confirm you're not a bot" in text
            or "confirm that you're not a bot" in text)


def _proxy_failure_in_output(text):
    text = (text or "").lower()
    return "unable to connect to proxy" in text or "tunnel connection failed" in text


def _fallback_failure_kind(outcomes):
    kinds = {outcome[1] if isinstance(outcome, (tuple, list)) else outcome
             for outcome in outcomes}
    if "bot_check" in kinds:
        return "bot_check"
    if "not_live" in kinds:
        return "not_live"
    return "transient"


def _fallback_output_reason(output):
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    reason = lines[-1] if lines else "no output"
    cookie_path = GLOBALS.get("cookies_file", "")
    if cookie_path:
        reason = reason.replace(cookie_path, "<cookies>")
    return " ".join(reason.split())[:120]


def _log_fallback_summary(channel_name, outcomes, live_info=None):
    cookies_in_use = bool(_cookies_args())
    if live_info:
        summary = f"fallback check: {live_info['client']}=live (video {live_info['video_id']})"
    else:
        entries = []
        for client, outcome, reason in outcomes:
            entry = f"{client}={outcome}"
            if outcome in ("error", "not_live"):
                entry += f" ({reason})"
            entries.append(entry)
        summary = "fallback check: " + " ".join(entries)
    summary += f" cookies={'yes' if cookies_in_use else 'no'}"
    now = time.time()
    previous = FALLBACK_LAST_SUMMARY.get(channel_name)
    if previous is None or previous[0] != summary or now - previous[1] >= 3600:
        log(channel_name, summary)
        FALLBACK_LAST_SUMMARY[channel_name] = (summary, now)


def fallback_check_live(channel_url, proxy, channel_name):
    now = time.time()
    cooldown = 60 if FALLBACK_FAILURE_KIND.get(channel_name) in ("transient", "not_live", "live") else 300
    if channel_name in FALLBACK_CHECK_AT and now - FALLBACK_CHECK_AT[channel_name] < cooldown:
        return None
    FALLBACK_CHECK_AT[channel_name] = now
    output = ""
    saw_bot_check = False
    outcomes = []
    for client in PLAYER_CLIENTS:
        cmd = [YTDLP_BIN, "--simulate", "--print", "%(is_live)s\t%(id)s\t%(title)s",
               "--no-warnings", "--force-ipv4", "--no-update"] + _cookies_args()
        if client != "default":
            cmd += ["--extractor-args", f"youtube:player_client={client}"]
        if proxy:
            cmd += ["--proxy", proxy]
        cmd.append(channel_url)
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        except subprocess.TimeoutExpired as e:
            output = f"{e.stdout or ''}\n{e.stderr or ''}"
            outcomes.append((client, "timeout", ""))
            continue
        except Exception as e:
            output = str(e)
            outcomes.append((client, "error", _fallback_output_reason(output)))
            continue
        output = f"{result.stdout or ''}\n{result.stderr or ''}"
        saw_bot_check = saw_bot_check or _looks_like_bot_check(output)
        direct_after_proxy_failure = False
        if proxy and result.returncode and "proxy" in output.lower():
            log(channel_name, "yt-dlp live-check via proxy failed; retrying directly")
            direct_cmd = cmd[:]
            direct_cmd[direct_cmd.index("--proxy"):direct_cmd.index("--proxy") + 2] = []
            try:
                result = subprocess.run(direct_cmd, capture_output=True, text=True, timeout=30, check=False)
                direct_after_proxy_failure = True
                output = f"{result.stdout or ''}\n{result.stderr or ''}"
                saw_bot_check = saw_bot_check or _looks_like_bot_check(output)
            except Exception as e:
                output = str(e)
                outcomes.append((client, "error", _fallback_output_reason(output)))
                continue
        outcome = None
        for line in (result.stdout or "").splitlines():
            fields = line.split("\t", 2)
            valid_id = len(fields) == 3 and re.fullmatch(r"[A-Za-z0-9_-]{6,20}", fields[1].strip())
            if len(fields) == 3 and fields[0].strip().lower() == "true" and valid_id:
                outcome = "live"
                if direct_after_proxy_failure:
                    log(channel_name, "yt-dlp live-check succeeded directly after proxy failure")
                WORKING_CLIENTS[channel_name] = client
                set_state(channel_name, last_error=None, backoff_seconds=0, blocked_since=0.0)
                BLOCKED_PAGE_CHECKS.pop(channel_name, None)
                live_info = {"video_id": fields[1].strip(), "title": fields[2].strip() or fields[1].strip(),
                             "client": client}
                _log_fallback_summary(channel_name, outcomes, live_info)
                FALLBACK_NOT_LIVE_AT.pop(channel_name, None)
                FALLBACK_FAILURE_KIND[channel_name] = "live"
                return {"video_id": live_info["video_id"], "title": live_info["title"]}
        if outcome is None:
            lower_output = output.lower()
            if _looks_like_bot_check(output):
                outcome = "bot_check"
            elif "not currently live" in lower_output or (
                    result.returncode == 0 and any(
                        line.strip().split("\t", 1)[0].strip().lower() == "false"
                        for line in (result.stdout or "").splitlines() if line.strip())):
                outcome = "not_live"
            else:
                outcome = "error"
        reason = _fallback_output_reason(output) if outcome in ("error", "not_live") else ""
        outcomes.append((client, outcome, reason))
        if outcome == "not_live":
            FALLBACK_FAILURE_KIND[channel_name] = "not_live"
            FALLBACK_NOT_LIVE_AT[channel_name] = now
            BLOCKED_PAGE_CHECKS.pop(channel_name, None)
            set_state(channel_name, last_error=None, backoff_seconds=0, blocked_since=0.0)
            _log_fallback_summary(channel_name, outcomes)
            return None
    _log_fallback_summary(channel_name, outcomes)
    FALLBACK_NOT_LIVE_AT.pop(channel_name, None)
    failure_kind = _fallback_failure_kind(outcomes)
    FALLBACK_FAILURE_KIND[channel_name] = failure_kind
    if failure_kind == "bot_check":
        set_state(channel_name, last_error="blocked by YouTube (bot check)", backoff_seconds=300,
                  blocked_since=STATE.get(channel_name, {}).get("blocked_since") or time.time())
    return None


def _log_blocked_page(channel_name, message):
    now = time.time()
    blocked = BLOCKED_PAGE_CHECKS.get(channel_name)
    if blocked is None:
        BLOCKED_PAGE_CHECKS[channel_name] = {"count": 1, "started_at": now, "last_logged_at": now}
        log(channel_name, message)
        return
    blocked["count"] += 1
    if now - blocked["last_logged_at"] >= 3600:
        since = datetime.fromtimestamp(blocked["started_at"]).strftime("%H:%M")
        log(channel_name, f"{message} (still blocked; {blocked['count']} checks since {since})")
        blocked["last_logged_at"] = now


def record_stream(channel_name, video_id, title, proxy, output_dir, quality):
    os.makedirs(output_dir, exist_ok=True)
    required = int(GLOBALS.get("min_free_gb", 3)) * 1024 ** 3
    if shutil.disk_usage(output_dir).free < required:
        message = f"not enough free disk space (need {GLOBALS.get('min_free_gb', 3)} GB)"
        log(channel_name, message)
        set_state(channel_name, last_error=message)
        return False
    now = datetime.now()
    base_name = sanitize_filename(title) + "_" + now.strftime("%d%m%Y") + "_" + now.strftime("%H-%M-%S")
    debug_dir = os.path.join(PROJECT_DIR, "ytdlp-logs")
    os.makedirs(debug_dir, exist_ok=True)
    debug_path = os.path.join(debug_dir, base_name + ".log")
    try:
        prune_ytdlp_logs(debug_dir, keep=19)
    except OSError as error:
        log(channel_name, f"Could not prune old yt-dlp debug logs: {error}")
    log(channel_name, f"yt-dlp debug log: {debug_path}")
    output_template = os.path.join(output_dir, base_name + ".%(ext)s")
    video_url = f"https://youtube.com/watch?v={video_id}"

    cmd = [
        YTDLP_BIN, "-v", "--force-ipv4", "--no-update",
        "-f", format_selector(quality),
        "--hls-use-mpegts", "--hls-prefer-native",
        "--skip-unavailable-fragments", "--fragment-retries", "3",
        "--live-from-start",
        "--retries", "3", "--extractor-retries", "10", "--file-access-retries", "3",
        "--retry-sleep", "5", "--retry-sleep", "extractor:exp=2:30", "--socket-timeout", "10",
        "--no-part", "--force-overwrites",
        "-o", output_template, video_url,
    ]
    cmd.extend(_cookies_args())
    working_client = WORKING_CLIENTS.get(channel_name, "default")
    if working_client != "default":
        cmd[1:1] = ["--extractor-args", f"youtube:player_client={working_client}"]
    if proxy:
        cmd[1:1] = ["--proxy", proxy]

    ctrl = CONTROL.get(channel_name, {})
    stop_now = ctrl.setdefault("stop_now", threading.Event())
    stop_now.clear()
    if ctrl.get("pause") and ctrl["pause"].is_set():
        set_state(channel_name, status="paused")
        return True
    set_state(channel_name, status="recording", video_id=video_id, title=title,
              recording_started_at=int(time.time()), last_live_at=float(time.time()), base_name=base_name,
              last_recording_duration_seconds=0)
    started = time.monotonic()
    succeeded = False
    stopped_by_user = False
    try:
        log(channel_name, f"Recording started: {video_url} -> {output_template}")
        process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, errors="replace", bufsize=1,
                                   start_new_session=True)
        threading.Thread(target=_stream_props_worker,
                         args=(channel_name, video_id, proxy), daemon=True).start()
        output_lines = deque(maxlen=200)

        reader = threading.Thread(target=read_process_output,
                                  args=(process.stdout, output_lines, debug_path, proxy), daemon=True)
        reader.start()
        while process.poll() is None:
            if stop_now and stop_now.is_set():
                stopped_by_user = True
                set_state(channel_name, status="finalizing")
                log(channel_name, "Stop requested; asking yt-dlp to finish and save")
                try:
                    os.killpg(process.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=STOP_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    log(channel_name, "yt-dlp did not finish after SIGINT; sending SIGTERM")
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        process.wait(timeout=STOP_TERM_SECONDS)
                    except subprocess.TimeoutExpired:
                        log(channel_name, "yt-dlp did not finish after SIGTERM; sending SIGKILL")
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait()
                break
            time.sleep(1)
        return_code = process.wait()
        reader.join(timeout=2)
        output_text = "\n".join(output_lines)
        if return_code and _looks_like_bot_check(output_text):
            try:
                next_client = PLAYER_CLIENTS[PLAYER_CLIENTS.index(working_client) + 1]
            except (ValueError, IndexError):
                next_client = None
            if next_client and not stop_now.is_set():
                log(channel_name, f"yt-dlp bot check with player client {working_client}; retrying with {next_client}")
                cleanup_empty_recording_files(output_dir, base_name)
                retry_cmd = [arg for arg in cmd if arg not in ("--extractor-args", f"youtube:player_client={working_client}")]
                retry_cmd[1:1] = ["--extractor-args", f"youtube:player_client={next_client}"]
                retry_process = subprocess.Popen(retry_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                 text=True, errors="replace", bufsize=1, start_new_session=True)
                retry_lines = deque(maxlen=200)
                retry_reader = threading.Thread(target=read_process_output, args=(retry_process.stdout, retry_lines), daemon=True)
                retry_reader.start()
                while retry_process.poll() is None and not stop_now.is_set():
                    time.sleep(1)
                if stop_now.is_set() and retry_process.poll() is None:
                    stopped_by_user = True
                    try:
                        os.killpg(retry_process.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass
                return_code = retry_process.wait()
                retry_reader.join(timeout=2)
                output_lines = retry_lines
                if return_code == 0:
                    WORKING_CLIENTS[channel_name] = next_client
        if stop_now.is_set():
            stopped_by_user = True
            set_state(channel_name, status="finalizing")
        duration = max(0, int(time.monotonic() - started))
        set_state(channel_name, last_recording_duration_seconds=duration)
        set_state(channel_name, status="finalizing")
        finalized_path = finalize_recording_output(output_dir, base_name, channel_name)
        cleanup_empty_recording_files(output_dir, base_name)
        if finalized_path and os.path.isfile(finalized_path):
            _start_finished_video_repair(channel_name, video_id, title, proxy, output_dir,
                                         quality, finalized_path)
        log_ytdlp_summary(channel_name, debug_path)
        if return_code and not stopped_by_user:
            usable_saved_file = (finalized_path is not None and finalized_path is not False
                                 and os.path.isfile(finalized_path)
                                 and os.path.getsize(finalized_path) >= 1024 * 1024
                                 and duration >= 120)
            if usable_saved_file:
                output_tail = [line for line in output_lines if line.strip()][-15:]
                for line in output_tail:
                    log(channel_name, line)
                proxy_failed = _proxy_failure_in_output("\n".join(output_lines))
                try:
                    channel_url = STATE.get(channel_name, {}).get("url")
                    live_info = check_live(channel_url, proxy, channel_name) if channel_url else None
                    check_failed = bool(STATE.get(channel_name, {}).get("last_error"))
                except Exception:
                    live_info = None
                    check_failed = True
                if proxy_failed:
                    summary = "yt-dlp stopped because the proxy failed; the stream may still be live; will retry"
                    FALLBACK_CHECK_AT.pop(channel_name, None)
                    set_state(channel_name, last_error=None, backoff_seconds=0)
                elif check_failed:
                    summary = f"yt-dlp finished with code {return_code} (normal at stream end; live status unknown); recording saved"
                elif live_info and live_info.get("video_id") == video_id:
                    summary = f"yt-dlp ended early (code {return_code}) while the stream is still live; recording saved, a new recording will start"
                    FALLBACK_CHECK_AT.pop(channel_name, None)
                else:
                    summary = f"yt-dlp finished with code {return_code} (normal at stream end); recording saved"
                log(channel_name, summary)
                set_state(channel_name, last_error=None)
            else:
                log(channel_name, f"yt-dlp exited with code {return_code}")
                tail = "\n".join(list(output_lines)[-10:])
                log(channel_name, f"yt-dlp failed; output tail: {tail or '(no output)'}")
                set_state(channel_name, last_error=f"yt-dlp exited with code {return_code}")
                cleanup_empty_recording_files(output_dir, base_name)
                return False
        else:
            log(channel_name, f"yt-dlp exited with code {return_code}")

        if finalized_path is None:
            if stopped_by_user:
                log(channel_name, "Stop requested; nothing was recorded")
                cleanup_empty_recording_files(output_dir, base_name)
                succeeded = True
                return True
            tail = "\n".join(list(output_lines)[-10:])
            log(channel_name, f"No output file found; yt-dlp output tail: {tail or '(no output)'}")
            set_state(channel_name, last_error="yt-dlp produced no output file")
            return False
        if finalized_path is False:
            if stopped_by_user:
                cleanup_empty_recording_files(output_dir, base_name)
                succeeded = True
                return True
            message = "recording output could not be finalized; source files were kept"
            set_state(channel_name, last_error=message)
            cleanup_empty_recording_files(output_dir, base_name)
            return False
        if duration < 120 and not stopped_by_user and not (
                return_code and _proxy_failure_in_output("\n".join(output_lines))):
            message = f"recording ended after {duration}s (under 120s)"
            log(channel_name, message)
            set_state(channel_name, last_error=message)
            cleanup_empty_recording_files(output_dir, base_name)
        succeeded = True
        return True
    finally:
        if not succeeded:
            cleanup_empty_recording_files(output_dir, base_name)
        final_status = "paused" if stopped_by_user or (ctrl.get("pause") and ctrl["pause"].is_set()) else "idle"
        set_state(channel_name, status=final_status, video_id=None, title=None,
                  recording_started_at=None, base_name=None)


def finalize_recording_output(output_dir, base_name, channel_name="server"):
    """Merge split yt-dlp parts or finalize one native output. Return path, False, or None."""
    names = sorted(os.listdir(output_dir))
    part_re = re.compile(r"^" + re.escape(base_name) + r"\.f\d+\.[^.]+$")
    part_names = [name for name in names if part_re.fullmatch(name)]
    parts = [os.path.join(output_dir, name) for name in part_names
             if os.path.isfile(os.path.join(output_dir, name))
             and os.path.getsize(os.path.join(output_dir, name)) > 0]

    if not parts:
        for extension in ("mp4", "mkv"):
            final_path = os.path.join(output_dir, f"{base_name}.{extension}")
            if os.path.isfile(final_path) and os.path.getsize(final_path) > 0:
                log(channel_name, f"Recording saved: {final_path}")
                return final_path
        ts_path = os.path.join(output_dir, f"{base_name}.ts")
        if os.path.isfile(ts_path) and os.path.getsize(ts_path) > 0:
            mp4_path = os.path.join(output_dir, f"{base_name}.mp4")
            log(channel_name, f"Converting .ts to mp4: {mp4_path}")
            try:
                result = subprocess.run([FFMPEG_BIN, "-y", "-i", ts_path, "-c", "copy", mp4_path])
                if result.returncode == 0 and os.path.isfile(mp4_path) and os.path.getsize(mp4_path) > 0:
                    os.remove(ts_path)
                    log(channel_name, f"Recording saved: {mp4_path}")
                    return mp4_path
            except OSError as error:
                log(channel_name, f"Could not convert {ts_path}; original was kept: {error}")
            log(channel_name, f"Could not convert {ts_path}; original was kept")
            return False
        final_re = re.compile(r"^" + re.escape(base_name) + r"\.[^.]+$")
        for name in names:
            if not final_re.fullmatch(name):
                continue
            final_path = os.path.join(output_dir, name)
            if os.path.isfile(final_path) and os.path.getsize(final_path) > 0:
                log(channel_name, f"Recording saved (native container, no remux needed): {final_path}")
                return final_path
        return None

    if len(parts) == 1:
        path = parts[0]
        try:
            probe = subprocess.run([FFPROBE_BIN, "-v", "error", "-show_entries",
                                    "stream=codec_type,codec_name", "-of", "json", path],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            stream_types = {s.get("codec_type") for s in json.loads(probe.stdout or "{}").get("streams", [])}
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            stream_types = set()
        if "video" in stream_types and "audio" not in stream_types:
            log(channel_name, f"only a video part was found; kept as-is: {os.path.basename(path)}")
        elif "audio" in stream_types and "video" not in stream_types:
            log(channel_name, f"only an audio part was found; kept as-is: {os.path.basename(path)}")
        else:
            log(channel_name, f"Could not finalize part file; kept as-is: {os.path.basename(path)}")
        return False

    probes = []
    for path in parts:
        try:
            probe = subprocess.run([FFPROBE_BIN, "-v", "error", "-show_entries",
                                    "stream=codec_type,codec_name", "-of", "json", path],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if probe.returncode != 0:
                raise ValueError("ffprobe returned an error")
            streams = json.loads(probe.stdout or "{}").get("streams", [])
            probes.append((path, streams))
        except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError) as error:
            log(channel_name, f"Could not inspect part files {', '.join(os.path.basename(p) for p in parts)}: {error}")
            return False

    video_parts = [(path, next(s for s in streams if s.get("codec_type") == "video"))
                   for path, streams in probes if any(s.get("codec_type") == "video" for s in streams)]
    audio_parts = [(path, next(s for s in streams if s.get("codec_type") == "audio"))
                   for path, streams in probes if any(s.get("codec_type") == "audio" for s in streams)]
    if not video_parts or not audio_parts:
        names_text = ", ".join(os.path.basename(p) for p in parts)
        kind = "video" if video_parts else "audio"
        log(channel_name, f"Only {kind} parts were found in {names_text}; parts were kept")
        return False

    video_path, video_stream = video_parts[0]
    audio_path, audio_stream = audio_parts[0]
    compatible = (
        video_stream.get("codec_name") in ("h264", "avc1")
        and audio_stream.get("codec_name") == "aac"
        and os.path.splitext(video_path)[1].lower() == ".mp4"
        and os.path.splitext(audio_path)[1].lower() in (".mp4", ".m4a")
    )
    extension = "mp4" if compatible else "mkv"
    output_path = os.path.join(output_dir, f"{base_name}.{extension}")
    inputs = [video_path, audio_path]
    base_cmd = [FFMPEG_BIN, "-y", "-i", inputs[0], "-i", inputs[1],
                "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", output_path]
    display_parts = ", ".join(os.path.basename(p) for p in parts)
    for attempt in range(2):
        cmd = base_cmd if attempt == 0 else [FFMPEG_BIN, "-y", "-err_detect", "ignore_err",
                                             "-i", inputs[0], "-err_detect", "ignore_err",
                                             "-i", inputs[1], "-map", "0:v:0", "-map", "1:a:0",
                                             "-c", "copy", output_path]
        try:
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if result.returncode == 0 and os.path.isfile(output_path) and os.path.getsize(output_path) > 0:
                for path in parts:
                    try:
                        os.remove(path)
                    except OSError as error:
                        log(channel_name, f"Merged output saved, but could not remove {os.path.basename(path)}: {error}")
                log(channel_name, f"Recording saved: {output_path} (merged {display_parts})")
                return output_path
        except (OSError, subprocess.SubprocessError) as error:
            log(channel_name, f"Merge attempt {attempt + 1} failed for {display_parts}: {error}")
    log(channel_name, f"Could not merge parts {display_parts}; all part files were kept")
    return False


def recover_recordings(output_dir):
    """Merge old split recordings and remove only old, empty part files."""
    if not os.path.isdir(output_dir):
        log("server", f"Startup recovery skipped; output directory not found: {output_dir}")
        return
    now = time.time()
    prefix_pattern = re.compile(r"^(.*)\.f\d+\.[^.]+$")
    groups = {}
    for name in sorted(os.listdir(output_dir)):
        match = prefix_pattern.fullmatch(name)
        if not match:
            continue
        path = os.path.join(output_dir, name)
        if os.path.isfile(path):
            groups.setdefault(match.group(1), []).append(path)

    for base_name, paths in sorted(groups.items()):
        if not any(os.path.getsize(path) > 0 for path in paths):
            continue
        if base_name in set(active_prefixes()):
            log("server", f"Startup recovery skipped active recording {base_name}")
            continue
        if any(now - os.path.getmtime(path) <= 5 * 60 for path in paths):
            log("server", f"Startup recovery skipped recent part files for {base_name}")
            continue
        result = finalize_recording_output(output_dir, base_name, "server")
        if result is False or result is None:
            log("server", f"Startup recovery could not finalize {base_name}")
        else:
            log("server", f"Startup recovery finalized {base_name}: {os.path.basename(result)}")

    for name in sorted(os.listdir(output_dir)):
        if not prefix_pattern.fullmatch(name):
            continue
        path = os.path.join(output_dir, name)
        if not os.path.isfile(path) or os.path.getsize(path) != 0:
            continue
        base_name = prefix_pattern.fullmatch(name).group(1)
        if base_name in set(active_prefixes()):
            continue
        try:
            if now - os.path.getmtime(path) > 10 * 60:
                os.remove(path)
                log("server", f"Startup recovery removed old empty part file {name}")
        except OSError as error:
            log("server", f"Startup recovery could not remove {name}: {error}")


def cleanup_empty_recording_files(output_dir, base_name):
    """Remove only empty leftovers from this yt-dlp output name."""
    try:
        for fname in os.listdir(output_dir):
            if fname.startswith(base_name + "."):
                path = os.path.join(output_dir, fname)
                if os.path.isfile(path) and os.path.getsize(path) == 0:
                    os.remove(path)
                    log("server", f"Removed empty recording leftover: {fname}")
    except OSError as error:
        log("server", f"Could not clean empty recording leftovers for {base_name}: {error}")


def read_process_output(stream, output_lines, debug_path=None, proxy=""):
    """Save complete yt-dlp output and retain non-debug lines for existing summaries."""
    try:
        for line in stream:
            line = line.rstrip("\r\n")
            if proxy:
                line = re.sub(r"://[^/@\s]+@", "://[masked]@", line)
            if debug_path:
                try:
                    with open(debug_path, "a", encoding="utf-8") as debug_file:
                        debug_file.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
                except OSError:
                    pass
            traceback_lines = (
                "Traceback (most recent call last)",
                "During handling of the above exception",
                "The above exception was the direct cause",
            )
            if (line and not line.startswith(("[debug]", " ", "\t") + traceback_lines)):
                output_lines.append(line)
    except (OSError, ValueError):
        pass


def prune_ytdlp_logs(debug_dir, keep=20):
    """Keep only the newest requested number of per-recording log files."""
    old_logs = sorted(
        (os.path.join(debug_dir, name) for name in os.listdir(debug_dir)
         if name.endswith(".log") and os.path.isfile(os.path.join(debug_dir, name))),
        key=os.path.getmtime, reverse=True)
    for old_path in old_logs[keep:]:
        os.remove(old_path)


def monitor_channel(channel):
    name, url = channel["name"], channel["url"]
    quality = channel.get("quality", "480p")
    proxy = GLOBALS["proxy"]
    output_dir = GLOBALS["output_dir"]
    poll_interval = GLOBALS["poll_interval"]
    ctrl = CONTROL[name]
    consecutive_failures = 0

    set_state(name, url=url, quality=quality, status="paused" if ctrl["pause"].is_set() else "idle", video_id=None, title=None,
              recording_started_at=None, last_check=None, last_check_at=0.0, last_live_at=0.0,
              last_error=None, base_name=None)
    log(name, f"Monitoring started for {url} (quality={quality})")
    while True:
        if ctrl["remove"].is_set():
            log(name, "Monitoring stopped (channel removed)")
            FALLBACK_LAST_SUMMARY.pop(name, None)
            with STATE_LOCK:
                STATE.pop(name, None)
            return
        if ctrl["pause"].is_set():
            set_state(name, status="paused")
            time.sleep(min(poll_interval, 5))
            continue
        delay = poll_interval
        try:
            live_info = check_live(url, proxy, name)
            checked_at = float(time.time())
            set_state(name, last_check=int(checked_at), last_check_at=checked_at)
            if live_info:
                set_state(name, last_live_at=float(time.time()))
                if ctrl["pause"].is_set():
                    set_state(name, status="paused")
                    continue
                log(name, f"LIVE detected: {live_info['title']} ({live_info['video_id']})")
                result = record_stream(name, live_info["video_id"], live_info["title"], proxy, output_dir, quality)
                duration = STATE.get(name, {}).get("last_recording_duration_seconds", 0)
                if ctrl["pause"].is_set():
                    set_state(name, status="paused")
                elif not result or duration < 120:
                    consecutive_failures += 1
                    delay = min(30 * (2 ** (consecutive_failures - 1)), 300)
                    log(name, f"attempt failed ({consecutive_failures} in a row); waiting {delay}s before checking again")
                else:
                    consecutive_failures = 0
                    delay = 5
            elif STATE.get(name, {}).get("last_error") is None:
                consecutive_failures = 0
        except Exception as e:
            log(name, f"monitor loop error: {e}")
            set_state(name, last_error=f"monitor loop error: {e}")
        if delay == poll_interval:
            with STATE_LOCK:
                delay = STATE.get(name, {}).get("backoff_seconds", 0) or poll_interval
        for _ in range(delay):
            if ctrl["remove"].is_set() or ctrl["pause"].is_set():
                break
            time.sleep(1)


def spawn_channel_thread(channel):
    name = channel["name"]
    CONTROL[name] = {"pause": threading.Event(), "remove": threading.Event(), "stop_now": threading.Event()}
    if channel.get("paused"):
        CONTROL[name]["pause"].set()
    t = threading.Thread(target=monitor_channel, args=(channel,), daemon=True)
    t.start()
    return t


def add_channel(name, url, quality):
    with STATE_LOCK:
        exists = name in STATE
    if exists or name in CONTROL:
        return False, "channel already exists"
    cfg = load_config()
    channels = cfg.get("channels", [])
    if any(c["name"] == name for c in channels):
        return False, "channel already exists"
    new_channel = {"name": name, "url": url, "quality": quality}
    channels.append(new_channel)
    save_channels_to_config(channels)
    spawn_channel_thread(new_channel)
    log(name, f"Channel added via API: {url} (quality={quality})")
    return True, None


def remove_channel(name):
    if name not in CONTROL:
        return False, "channel not found"
    with STATE_LOCK:
        st = STATE.get(name, {})
        if st.get("status") in ("recording", "finalizing"):
            return False, "recording"
    CONTROL[name]["remove"].set()
    cfg = load_config()
    channels = [c for c in cfg.get("channels", []) if c["name"] != name]
    save_channels_to_config(channels)
    CONTROL.pop(name, None)
    return True, None


def pause_channel(name):
    if name not in CONTROL:
        return False
    CONTROL[name]["pause"].set()
    CONTROL[name].setdefault("stop_now", threading.Event()).set()
    _set_channel_paused_in_config(name, True)
    log(name, "Paused via API")
    return True


def resume_channel(name):
    if name not in CONTROL:
        return False
    CONTROL[name]["pause"].clear()
    _set_channel_paused_in_config(name, False)
    log(name, "Resumed via API")
    return True


def _set_channel_paused_in_config(name, paused):
    cfg = load_config()
    channels = cfg.get("channels", [])
    for channel in channels:
        if channel.get("name") == name:
            channel["paused"] = paused
            break
    save_channels_to_config(channels)


def main():
    config = load_config()
    GLOBALS["proxy"] = config.get("proxy", "")
    GLOBALS["output_dir"] = config.get("output_dir", os.path.expanduser("~/recordings"))
    GLOBALS["poll_interval"] = int(config.get("poll_interval_seconds", 60))
    GLOBALS["min_free_gb"] = config.get("min_free_gb", 3)
    GLOBALS["repair_with_finished_video"] = config.get("repair_with_finished_video", True)
    GLOBALS["youtube_upload"] = config.get("youtube_upload", {"enabled": False})
    GLOBALS["youtube_upload"].setdefault("retry", True)
    GLOBALS["youtube_upload"].setdefault("sweep_since", "")
    GLOBALS["youtube_upload"].setdefault("sweep_max", 3)
    GLOBALS["youtube_backlog"] = youtube_backlog_config(config)
    credentials_file = GLOBALS["youtube_upload"].get("credentials_file", "youtube_credentials.json")
    if not os.path.isabs(credentials_file):
        credentials_file = os.path.join(PROJECT_DIR, credentials_file)
    GLOBALS["youtube_upload"]["credentials_file"] = credentials_file
    GLOBALS["youtube_upload_state_file"] = os.path.join(PROJECT_DIR, "youtube_uploads.json")
    GLOBALS["youtube_status_check"] = config.get("youtube_status_check", {"enabled": True, "interval_minutes": 30})
    GLOBALS["youtube_status_check"].setdefault("enabled", True)
    GLOBALS["youtube_status_check"].setdefault("interval_minutes", 30)
    GLOBALS["cookies_file"] = config.get("cookies_file", "")
    cookies_path = GLOBALS["cookies_file"]
    if not cookies_path:
        log("server", "cookies: not configured")
    elif os.path.isfile(cookies_path):
        log("server", "cookies: configured, file present")
    else:
        log("server", "cookies: configured, file missing")
    GLOBALS["version"] = server_version()
    log("server", f"LiveMonitor server version {GLOBALS['version']}")
    channels = config.get("channels", [])
    GLOBALS["channels"] = channels
    youtube_upload.resume_uploads()
    youtube_upload.start_backlog()
    if GLOBALS["youtube_upload"].get("enabled") and GLOBALS["youtube_upload"].get("retry", True) is not False:
        youtube_upload.start_retry()
    if GLOBALS["youtube_upload"].get("enabled") and GLOBALS["youtube_upload"].get("sweep_since"):
        youtube_upload.start_sweeper()
    if GLOBALS["youtube_status_check"].get("enabled", True):
        youtube_upload.start_status_checker()
    if not channels:
        print("No channels configured in config.json.")

    api = api_server.start_api(config, {
        "status": get_status,
        "logs": get_logs,
        "clear_logs": clear_logs,
        "active_prefixes": active_prefixes,
        "log": lambda msg: log("api", msg),
        "add_channel": add_channel,
        "remove_channel": remove_channel,
        "pause_channel": pause_channel,
        "resume_channel": resume_channel,
    })
    if api:
        GLOBALS["invalidate_media_cache"] = api.invalidate_media_cache

    threads = [spawn_channel_thread(c) for c in channels]
    recovery = threading.Thread(target=recover_recordings,
                                args=(GLOBALS["output_dir"],), daemon=True)
    recovery.start()
    for t in threads:
        t.join()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
