import json
import os
from datetime import datetime
from types import SimpleNamespace

import pytest

import livemonitor_server as server
import youtube_upload as upload


class Response:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise upload.requests.HTTPError(f"HTTP {self.status_code}")


@pytest.fixture
def setup_upload(tmp_path, monkeypatch):
    state = tmp_path / "youtube_uploads.json"
    creds = tmp_path / "youtube_credentials.json"
    creds.write_text(json.dumps({"client_id": "CLIENT", "client_secret": "SECRET", "refresh_token": "REFRESH",
                                 "scopes": [upload.READONLY_SCOPE]}))
    server.GLOBALS = {"youtube_upload_state_file": str(state), "output_dir": str(tmp_path),
                      "youtube_upload": {"enabled": True, "privacy": "private", "credentials_file": str(creds)}}
    monkeypatch.setattr(upload, "_log", lambda *_: None)
    upload._active.clear()
    return tmp_path, state


def test_status_checker_processed_rejected_missing_and_preserves_video_id(setup_upload, monkeypatch):
    _, state_path = setup_upload
    state_path.write_text(json.dumps({
        "processed.mp4": {"status": "done", "video_id": "p1", "custom": "kept"},
        "rejected.mp4": {"status": "done", "video_id": "r1"},
        "missing.mp4": {"status": "done", "video_id": "m1"},
    }))
    monkeypatch.setattr(upload, "_refresh", lambda _: "ACCESS")
    responses = iter([
        Response(200, {"items": [
            {"id": "p1", "status": {"uploadStatus": "processed", "privacyStatus": "private"}},
            {"id": "r1", "status": {"uploadStatus": "rejected", "rejectionReason": "copyright", "privacyStatus": "private"}},
        ]}),
        Response(200, {"items": []}),
    ])
    calls = []
    def get(url, **kwargs):
        calls.append(kwargs)
        return next(responses)
    assert upload._status_check_once(now_fn=lambda: datetime(2026, 12, 16, tzinfo=upload.timezone.utc), get_fn=get) == 3
    result = json.loads(state_path.read_text())
    assert result["processed.mp4"]["yt_status"] == "processed"
    assert result["processed.mp4"]["video_id"] == "p1"
    assert result["processed.mp4"]["custom"] == "kept"
    assert result["rejected.mp4"]["yt_rejection_reason"] == "copyright"
    assert result["missing.mp4"]["yt_status"] == "missing"
    assert calls[0]["params"]["part"] == "status"


def test_status_checker_missing_scope_stops_without_http(setup_upload, monkeypatch):
    _, _ = setup_upload
    import livemonitor_server
    creds = livemonitor_server.GLOBALS["youtube_upload"]["credentials_file"]
    open(creds, "w").write(json.dumps({"client_id": "x", "client_secret": "y", "refresh_token": "z", "scopes": []}))
    monkeypatch.setattr(upload.requests, "get", lambda *a, **k: pytest.fail("unexpected HTTP call"))
    with pytest.raises(upload._StatusCheckStopped):
        upload._status_check_once()


def test_status_checker_403_permission_stops(setup_upload, monkeypatch):
    _, state_path = setup_upload
    state_path.write_text(json.dumps({"clip.mp4": {"status": "done", "video_id": "x"}}))
    monkeypatch.setattr(upload, "_refresh", lambda _: "ACCESS")
    response = Response(403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})
    with pytest.raises(upload._StatusCheckStopped):
        upload._status_check_once(get_fn=lambda *a, **k: response)


TITLE_CASES = [
    ("TikTok Religious Debates! Come Talk! 2026-12-12 00_12_12122026_00-12-30.mkv",
     "TikTok Religious Debates! Come Talk! — 2026-12-12"),
    ("Fatty Panel vs Andrew Wilson_ Something about Mamdani being the Democrat Jesus___ "
     "(12_03_26) 2026-12_03122026_21-50-50.mkv",
     "Fatty Panel vs Andrew Wilson_ Something about Mamdani being the… Jesus___ "
     "(12_03_26) — 2026-12-03"),
    ("CONVO - Rav Arora vs Andrew Wilson Are Christians Demon Worshippers_ (12_09_26) "
     "2026-12-10 02_20_10122026_02-20-32.mkv",
     "CONVO - Rav Arora vs Andrew Wilson Are Christians Demon Worshippers_ "
     "(12_09_26) — 2026-12-10"),
    ("TikTok Religious Debates! Come Talk! RECOVERED (sAh2DTqDB_8).mkv",
     "TikTok Religious Debates! Come Talk! RECOVERED (sAh2DTqDB_8)"),
    ("A" * 110 + "_12122026_00-12-30.mkv",
     "A" * 66 + "…" + "A" * 20 + " — 2026-12-12"),
]


@pytest.mark.parametrize(("filename", "expected"), TITLE_CASES)
def test_build_title(filename, expected):
    assert upload.build_title(filename) == expected
    assert len(upload.build_title(filename)) <= 100
    assert "<" not in upload.build_title(filename) and ">" not in upload.build_title(filename)


DESCRIPTION_CASES = [
    (TITLE_CASES[0][0], "TikTok Religious Debates! Come Talk!"),
    (TITLE_CASES[1][0], "Fatty Panel vs Andrew Wilson_ Something about Mamdani being the "
     "Democrat Jesus___ (12_03_26)"),
    (TITLE_CASES[2][0], "CONVO - Rav Arora vs Andrew Wilson Are Christians Demon "
     "Worshippers_ (12_09_26)"),
    (TITLE_CASES[3][0], "TikTok Religious Debates! Come Talk! RECOVERED (sAh2DTqDB_8)"),
    (TITLE_CASES[4][0], "A" * 110),
]


@pytest.mark.parametrize(("filename", "stream_title"), DESCRIPTION_CASES)
def test_build_description(filename, stream_title, tmp_path):
    path = tmp_path / filename
    path.touch()
    details = upload._recording_details(filename)
    start = details[2]
    if start is not None:
        os.utime(path, (start.timestamp() + 5020, start.timestamp() + 5020))
    description = upload.build_description(
        "the_crucible", "https://www.youtube.com/watch?v=video123&list=playlist", str(path))
    metadata = upload._metadata(str(path), "https://www.youtube.com/watch?v=video123&list=playlist",
                                "private", channel="the_crucible")
    assert metadata["snippet"]["description"] == description
    lines = description.splitlines()
    assert lines[0] == stream_title
    assert "Channel: the_crucible" in lines
    assert "Original stream: https://www.youtube.com/watch?v=video123&list=playlist" in lines
    assert "Video ID: video123" in lines
    assert "File: " + filename in lines
    assert lines[-1] == "Recorded by LiveMonitor."
    assert len(description) < 5000
    assert "<" not in description and ">" not in description
    if start is None:
        assert not any(line.startswith("Recorded:") for line in lines)
    else:
        local_start = start.astimezone()
        local_end = datetime.fromtimestamp(start.timestamp() + 5020).astimezone()
        expected = "Recorded: %s to %s (about 1h 23m)" % (
            local_start.strftime("%Y-%m-%d %H:%M:%S %Z"),
            local_end.strftime("%Y-%m-%d %H:%M:%S %Z"))
        assert expected in lines


def test_build_description_omits_unknown_channel_and_stream(tmp_path):
    path = tmp_path / "TikTok Religious Debates! Come Talk! RECOVERED (sAh2DTqDB_8).mkv"
    path.touch()
    description = upload.build_description("upload", "", str(path))
    assert "Channel:" not in description
    assert "Original stream:" not in description
    assert "Video ID:" not in description


@pytest.mark.parametrize("value", ["public", "bad", None])
def test_invalid_privacy_is_private(value, setup_upload):
    server.GLOBALS["youtube_upload"]["privacy"] = value
    assert upload._privacy(upload._config(), "test") == "private"


def test_token_refresh_request(setup_upload, monkeypatch):
    calls = []
    monkeypatch.setattr(upload.requests, "post", lambda *a, **kw:
                        calls.append((a, kw)) or Response(200, {"access_token": "ACCESS"}))
    assert upload._refresh(upload._credentials()) == "ACCESS"
    assert calls[0][1]["data"]["grant_type"] == "refresh_token"


def test_resumable_308_then_200(setup_upload, monkeypatch):
    path = setup_upload[0] / "clip.mkv"
    path.write_bytes(b"content")
    monkeypatch.setattr(upload, "_refresh", lambda _: "ACCESS")
    calls = []
    def request(method, *args, **kwargs):
        if method == "post":
            return Response(200, headers={"Location": "https://session.secret"})
        calls.append((args[0], kwargs))
        return Response(308, headers={"Range": "bytes=0-2"}) if len(calls) == 1 else Response(200, {"id": "VID"})
    monkeypatch.setattr(upload, "_request", request)
    assert upload._upload(str(path), "https://youtube.com/watch?v=x", "private", {}, {})[0] == "VID"
    assert calls[0][1]["headers"]["Content-Range"] == "bytes 0-6/7"
    assert calls[1][1]["headers"]["Content-Range"] == "bytes 3-6/7"


def test_http_400_fallback_without_paid_fields(setup_upload, monkeypatch):
    path = setup_upload[0] / "v.mp4"
    path.write_bytes(b"x")
    monkeypatch.setattr(upload, "_refresh", lambda _: "A")
    posts = []
    def request(method, *args, **kwargs):
        if method == "post":
            posts.append(kwargs)
            return Response(400) if len(posts) == 1 else Response(200, headers={"Location": "session"})
        return Response(200, {"id": "id"})
    monkeypatch.setattr(upload, "_request", request)
    assert upload._upload(str(path), "", "private", {}, {})[0] == "id"
    assert "paidProductPlacementDetails" in posts[0]["json"]
    assert "paidProductPlacementDetails" not in posts[1]["json"]


def test_network_error_queries_session_then_resumes(setup_upload, monkeypatch):
    path = setup_upload[0] / "v.mp4"
    path.write_bytes(b"abcdefgh")
    monkeypatch.setattr(upload, "_refresh", lambda _: "A")
    calls = []
    def request(method, *args, **kwargs):
        if method == "post":
            return Response(200, headers={"Location": "session-secret"})
        calls.append(kwargs)
        if len(calls) == 1:
            raise upload.requests.ConnectionError("offline")
        if len(calls) == 2:
            return Response(308, headers={"Range": "bytes=0-2"})
        if kwargs.get("headers", {}).get("Content-Range") == "bytes */8":
            return Response(308, headers={"Range": "bytes=0-2"})
        return Response(200, {"id": "recovered"})
    monkeypatch.setattr(upload, "_request", request)
    with pytest.raises(upload.requests.ConnectionError):
        upload._upload(str(path), "", "private", {}, {})
    state = json.loads(setup_upload[1].read_text())
    assert state["v.mp4"]["session_url"] == "session-secret"
    assert upload._upload(str(path), "", "private", {}, state["v.mp4"])[0] == "recovered"


def test_upload_state_written_and_done_entry_persists(setup_upload, monkeypatch):
    tmp, state = setup_upload
    path = tmp / "v.mp4"
    path.write_bytes(b"x")
    monkeypatch.setattr(upload, "_refresh", lambda _: "A")
    monkeypatch.setattr(upload, "_request", lambda method, *a, **k:
                        Response(200, {"id": "DONE"}) if method == "put" else
                        Response(200, headers={"Location": "session"}))
    monkeypatch.setattr(upload, "_refresh", lambda _: "A")
    upload._worker("ch", "", str(path))
    assert json.loads(state.read_text())["v.mp4"] == {"status": "done", "video_id": "DONE"}


def test_invalid_grant_stops_without_retry(setup_upload, monkeypatch):
    monkeypatch.setattr(upload.requests, "post", lambda *a, **k: Response(400, {"error": "invalid_grant"}))
    with pytest.raises(upload._ExpiredSignIn):
        upload._refresh(upload._credentials())


def test_quota_stops(setup_upload):
    with pytest.raises(upload._QuotaExceeded):
        upload._api_error(Response(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}))


@pytest.mark.parametrize("status", [400, 403])
def test_upload_limit_reason_is_quota_for_400_and_403(status):
    response = Response(status, {"error": {"errors": [{"reason": "uploadLimitExceeded"}]}})
    with pytest.raises(upload._QuotaExceeded, match="uploadLimitExceeded"):
        upload._api_error(response)


def test_non_quota_400_remains_upload_failure():
    response = Response(400, {"error": {"errors": [{"reason": "invalidParameter"}]}})
    with pytest.raises(upload._UploadFailure, match="invalidParameter"):
        upload._api_error(response)


def test_resumable_session_start_classifies_400_upload_limit_as_quota(setup_upload, monkeypatch):
    path = setup_upload[0] / "quota.mkv"
    path.write_bytes(b"content")
    monkeypatch.setattr(upload, "_refresh", lambda _: "ACCESS")
    calls = []

    def request(method, *args, **kwargs):
        calls.append(method)
        return Response(400, {"error": {"errors": [{"reason": "uploadLimitExceeded"}]}})

    monkeypatch.setattr(upload, "_request", request)
    with pytest.raises(upload._QuotaExceeded):
        upload._upload(str(path), "", "private", {}, {})
    assert calls == ["post"]


def test_disabled_and_channel_opt_out_do_not_start_upload(monkeypatch):
    calls = []
    monkeypatch.setattr(upload, "start_upload", lambda *a: calls.append(a))
    server.GLOBALS = {"channels": [{"name": "off", "youtube_upload": False}],
                      "youtube_upload": {"enabled": False}, "repair_with_finished_video": False}
    server._start_finished_video_repair("off", "id", "title", "", ".", "720p", "x.mkv")
    server.GLOBALS["youtube_upload"]["enabled"] = True
    server._start_finished_video_repair("off", "id", "title", "", ".", "720p", "x.mkv")
    assert calls == []


def test_done_state_never_reuploads(setup_upload):
    tmp, state = setup_upload
    path = tmp / "clip.mp4"
    path.write_bytes(b"x")
    state.write_text(json.dumps({"clip.mp4": {"status": "done", "video_id": "id"}}))
    assert upload.start_upload("ch", "", str(path)) is False


def test_startup_resumes_uploading_entry(setup_upload, monkeypatch):
    tmp, state = setup_upload
    path = tmp / "clip.mp4"
    path.write_bytes(b"x")
    state.write_text(json.dumps({"clip.mp4": {"status": "uploading", "session_url": "SECRET-URL",
                                               "channel": "old_channel",
                                               "video_url": "https://youtube.com/watch?v=old"}}))
    started = []
    monkeypatch.setattr(upload.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: started.append(kw)))
    upload.resume_uploads()
    assert len(started) == 1
    assert started[0]["args"][:2] == ("old_channel", "https://youtube.com/watch?v=old")
    assert started[0]["args"][-1]["session_url"] == "SECRET-URL"
    upload._set_entry("clip.mp4", {"status": "done"})
    saved = json.loads(state.read_text())["clip.mp4"]
    assert saved["status"] == "done"
    assert saved["channel"] == "old_channel"
    assert saved["video_url"] == "https://youtube.com/watch?v=old"


def test_startup_resume_defaults_metadata_for_existing_entries(setup_upload, monkeypatch):
    tmp, state = setup_upload
    path = tmp / "clip.mp4"
    path.write_bytes(b"x")
    state.write_text(json.dumps({"clip.mp4": {"status": "uploading"}}))
    started = []
    monkeypatch.setattr(upload.threading, "Thread", lambda **kw:
                        SimpleNamespace(start=lambda: started.append(kw)))
    upload.resume_uploads()
    assert started[0]["args"][:2] == ("upload", "")


def test_log_line_has_no_credentials_or_session_url(setup_upload, monkeypatch):
    lines = []
    monkeypatch.setattr(upload, "_log", lambda _, line: lines.append(line))
    upload._log("ch", "upload: scheduled")
    assert not any(secret in line for line in lines
                   for secret in ("ACCESS", "REFRESH", "SECRET", "https://secret-session"))
