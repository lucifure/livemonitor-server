"""Optional, restartable YouTube Data API resumable uploads."""
import json
import os
import re
import threading
import time
from datetime import datetime, time as datetime_time, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
READONLY_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
CHUNK_SIZE = 8 * 1024 * 1024
TIMEOUT = 120
_lock = threading.Lock()
_state_lock = threading.Lock()
_active = set()
_retry_thread = None
_sweep_thread = None
_status_thread = None
_background_lock = threading.Lock()
STATUS_INITIAL_DELAY = 60
BACKLOG_POLL_SECONDS = 300
BACKLOG_RESET_DELAY = timedelta(minutes=10)
BACKLOG_LIMIT_RETRY = timedelta(hours=3)
UPLOAD_RETRY_SECONDS = 3 * 60 * 60
RETRY_POLL_SECONDS = 5 * 60
SWEEP_INITIAL_DELAY = 5 * 60
SWEEP_INTERVAL = 6 * 60 * 60
SWEEP_MIN_SIZE = 5 * 1024 * 1024
SWEEP_MIN_AGE = 30 * 60


def _log(channel, message):
    try:
        import livemonitor_server
        livemonitor_server.log(channel, message)
    except Exception:
        pass


def _state_path():
    try:
        import livemonitor_server
        return livemonitor_server.GLOBALS.get("youtube_upload_state_file", "")
    except Exception:
        return ""


def _read_state():
    path = _state_path()
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def recordings_state_snapshot():
    """Return one locked snapshot of upload entries for the recordings API."""
    with _state_lock:
        return _read_state()


def _write_state(state):
    path = _state_path()
    if not path:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(state, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _set_entry(name, entry):
    with _state_lock:
        state = _read_state()
        previous = state.get(name, {})
        if not isinstance(previous, dict):
            previous = {}
        metadata = {key: previous[key] for key in ("channel", "video_url") if key in previous}
        metadata.update(entry)
        state[name] = metadata
        _write_state(state)


def _update_entry(name, fields):
    """Update fields while retaining all existing entry data."""
    with _state_lock:
        state = _read_state()
        previous = state.get(name, {})
        if not isinstance(previous, dict):
            previous = {}
        previous.update(fields)
        state[name] = previous
        _write_state(state)


class _StatusCheckStopped(Exception):
    pass


def _status_config():
    import livemonitor_server
    return livemonitor_server.GLOBALS.get("youtube_status_check", {})


def _status_check_once(now_fn=None, get_fn=None):
    """Check uploaded video status and merge the returned fields into state."""
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    get_fn = get_fn or requests.get
    cfg = _status_config()
    try:
        credentials = _credentials()
    except Exception:
        _log("upload", "yt-check: credentials unavailable")
        return 0
    scopes = credentials.get("scopes", [])
    if not isinstance(scopes, list) or READONLY_SCOPE not in scopes:
        _log("upload", "yt-check: read-only scope missing, disabled")
        raise _StatusCheckStopped()
    try:
        token = _refresh(credentials)
    except Exception as error:
        _log("upload", f"yt-check: token refresh failed ({type(error).__name__})")
        return 0
    state = _read_state()
    expected_privacy = _config().get("privacy", "private")
    if expected_privacy not in ("private", "unlisted"):
        expected_privacy = "private"
    eligible = []
    now = now_fn()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    for name, entry in state.items():
        if not isinstance(entry, dict) or entry.get("status") != "done" or not entry.get("video_id"):
            continue
        if entry.get("yt_status") == "processed" and entry.get("yt_privacy") == expected_privacy:
            checked = entry.get("yt_checked_at")
            try:
                checked_at = datetime.fromisoformat(checked.replace("Z", "+00:00"))
                if checked_at.tzinfo is None:
                    checked_at = checked_at.replace(tzinfo=timezone.utc)
                if (now - checked_at).total_seconds() < 86400:
                    continue
            except (AttributeError, TypeError, ValueError):
                pass
        eligible.append((name, str(entry["video_id"])))
    if not eligible:
        _log("upload", "yt-check: checked 0 videos")
        return 0
    if _channel_busy():
        return 0
    checked_count = 0
    for start in range(0, len(eligible), 50):
        batch = eligible[start:start + 50]
        try:
            response = get_fn(VIDEOS_URL, params={"part": "status", "id": ",".join(v for _, v in batch)},
                              headers={"Authorization": "Bearer " + token}, timeout=TIMEOUT)
        except Exception as error:
            _log("upload", f"yt-check: request failed ({type(error).__name__})")
            return checked_count
        if response.status_code >= 400:
            reason = _error_reason(response)
            if response.status_code in (401, 403) and reason.lower() in ("insufficientpermissions", "insufficient_permissions", "forbidden"):
                _log("upload", "yt-check: read-only permission rejected, disabled until restart")
                raise _StatusCheckStopped()
            if response.status_code == 403 and "quota" in reason.lower() or response.status_code >= 500:
                _log("upload", f"yt-check: cycle skipped ({reason})")
                return checked_count
            _log("upload", f"yt-check: request failed ({reason})")
            return checked_count
        try:
            items = response.json().get("items", [])
        except (ValueError, AttributeError):
            _log("upload", "yt-check: invalid response")
            return checked_count
        returned = {item.get("id"): item.get("status", {}) for item in items if isinstance(item, dict)}
        for name, video_id in batch:
            status = returned.get(video_id)
            fields = {"yt_checked_at": now.isoformat().replace("+00:00", "Z")}
            if status is None:
                fields.update(yt_status="missing", yt_privacy="", yt_failure_reason="", yt_rejection_reason="")
            else:
                fields.update(yt_status=status.get("uploadStatus", ""),
                              yt_privacy=status.get("privacyStatus", ""),
                              yt_failure_reason=status.get("failureReason", ""),
                              yt_rejection_reason=status.get("rejectionReason", ""))
            before = _read_state().get(name, {})
            changed = any(before.get(key) != value for key, value in fields.items() if key != "yt_checked_at")
            _update_entry(name, fields)
            checked_count += 1
            if fields.get("yt_privacy") and fields["yt_privacy"] != "private":
                _log("upload", f"yt-check: warning {name} privacy is {fields['yt_privacy']}")
            if changed:
                reason = fields.get("yt_rejection_reason") or fields.get("yt_failure_reason") or ""
                _log("upload", f"yt-check: {name} {fields['yt_status']} ({reason})")
    _log("upload", f"yt-check: checked {checked_count} videos")
    return checked_count


def _status_loop(sleep_fn=None):
    sleep_fn = sleep_fn or time.sleep
    try:
        sleep_fn(STATUS_INITIAL_DELAY)
    except Exception:
        return
    while True:
        try:
            _status_check_once()
        except _StatusCheckStopped:
            return
        except Exception as error:
            _log("upload", f"yt-check: failed ({type(error).__name__})")
        try:
            interval = max(1, int(_status_config().get("interval_minutes", 30))) * 60
        except (TypeError, ValueError):
            interval = 30 * 60
        sleep_fn(interval)


def start_status_checker():
    global _status_thread
    config = _status_config()
    if not config.get("enabled", True):
        return False
    with _background_lock:
        if _status_thread is not None and getattr(_status_thread, "is_alive", lambda: False)():
            return False
        _status_thread = threading.Thread(target=_status_loop, name="youtube-status-check", daemon=True)
        _status_thread.start()
    return True


_RECORDING_SUFFIX = re.compile(r"_(\d{8})_(\d{2}-\d{2}-\d{2})$")
_LIVE_TIMESTAMP = re.compile(r"\s+\d{4}-\d{2}(?:-\d{2}(?: \d{2}(?:_\d{2})?)?)?$")


def _recording_details(filename):
    name = os.path.splitext(os.path.basename(os.fspath(filename)))[0]
    match = _RECORDING_SUFFIX.search(name)
    if match:
        try:
            recorded_date = datetime.strptime(match.group(1), "%d%m%Y").date()
            start = datetime.strptime(match.group(1) + "_" + match.group(2), "%d%m%Y_%H-%M-%S")
        except ValueError:
            pass
        else:
            title = _LIVE_TIMESTAMP.sub("", name[:match.start()]).strip()
            return title.replace("<", "").replace(">", ""), recorded_date, start
    return name.replace("<", "").replace(">", ""), None, None


def _shorten(value, limit):
    if len(value) <= limit:
        return value
    if limit <= 1:
        return value[:limit]
    tail = min(20, max(1, limit // 4))
    head = limit - tail - 1
    head_text = value[:head]
    if " " in head_text:
        head_text = head_text.rsplit(" ", 1)[0]
    return head_text.rstrip() + "…" + value[-tail:]


def build_title(filename):
    stream_title, recorded_date, _ = _recording_details(filename)
    if recorded_date is None:
        return _shorten(stream_title, 100)
    date_suffix = " — " + recorded_date.isoformat()
    return _shorten(stream_title, 100 - len(date_suffix)) + date_suffix


def build_description(channel, video_url, path):
    stream_title, _, start = _recording_details(path)
    lines = [stream_title] if stream_title else []
    channel = (channel or "").replace("<", "").replace(">", "").strip()
    if channel and channel.lower() != "upload":
        lines.append("Channel: " + channel)
    if start is not None:
        try:
            start = start.astimezone()
            end = datetime.fromtimestamp(os.path.getmtime(path)).astimezone()
            duration = int((end - start).total_seconds() // 60)
            if duration >= 0:
                hours, minutes = divmod(duration, 60)
                lines.append("Recorded: %s to %s (about %dh %dm)" % (
                    start.strftime("%Y-%m-%d %H:%M:%S %Z"),
                    end.strftime("%Y-%m-%d %H:%M:%S %Z"), hours, minutes))
        except (OSError, OverflowError, ValueError):
            pass
    video_url = (video_url or "").replace("<", "").replace(">", "").strip()
    if video_url:
        lines.append("Original stream: " + video_url)
        video_id = parse_qs(urlparse(video_url).query).get("v", [""])[0]
        if video_id:
            lines.append("Video ID: " + video_id.replace("<", "").replace(">", ""))
    filename = os.path.basename(os.fspath(path)).replace("<", "").replace(">", "")
    if filename:
        lines.append("File: " + filename)
    lines.append("Recorded by LiveMonitor.")
    return "\n".join(lines)[:4999]


def _privacy(config, channel):
    value = config.get("privacy")
    if value not in ("private", "unlisted"):
        _log(channel, "upload: invalid privacy setting; using private")
        return "private"
    return value


def _credentials():
    import livemonitor_server
    path = livemonitor_server.GLOBALS.get("youtube_upload", {}).get("credentials_file", "")
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def _refresh(credentials):
    response = requests.post(TOKEN_URL, data={
        "client_id": credentials["client_id"],
        "client_secret": credentials["client_secret"],
        "refresh_token": credentials["refresh_token"],
        "grant_type": "refresh_token",
    }, timeout=TIMEOUT)
    error = ""
    try:
        error = response.json().get("error", "")
    except (ValueError, AttributeError):
        pass
    if error == "invalid_grant" or response.status_code in (401, 403):
        raise _ExpiredSignIn()
    response.raise_for_status()
    return response.json()["access_token"]


class _ExpiredSignIn(Exception):
    pass


class _QuotaExceeded(Exception):
    pass


class _UploadFailure(Exception):
    pass


def _error_reason(response):
    try:
        errors = response.json().get("error", {})
        items = errors.get("errors", [])
        return (items[0].get("reason") or errors.get("message") or "HTTP " + str(response.status_code))
    except (ValueError, AttributeError, IndexError, TypeError):
        return "HTTP " + str(response.status_code)


def _api_error(response):
    reason = _error_reason(response)
    if response.status_code in (400, 403) and _is_quota_reason(reason):
        raise _QuotaExceeded(reason)
    if response.status_code >= 500:
        raise requests.HTTPError("server error", response=response)
    raise _UploadFailure(reason)


def _is_quota_reason(reason):
    reason = reason.lower()
    return any(word in reason for word in ("quota", "uploadlimit", "upload limit"))


def _metadata(path, video_url, privacy, include_paid=True, channel="upload"):
    name = os.path.basename(path)
    metadata = {"snippet": {"title": build_title(name),
                            "description": build_description(channel, video_url, path)},
                "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
    if include_paid:
        metadata["paidProductPlacementDetails"] = {"hasPaidProductPlacement": False}
    return metadata


def _request(method, *args, **kwargs):
    kwargs.setdefault("timeout", TIMEOUT)
    return getattr(requests, method)(*args, **kwargs)


def _upload(path, video_url, privacy, credentials, entry, channel="upload"):
    total = os.path.getsize(path)
    ext = os.path.splitext(path)[1].lower()
    mime = {".mkv": "video/x-matroska", ".mp4": "video/mp4"}.get(ext, "application/octet-stream")
    token = _refresh(credentials)
    session = entry.get("session_url")
    paid = True
    position = 0
    if session:
        # Ask the existing resumable session how much it already has.
        headers = {"Authorization": "Bearer " + token, "Content-Length": "0",
                   "Content-Range": f"bytes */{total}"}
        response = _request("put", session, headers=headers, data=b"")
        if response.status_code in (200, 201):
            return response.json().get("id", ""), session
        if response.status_code == 308:
            last = response.headers.get("Range", "")
            position = int(last.rsplit("-", 1)[-1]) + 1 if last else 0
        elif response.status_code in (404, 410):
            session = None
        elif response.status_code == 401:
            token = _refresh(credentials)
            headers["Authorization"] = "Bearer " + token
            response = _request("put", session, headers=headers, data=b"")
            if response.status_code == 308:
                last = response.headers.get("Range", "")
                position = int(last.rsplit("-", 1)[-1]) + 1 if last else 0
            elif response.status_code in (200, 201):
                return response.json().get("id", ""), session
            else:
                _api_error(response)
        else:
            _api_error(response)
    if not session:
        for include_paid in (True, False):
            headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json; charset=UTF-8",
                       "X-Upload-Content-Length": str(total), "X-Upload-Content-Type": mime}
            response = _request("post", UPLOAD_URL + "?" + urlencode({"uploadType": "resumable", "part":
                                      "snippet,status,paidProductPlacementDetails" if include_paid
                                      else "snippet,status"}), json=_metadata(path, video_url, privacy,
                                      include_paid, channel), headers=headers)
            if response.status_code == 401:
                token = _refresh(credentials)
                response = _request("post", UPLOAD_URL + "?" + urlencode({"uploadType": "resumable", "part":
                                          "snippet,status,paidProductPlacementDetails" if include_paid
                                          else "snippet,status"}), json=_metadata(path, video_url, privacy,
                                          include_paid, channel), headers={**headers, "Authorization": "Bearer " + token})
            if response.status_code == 400 and include_paid:
                if _is_quota_reason(_error_reason(response)):
                    _api_error(response)
                continue
            if response.status_code >= 500:
                raise requests.HTTPError("server error", response=response)
            if response.status_code not in (200, 201):
                _api_error(response)
            session = response.headers.get("Location")
            if not session:
                raise _UploadFailure("missing upload session")
            break
    _set_entry(os.path.basename(path), {"status": "uploading", "session_url": session})
    sent_percent = -10
    with open(path, "rb") as stream:
        stream.seek(position)
        while position < total:
            chunk = stream.read(min(CHUNK_SIZE, total - position))
            end = position + len(chunk) - 1
            headers = {"Authorization": "Bearer " + token, "Content-Type": mime,
                       "Content-Length": str(len(chunk)), "Content-Range": f"bytes {position}-{end}/{total}"}
            try:
                response = _request("put", session, data=chunk, headers=headers)
            except requests.RequestException:
                position, completed_id = _query_position(session, token, total, credentials)
                if completed_id:
                    return completed_id, session
                stream.seek(position)
                raise
            if response.status_code == 401:
                token = _refresh(credentials)
                headers["Authorization"] = "Bearer " + token
                response = _request("put", session, data=chunk, headers=headers)
            if response.status_code in (200, 201):
                return response.json().get("id", ""), session
            if response.status_code == 308:
                last = response.headers.get("Range", "")
                position = int(last.rsplit("-", 1)[-1]) + 1 if last else 0
                stream.seek(position)
                percent = int(position * 100 / total) if total else 100
                if percent >= sent_percent + 10:
                    sent_percent = percent // 10 * 10
                    _log("upload", f"upload: {sent_percent}%")
                continue
            if response.status_code >= 500:
                position, completed_id = _query_position(session, token, total, credentials)
                if completed_id:
                    return completed_id, session
                stream.seek(position)
                raise requests.HTTPError("server error", response=response)
            _api_error(response)
    raise _UploadFailure("upload ended without video id")


def _query_position(session, token, total, credentials):
    headers = {"Authorization": "Bearer " + token, "Content-Length": "0", "Content-Range": f"bytes */{total}"}
    response = _request("put", session, data=b"", headers=headers)
    if response.status_code == 401:
        token = _refresh(credentials)
        headers["Authorization"] = "Bearer " + token
        response = _request("put", session, data=b"", headers=headers)
    if response.status_code == 308:
        last = response.headers.get("Range", "")
        return (int(last.rsplit("-", 1)[-1]) + 1 if last else 0), ""
    if response.status_code in (200, 201):
        return total, response.json().get("id", "")
    _api_error(response)


def _worker(channel, video_url, path, state_name=None, resume_entry=None, backlog=False,
            now_fn=None, retrying=False):
    name = os.path.basename(path)
    now_fn = now_fn or time.time
    with _lock:
        try:
            privacy = _privacy(_config(), channel)
            credentials = _credentials()
            size = os.path.getsize(path)
            _log(channel, f"upload: started ({size / (1024 * 1024):.1f} MB, {privacy})")
            entry = resume_entry or {}
            for attempt in range(6):
                try:
                    video_id, session = _upload(path, video_url, privacy, credentials, entry, channel)
                    if not video_id:
                        raise _UploadFailure("missing video id")
                    _set_entry(name, {"status": "done", "video_id": video_id})
                    _log(channel, f"upload: finished, https://youtu.be/{video_id} ({privacy})")
                    return
                except _ExpiredSignIn:
                    if retrying:
                        _log(channel, "upload: Google sign-in expired; retries paused until restart")
                    else:
                        _log(channel, "upload: Google sign-in expired - run tools/youtube_authorize.py again")
                    _set_entry(name, {"status": "failed"})
                    return "expired"
                except _QuotaExceeded as error:
                    _log(channel, f"upload: failed ({str(error)[:120]})")
                    if backlog:
                        _set_entry(name, {"status": "failed"})
                    else:
                        _set_entry(name, {"status": "retry",
                                          "retry_at": now_fn() + UPLOAD_RETRY_SECONDS})
                        _log(channel, "upload: limit reached, will retry automatically")
                    return "quota"
                except (requests.RequestException, OSError) as error:
                    if attempt == 5:
                        _log(channel, f"upload: failed ({type(error).__name__})")
                        _set_entry(name, {"status": "failed"})
                        return "failed"
                    _log(channel, f"upload: retry {attempt + 1}/6 after network error")
                    time.sleep(600)
                    entry = _read_state().get(name, {})
                except _UploadFailure as error:
                    _log(channel, f"upload: failed ({str(error)[:120]})")
                    _set_entry(name, {"status": "failed"})
                    return "failed"
        except Exception as error:
            _log(channel, f"upload: failed ({type(error).__name__})")
            _set_entry(name, {"status": "failed"})
            return "failed"
        finally:
            _active.discard(name)


def _config():
    import livemonitor_server
    return livemonitor_server.GLOBALS.get("youtube_upload", {})


def _retry_loop(now_fn=None, sleep_fn=None, worker=None):
    """Retry due non-backlog uploads; timing and worker are injectable for tests."""
    now_fn = now_fn or time.time
    sleep_fn = sleep_fn or time.sleep
    worker = worker or _worker
    while True:
        state = _read_state()
        for name, entry in state.items():
            if not isinstance(entry, dict) or entry.get("status") != "retry":
                continue
            try:
                due = float(entry.get("retry_at", float("inf"))) <= now_fn()
            except (TypeError, ValueError):
                due = False
            if not due:
                continue
            with _state_lock:
                if name in _active:
                    continue
                _active.add(name)
            import livemonitor_server
            path = os.path.join(livemonitor_server.GLOBALS.get("output_dir", ""), name)
            if os.path.basename(name) != name or not os.path.isfile(path):
                _set_entry(name, {"status": "failed"})
                _log("upload", "upload: retry file is missing; marked failed")
                with _state_lock:
                    _active.discard(name)
                continue
            channel = entry.get("channel") or "upload"
            video_url = entry.get("video_url") or ""
            try:
                if worker is _worker:
                    result = worker(channel, video_url, path, retrying=True)
                else:
                    result = worker(channel, video_url, path)
            except Exception as error:
                _log(channel, f"upload: failed ({type(error).__name__})")
                result = "failed"
            finally:
                with _state_lock:
                    _active.discard(name)

            if result is None:
                current = _read_state().get(name, {})
                if not isinstance(current, dict) or current.get("status") != "done":
                    _update_entry(name, {"status": "done"})
            elif result == "quota":
                _set_entry(name, {"status": "retry",
                                  "retry_at": now_fn() + UPLOAD_RETRY_SECONDS})
            elif result == "expired":
                # Keep the due retry entry so a service restart resumes it.
                _set_entry(name, {"status": "retry",
                                  "retry_at": entry.get("retry_at", now_fn())})
                if worker is not _worker:
                    _log("upload", "upload: Google sign-in expired; retries paused until restart")
                return
            else:
                _set_entry(name, {"status": "failed"})
        sleep_fn(RETRY_POLL_SECONDS)


def start_retry():
    global _retry_thread
    config = _config()
    if not config.get("enabled", False) or config.get("retry", True) is False:
        return False
    with _background_lock:
        if _retry_thread is not None and _retry_thread.is_alive():
            return False
        waiting = sum(1 for entry in _read_state().values()
                      if isinstance(entry, dict) and entry.get("status") == "retry")
        if waiting:
            _log("upload", f"upload: {waiting} recording(s) waiting to retry")
        _retry_thread = threading.Thread(target=_retry_loop, name="youtube-upload-retry", daemon=True)
        _retry_thread.start()
    return True


def _sweep_once(now_fn=None, worker=None):
    """Queue eligible old recordings without an upload or pending backlog entry."""
    now_fn = now_fn or time.time
    worker = worker or start_upload
    config = _config()
    since = str(config.get("sweep_since", "") or "").strip()
    if not since:
        return 0
    try:
        since_date = datetime.strptime(since, "%Y-%m-%d").date()
        if since_date.isoformat() != since:
            raise ValueError("sweep_since must use YYYY-MM-DD")
    except ValueError:
        _log("upload", "sweep: nothing to do")
        return 0
    try:
        maximum = max(0, int(config.get("sweep_max", 3)))
    except (TypeError, ValueError):
        maximum = 3
    if maximum == 0 or _channel_busy():
        _log("upload", "sweep: nothing to do")
        return 0

    import livemonitor_server
    output_dir = livemonitor_server.GLOBALS.get("output_dir", "")
    recorded = _read_state()
    pending = {item.get("file") for item in _pending_items(_read_backlog())}
    cutoff = now_fn() - SWEEP_MIN_AGE
    candidates = []
    try:
        entries = os.scandir(output_dir)
    except OSError:
        entries = None
    if entries is not None:
        with entries:
            for item in entries:
                name = item.name
                lower = name.lower()
                if (not item.is_file() or not lower.endswith((".mkv", ".mp4"))
                        or re.search(r"\.f\d+\.", lower) or ".part" in lower or ".ytdl" in lower
                        or name in recorded or name in pending):
                    continue
                try:
                    stat = item.stat()
                except OSError:
                    continue
                if stat.st_size < SWEEP_MIN_SIZE or stat.st_mtime > cutoff:
                    continue
                if datetime.fromtimestamp(stat.st_mtime, timezone.utc).date() < since_date:
                    continue
                candidates.append((stat.st_mtime, name, item.path))

    queued = 0
    for _, name, path in sorted(candidates)[:maximum]:
        if _channel_busy():
            break
        if worker("", "", path):
            _log("upload", f"sweep: queued {name}")
            queued += 1
    if queued == 0:
        _log("upload", "sweep: nothing to do")
    return queued


def _sweep_loop(now_fn=None, sleep_fn=None, worker=None):
    now_fn = now_fn or time.time
    sleep_fn = sleep_fn or time.sleep
    worker = worker or start_upload
    sleep_fn(SWEEP_INITIAL_DELAY)
    while True:
        _sweep_once(now_fn=now_fn, worker=worker)
        sleep_fn(SWEEP_INTERVAL)


def start_sweeper():
    global _sweep_thread
    config = _config()
    if not config.get("enabled", False) or not str(config.get("sweep_since", "") or "").strip():
        return False
    with _background_lock:
        if _sweep_thread is not None and _sweep_thread.is_alive():
            return False
        _sweep_thread = threading.Thread(target=_sweep_loop, name="youtube-upload-sweep", daemon=True)
        _sweep_thread.start()
    return True


def start_upload(channel, video_url, path):
    name = os.path.basename(path)
    with _state_lock:
        state = _read_state()
        if state.get(name, {}).get("status") == "done" or name in _active:
            return False
        _active.add(name)
    _set_entry(name, {"status": "uploading", "channel": channel, "video_url": video_url})
    _log(channel, "upload: scheduled")
    threading.Thread(target=_worker, args=(channel, video_url, path), daemon=True).start()
    return True


def resume_uploads():
    for name, entry in _read_state().items():
        if entry.get("status") == "uploading":
            import livemonitor_server
            path = os.path.join(livemonitor_server.GLOBALS.get("output_dir", ""), name)
            if os.path.isfile(path):
                _active.add(name)
                _log("upload", f"upload: resuming {name}")
                channel = entry.get("channel") or "upload"
                video_url = entry.get("video_url") or ""
                threading.Thread(target=_worker,
                                 args=(channel, video_url, path, name, entry), daemon=True).start()


def _backlog_config():
    import livemonitor_server
    return livemonitor_server.GLOBALS.get("youtube_backlog", {})


def _backlog_path():
    import livemonitor_server
    config = _backlog_config()
    path = config.get("file", "youtube_backlog.json")
    if not os.path.isabs(path):
        path = os.path.join(livemonitor_server.PROJECT_DIR, path)
    return path


def _read_backlog(path=None):
    try:
        with open(path or _backlog_path(), encoding="utf-8") as stream:
            data = json.load(stream)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"day": "", "count": 0, "items": []}


def _write_backlog(data, path=None):
    path = path or _backlog_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _pacific_zone():
    try:
        return ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        _log("upload", "backlog: Pacific timezone data unavailable; using fixed UTC-8")
        return timezone(timedelta(hours=-8), name="UTC-08")


def _today(now_fn, zone):
    current = now_fn()
    if current.tzinfo is None:
        current = current.replace(tzinfo=zone)
    else:
        current = current.astimezone(zone)
    return current


def _channel_busy():
    import livemonitor_server
    with livemonitor_server.STATE_LOCK:
        return any(state.get("status") in ("recording", "finalizing")
                   for state in livemonitor_server.STATE.values())


def _pending_items(data):
    return [item for item in data["items"]
            if isinstance(item, dict) and item.get("status", "pending") == "pending"]


def _backlog_loop(now_fn=None, sleep_fn=None, worker=None):
    """Process queued uploads synchronously; clock and sleep are injectable for tests."""
    zone = _pacific_zone()
    now_fn = now_fn or (lambda: datetime.now(zone))
    sleep_fn = sleep_fn or time.sleep
    worker = worker or _worker
    config = _backlog_config()
    per_day = max(1, int(config.get("per_day", 4)))
    path = _backlog_path()
    data = _read_backlog(path)
    uploaded = sum(item.get("status") == "done" for item in data["items"] if isinstance(item, dict))
    failed = sum(item.get("status") == "failed" for item in data["items"] if isinstance(item, dict))
    missing = sum(item.get("status") == "missing" for item in data["items"] if isinstance(item, dict))

    if not data.get("day"):
        data["day"] = _today(now_fn, zone).date().isoformat()
        data["count"] = int(data.get("count", 0) or 0)
        _write_backlog(data, path)

    while True:
        now = _today(now_fn, zone)
        current_day = now.date().isoformat()
        if data.get("day") != current_day:
            reset_at = datetime.combine(now.date(), datetime_time.min, tzinfo=zone) + BACKLOG_RESET_DELAY
            if now < reset_at:
                sleep_fn(min(BACKLOG_POLL_SECONDS, max(1, (reset_at - now).total_seconds())))
                continue
            data["day"] = current_day
            data["count"] = 0
            _write_backlog(data, path)

        pending = _pending_items(data)
        if not pending:
            _log("upload", f"backlog: complete ({uploaded} uploaded, {failed} failed, {missing} missing)")
            return

        if int(data.get("count", 0)) >= per_day:
            next_day = now.date() + timedelta(days=1)
            reset_at = datetime.combine(next_day, datetime_time.min, tzinfo=zone) + BACKLOG_RESET_DELAY
            sleep_fn(min(BACKLOG_POLL_SECONDS, max(1, (reset_at - now).total_seconds())))
            continue

        item = pending[0]
        name = item.get("file", "")
        upload_state = _read_state()
        if upload_state.get(name, {}).get("status") == "done":
            item["status"] = "done"
            uploaded += 1
            _write_backlog(data, path)
            continue

        with _state_lock:
            active = name in _active
        if active or _channel_busy():
            sleep_fn(BACKLOG_POLL_SECONDS)
            continue

        import livemonitor_server
        full_path = os.path.join(livemonitor_server.GLOBALS.get("output_dir", ""), name)
        if not name or os.path.basename(name) != name or not os.path.isfile(full_path):
            item["status"] = "missing"
            missing += 1
            _write_backlog(data, path)
            continue

        channel = item.get("channel") or "upload"
        video_url = item.get("video_url") or ""
        with _state_lock:
            _active.add(name)
        _set_entry(name, {"status": "uploading", "channel": channel, "video_url": video_url})
        _log("upload", f"backlog: starting {name} ({int(data.get('count', 0)) + 1}/{per_day} today)")
        try:
            if worker is _worker:
                result = worker(channel, video_url, full_path, backlog=True)
            else:
                result = worker(channel, video_url, full_path)
        finally:
            with _state_lock:
                _active.discard(name)

        if result == "quota":
            _set_entry(name, {"status": "pending"})
            _write_backlog(data, path)
            retry_at = _today(now_fn, zone) + BACKLOG_LIMIT_RETRY
            _log("upload", "backlog: upload limit or quota reached, retrying in 3 hours")
            while True:
                remaining = (retry_at - _today(now_fn, zone)).total_seconds()
                if remaining <= 0:
                    break
                sleep_fn(min(BACKLOG_POLL_SECONDS, remaining))
            continue
        if result == "expired":
            _set_entry(name, {"status": "pending"})
            _write_backlog(data, path)
            _log("upload", "backlog: Google sign-in expired; paused until restart")
            return

        item["status"] = "failed" if result == "failed" else "done"
        if item["status"] == "failed":
            failed += 1
        else:
            uploaded += 1
        data["count"] = int(data.get("count", 0)) + 1
        _write_backlog(data, path)


def start_backlog():
    config = _backlog_config()
    if not config.get("enabled", False):
        return False
    if not _pending_items(_read_backlog()):
        _log("upload", "backlog: nothing to do")
        return False
    threading.Thread(target=_backlog_loop, name="youtube-backlog", daemon=True).start()
    return True
