import json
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
    creds.write_text(json.dumps({"client_id": "CLIENT", "client_secret": "SECRET", "refresh_token": "REFRESH"}))
    server.GLOBALS = {"youtube_upload_state_file": str(state), "output_dir": str(tmp_path),
                      "youtube_upload": {"enabled": True, "privacy": "private", "credentials_file": str(creds)}}
    monkeypatch.setattr(upload, "_log", lambda *_: None)
    upload._active.clear()
    return tmp_path, state


def test_title_rules():
    assert upload.build_title("hello.mp4") == "hello"
    assert upload.build_title("<clip>.mkv") == "_clip_"
    title = upload.build_title("a" * 90 + "20261207_123456.mp4")
    assert len(title) == 100 and title[79] == "…" and title.endswith("20261207_123456")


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
    state.write_text(json.dumps({"clip.mp4": {"status": "uploading", "session_url": "SECRET-URL"}}))
    started = []
    monkeypatch.setattr(upload.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: started.append(kw)))
    upload.resume_uploads()
    assert len(started) == 1
    assert started[0]["args"][-1]["session_url"] == "SECRET-URL"


def test_log_line_has_no_credentials_or_session_url(setup_upload, monkeypatch):
    lines = []
    monkeypatch.setattr(upload, "_log", lambda _, line: lines.append(line))
    upload._log("ch", "upload: scheduled")
    assert not any(secret in line for line in lines
                   for secret in ("ACCESS", "REFRESH", "SECRET", "https://secret-session"))
