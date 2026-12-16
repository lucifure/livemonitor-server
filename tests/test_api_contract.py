"""Contract tests for the HTTP API used by the Android app."""
import http.client
import json
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import api_server
import livemonitor_server


@contextmanager
def api(tmp_path, status=None, active=(), pause_callback=None, log_lines=None, thumbs_dir=None):
    calls = []
    stored_logs = ["one", "two"] if log_lines is None else log_lines
    def clear_logs():
        removed = len(stored_logs)
        stored_logs.clear()
        stored_logs.append("Server log cleared from the app.")
        return removed
    ctx = {
        "status": lambda: status or {"server_time": 1, "started_at": 1, "channels": [{"name": "alpha", "url": "https://www.youtube.com/@alpha", "quality": "480p", "status": "idle", "title": "", "last_error": "", "video_id": ""}]},
        "logs": lambda n: stored_logs[-n:],
        "clear_logs": clear_logs,
        "active_prefixes": lambda: list(active),
        "log": calls.append,
        "add_channel": lambda n, u, q: (True, None),
        "remove_channel": lambda n: (True, None),
        "pause_channel": pause_callback or (lambda n: n == "alpha"),
        "resume_channel": lambda n: n == "alpha",
    }
    server = api_server.start_api({"api_token": "test-token", "output_dir": str(tmp_path), "thumbs_dir": str(thumbs_dir or tmp_path.parent / "thumbs"), "api_bind": "127.0.0.1", "api_port": 0}, ctx)
    try:
        yield server, calls
    finally:
        server.shutdown()
        server.server_close()


def request(server, method, path, body=None, token="test-token"):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
    headers = {} if token is None else {"Authorization": "Bearer " + token}
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response.status, dict(response.getheaders()), payload


def test_existing_api_response_shapes_and_status_codes(tmp_path):
    (tmp_path / "old.mp4").write_bytes(b"video")
    with api(tmp_path) as (server, _):
        status, _, data = request(server, "GET", "/status")
        decoded = json.loads(data)
        assert status == 200
        assert {"server_time", "started_at", "channels", "disk"} <= decoded.keys()
        assert {"name", "url", "quality", "status", "title", "last_error", "video_id"} <= decoded["channels"][0].keys()

        status, _, data = request(server, "GET", "/recordings")
        assert status == 200
        assert {"recordings"} == json.loads(data).keys()
        row = json.loads(data)["recordings"][0]
        assert {"name", "size", "modified", "in_progress", "duration", "upload"} == row.keys()
        assert isinstance(row["name"], str) and isinstance(row["size"], int)
        assert isinstance(row["modified"], int) and isinstance(row["in_progress"], bool)
        assert row["duration"] is None
        assert row["upload"] == {"status": "none", "video_id": None, "retry_at": None,
                                 "yt_status": None, "yt_privacy": None, "yt_reason": None, "yt_checked_at": None}

        status, _, data = request(server, "GET", "/logs?limit=1")
        decoded_logs = json.loads(data)
        assert status == 200 and decoded_logs["lines"] == ["two"]
        assert decoded_logs["levels"] == ["INFO"]
        assert isinstance(decoded_logs["utc_offset_seconds"], int)
        status, _, data = request(server, "POST", "/channels", {"name": "new", "url": "https://www.youtube.com/@new", "quality": "480p"})
        assert (status, json.loads(data)) == (201, {"added": "new"})
        status, _, data = request(server, "POST", "/channels/alpha/stop")
        assert (status, json.loads(data)) == (200, {"channel": "alpha", "action": "stop"})
        status, _, data = request(server, "DELETE", "/channels/alpha")
        assert (status, json.loads(data)) == (200, {"removed": "alpha"})


def test_recordings_list_excludes_repair_folder_and_shows_joined_files(tmp_path):
    (tmp_path / "visible.mkv").write_bytes(b"recording")
    (tmp_path / "visible_joined.mkv").write_bytes(b"repaired")
    (tmp_path / ".repair").mkdir()
    (tmp_path / ".repair" / "download.mkv").write_bytes(b"temporary")
    with api(tmp_path) as (server, _):
        status, _, payload = request(server, "GET", "/recordings")
    names = [row["name"] for row in json.loads(payload)["recordings"]]
    assert status == 200
    assert sorted(names) == ["visible.mkv", "visible_joined.mkv"]


def test_recordings_upload_status_mappings(tmp_path):
    state_path = tmp_path / "youtube_uploads.json"
    livemonitor_server.GLOBALS["youtube_upload_state_file"] = str(state_path)
    entries = {
        "done.mp4": {"status": "done", "video_id": "abc123", "credential": "secret"},
        "active.mp4": {"status": "uploading", "token": "secret"},
        "retry.mp4": {"status": "retry", "retry_at": 1234567890},
        "failed.mp4": {"status": "failed", "error": "private details"},
        "other.mp4": {"status": "done", "video_id": "wrong"},
    }
    state_path.write_text(json.dumps(entries), encoding="utf-8")
    for name in ("done.mp4", "active.mp4", "retry.mp4", "failed.mp4", "plain.mp4"):
        (tmp_path / name).write_bytes(b"x")
    with api(tmp_path) as (server, _):
        status, _, payload = request(server, "GET", "/recordings")
    assert status == 200
    rows = {row["name"]: row for row in json.loads(payload)["recordings"]}
    null_yt = {"yt_status": None, "yt_privacy": None, "yt_reason": None, "yt_checked_at": None}
    assert rows["done.mp4"]["upload"] == {"status": "uploaded", "video_id": "abc123", "retry_at": None, **null_yt}
    assert rows["active.mp4"]["upload"] == {"status": "uploading", "video_id": None, "retry_at": None, **null_yt}
    assert rows["retry.mp4"]["upload"] == {"status": "waiting", "video_id": None, "retry_at": 1234567890, **null_yt}
    assert rows["failed.mp4"]["upload"] == {"status": "failed", "video_id": None, "retry_at": None, **null_yt}
    assert rows["plain.mp4"]["upload"] == {"status": "none", "video_id": None, "retry_at": None, **null_yt}
    assert "credential" not in payload.decode() and "secret" not in payload.decode()


def test_recordings_upload_missing_state_file_returns_none(tmp_path):
    livemonitor_server.GLOBALS["youtube_upload_state_file"] = str(tmp_path / "missing.json")
    (tmp_path / "clip.mp4").write_bytes(b"x")
    with api(tmp_path) as (server, _):
        _, _, payload = request(server, "GET", "/recordings")
    row = json.loads(payload)["recordings"][0]
    assert row["upload"] == {"status": "none", "video_id": None, "retry_at": None,
                             "yt_status": None, "yt_privacy": None, "yt_reason": None, "yt_checked_at": None}


def test_auth_and_recording_status_codes(tmp_path):
    (tmp_path / "active.mp4").write_bytes(b"x")
    with api(tmp_path, active=("active",)) as (server, _):
        status, _, data = request(server, "GET", "/status", token="wrong")
        assert (status, json.loads(data)) == (401, {"error": "unauthorized"})
        status, _, data = request(server, "GET", "/recordings/active.mp4")
        assert (status, json.loads(data)) == (409, {"error": "recording in progress"})
        status, _, data = request(server, "DELETE", "/recordings/missing.mp4")
        assert (status, json.loads(data)) == (404, {"error": "not found"})


def test_stop_api_returns_while_recording_worker_is_still_running(tmp_path):
    release = threading.Event()
    stop_requested = threading.Event()
    worker = threading.Thread(target=release.wait)
    worker.start()
    def request_stop(name):
        stop_requested.set()
        return name == "alpha"
    try:
        with api(tmp_path, pause_callback=request_stop) as (server, _):
            status, _, payload = request(server, "POST", "/channels/alpha/stop")
            assert (status, json.loads(payload)) == (200, {"channel": "alpha", "action": "stop"})
            assert stop_requested.is_set()
            assert worker.is_alive()
    finally:
        release.set()
        worker.join(timeout=1)


def test_api_rejects_invalid_names_urls_and_file_escapes(tmp_path):
    outside = tmp_path.parent / "outside.mp4"
    outside.write_bytes(b"secret")
    os.symlink(outside, tmp_path / "link.mp4")
    with api(tmp_path) as (server, _):
        for name in ("", "a" * 65, "bad/name"):
            status, _, _ = request(server, "POST", "/channels", {"name": name, "url": "https://youtube.com/@x", "quality": "480p"})
            assert status == 400
        for url in ("http://youtube.com/@x", "https://evil.example/@x"):
            status, _, _ = request(server, "POST", "/channels", {"name": "valid", "url": url, "quality": "480p"})
            assert status == 400
        for path in ("/recordings/../outside.mp4", "/recordings/link.mp4"):
            status, _, data = request(server, "GET", path)
            assert (status, json.loads(data)) == (404, {"error": "not found"})


def test_logs_response_includes_matching_levels_and_local_utc_offset(tmp_path, monkeypatch):
    import api_server as module
    monkeypatch.setattr(module.time, "localtime", lambda: SimpleNamespace(tm_gmtoff=19800))
    lines = ["recording saved: x.mp4", "Waiting 30s before retry", "ERROR: recording saved"]
    with api(tmp_path, log_lines=lines) as (server, _):
        status, _, payload = request(server, "GET", "/logs?limit=3")
        decoded = json.loads(payload)
        assert status == 200
        assert decoded["lines"] == lines
        assert decoded["levels"] == ["SUCCESS", "WARNING", "ERROR"]
        assert decoded["utc_offset_seconds"] == 19800
        assert len(decoded["lines"]) == len(decoded["levels"])


def test_logs_limit_is_capped_at_2000(tmp_path):
    lines = [f"line {index}" for index in range(2200)]
    with api(tmp_path, log_lines=lines) as (server, _):
        status, _, payload = request(server, "GET", "/logs?limit=9000")
        decoded = json.loads(payload)
        assert status == 200
        assert len(decoded["lines"]) == 2000
        assert decoded["lines"][0] == "line 200"
        assert len(decoded["levels"]) == 2000


def test_delete_logs_requires_token_and_clears_buffer(tmp_path):
    lines = ["first", "second", "third"]
    with api(tmp_path, log_lines=lines) as (server, _):
        status, _, payload = request(server, "DELETE", "/logs", token=None)
        assert (status, json.loads(payload)) == (401, {"error": "unauthorized"})
        assert len(lines) == 3
        status, _, payload = request(server, "DELETE", "/logs")
        assert (status, json.loads(payload)) == (200, {"cleared": 3})
        assert lines == ["Server log cleared from the app."]
        status, _, payload = request(server, "GET", "/logs")
        assert status == 200
        assert json.loads(payload)["lines"] == ["Server log cleared from the app."]


def wait_for(predicate):
    deadline = time.time() + 3
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def fake_media(monkeypatch, duration="12.8", fail_probe=False, make_thumb=True):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if "ffprobe" in args:
            if fail_probe:
                raise subprocess.CalledProcessError(1, args)
            return SimpleNamespace(stdout=duration)
        if make_thumb:
            open(args[-1], "wb").write(b"jpeg")
        return SimpleNamespace(stdout="")
    monkeypatch.setattr(api_server.subprocess, "run", run)
    return calls


def test_duration_worker_cache_and_thumbnail_lifecycle(tmp_path, monkeypatch):
    calls = fake_media(monkeypatch)
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    thumbs = tmp_path.parent / (tmp_path.name + "-thumbs")
    with api(tmp_path, thumbs_dir=thumbs) as (server, _):
        status, _, payload = request(server, "GET", "/recordings")
        row = json.loads(payload)["recordings"][0]
        assert status == 200 and row["duration"] is None
        assert wait_for(lambda: any("ffprobe" in c for c in calls) and any("ffmpeg" in c for c in calls))
        status, _, payload = request(server, "GET", "/recordings")
        row = json.loads(payload)["recordings"][0]
        assert row["duration"] == 12
        assert set(row) == {"name", "size", "modified", "in_progress", "duration", "upload"}
        assert len(json.loads(payload)["recordings"]) == 1
        status, headers, body = request(server, "GET", "/thumbnails/clip.mp4")
        assert status == 200 and headers["Content-Type"] == "image/jpeg"
        assert int(headers["Content-Length"]) == len(body) == 4
        assert len([c for c in calls if "ffprobe" in c]) == 1
        assert len([c for c in calls if "ffmpeg" in c]) == 1
        server.invalidate_media_cache("clip.mp4")
        status, _, _ = request(server, "GET", "/thumbnails/clip.mp4")
        assert status == 404
        request(server, "GET", "/recordings")
        assert wait_for(lambda: len([c for c in calls if "ffprobe" in c]) == 2)
        status, _, payload = request(server, "DELETE", "/recordings/clip.mp4")
        assert status == 200
        assert not list(thumbs.glob("*.jpg"))
        assert json.loads(request(server, "GET", "/recordings")[2])["recordings"] == []


def test_media_worker_skips_active_and_caches_probe_failure(tmp_path, monkeypatch):
    calls = fake_media(monkeypatch, fail_probe=True)
    active_file = tmp_path / "active.mp4"
    active_file.write_bytes(b"active")
    with api(tmp_path, active=("active",)) as (server, _):
        request(server, "GET", "/recordings")
        time.sleep(0.05)
        assert not calls
    active_file.unlink()
    failed = tmp_path / "failed.mkv"
    failed.write_bytes(b"video")
    with api(tmp_path) as (server, log_calls):
        status, _, payload = request(server, "GET", "/recordings")
        assert json.loads(payload)["recordings"][0]["duration"] is None
        assert wait_for(lambda: any("ffprobe" in c for c in calls))
        request(server, "GET", "/recordings")
        time.sleep(0.05)
        assert len([c for c in calls if "ffprobe" in c]) == 1
        assert any("ffprobe failed" in line for line in log_calls)


def test_thumbnail_auth_validation_and_in_progress(tmp_path, monkeypatch):
    (tmp_path / "active.mp4").write_bytes(b"video")
    (tmp_path / "text.txt").write_bytes(b"text")
    with api(tmp_path, active=("active",)) as (server, _):
        status, _, payload = request(server, "GET", "/thumbnails/active.mp4", token=None)
        assert (status, json.loads(payload)) == (401, {"error": "unauthorized"})
        for name in ("missing.mp4", "active.mp4", "text.txt", "../active.mp4"):
            status, _, payload = request(server, "GET", "/thumbnails/" + name)
            assert (status, json.loads(payload)) == (404, {"error": "not found"})


def test_finished_file_is_probed_while_another_recording_is_active(tmp_path, monkeypatch):
    calls = fake_media(monkeypatch)
    (tmp_path / "done.mkv").write_bytes(b"video")
    (tmp_path / "live.mkv").write_bytes(b"growing")
    thumbs = tmp_path.parent / (tmp_path.name + "-thumbs-active")
    with api(tmp_path, active=("live",), thumbs_dir=thumbs) as (server, _):
        request(server, "GET", "/recordings")
        assert wait_for(lambda: any("ffprobe" in c for c in calls))
        assert wait_for(lambda: any("ffmpeg" in c for c in calls))
        rows = {r["name"]: r for r in json.loads(request(server, "GET", "/recordings")[2])["recordings"]}
        assert rows["done.mkv"]["duration"] == 12
        assert rows["live.mkv"]["duration"] is None and rows["live.mkv"]["in_progress"] is True
        assert all(c[-1] != str(tmp_path / "live.mkv") and "live.mkv" not in " ".join(map(str, c)) for c in calls)
