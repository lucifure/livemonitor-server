import json
import os
from datetime import datetime, timedelta, timezone

import pytest

import livemonitor_server as server
import youtube_upload as upload

PACIFIC = timezone(timedelta(hours=-8))


@pytest.fixture
def backlog_env(tmp_path, monkeypatch):
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    queue = tmp_path / "youtube_backlog.json"
    state = tmp_path / "youtube_uploads.json"
    monkeypatch.setattr(server, "GLOBALS", {
        "PROJECT_DIR": str(tmp_path),
        "output_dir": str(recordings),
        "youtube_upload_state_file": str(state),
        "youtube_upload": {"enabled": True, "privacy": "private"},
        "youtube_backlog": {"enabled": True, "per_day": 4, "file": str(queue)},
    })
    monkeypatch.setattr(server, "STATE", {"channel": {"status": "idle"}})
    monkeypatch.setattr(upload, "_pacific_zone", lambda: PACIFIC)
    upload._active.clear()
    return recordings, queue, state


def add_items(queue, names, day="2026-12-12", count=0):
    queue.write_text(json.dumps({"day": day, "count": count, "items": [
        {"file": name, "channel": "channel", "video_url": "https://youtube.com/watch?v=id",
         "status": "pending"} for name in names]}))


def fake_worker(state_path, outcomes=None, days=None):
    outcomes = iter(outcomes or [])

    def worker(channel, video_url, path):
        result = next(outcomes, None)
        if days is not None:
            days.append((os.path.basename(path), DAYS_NOW[0]().date().isoformat()))
        status = "failed" if result in ("quota", "expired", "failed") else "done"
        current = {}
        if state_path.exists():
            current = json.loads(state_path.read_text())
        current[os.path.basename(path)] = {"status": status}
        state_path.write_text(json.dumps(current))
        return result

    return worker


DAYS_NOW = [None]


def test_config_key_defaults_and_relative_path(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "PROJECT_DIR", str(tmp_path))
    assert server.youtube_backlog_config({}) == {
        "enabled": False, "per_day": 4, "file": str(tmp_path / "youtube_backlog.json")}
    assert server.youtube_backlog_config({"youtube_backlog": {
        "enabled": True, "file": "queue.json"}}) == {
            "enabled": True, "per_day": 4, "file": str(tmp_path / "queue.json")}


def test_disabled_backlog_does_not_start_or_log(backlog_env, monkeypatch):
    logs = []
    monkeypatch.setattr(upload, "_log", lambda *args: logs.append(args))
    server.GLOBALS["youtube_backlog"]["enabled"] = False
    monkeypatch.setattr(upload.threading, "Thread", lambda **kwargs: pytest.fail("thread started"))
    assert upload.start_backlog() is False
    assert logs == []


def test_enabled_without_pending_logs_nothing_to_do_once(backlog_env, monkeypatch):
    logs = []
    monkeypatch.setattr(upload, "_log", lambda _, line: logs.append(line))
    assert upload.start_backlog() is False
    assert logs == ["backlog: nothing to do"]


def test_per_day_cap_is_four_and_count_resets_after_pacific_midnight(backlog_env, monkeypatch):
    recordings, queue, state = backlog_env
    names = [f"clip-{n}.mkv" for n in range(5)]
    for name in names:
        (recordings / name).write_bytes(b"x")
    add_items(queue, names)
    zone = PACIFIC
    now = [datetime(2026, 12, 12, 12, tzinfo=zone)]
    DAYS_NOW[0] = lambda: now[0]
    started = []

    def sleep(seconds):
        now[0] += timedelta(seconds=seconds)

    upload._backlog_loop(now_fn=lambda: now[0], sleep_fn=sleep,
                         worker=fake_worker(state, days=started))
    counts = {}
    for _, day in started:
        counts[day] = counts.get(day, 0) + 1
    assert counts == {"2026-12-12": 4, "2026-12-13": 1}
    saved = json.loads(queue.read_text())
    assert saved["count"] == 1
    assert saved["day"] == "2026-12-13"


def test_rollover_waits_until_ten_minutes_after_pacific_midnight(backlog_env):
    recordings, queue, state = backlog_env
    (recordings / "next.mkv").write_bytes(b"x")
    add_items(queue, ["next.mkv"], day="2026-12-11", count=3)
    zone = PACIFIC
    now = [datetime(2026, 12, 12, 0, 5, tzinfo=zone)]
    calls = []

    def sleep(seconds):
        calls.append(seconds)
        now[0] += timedelta(seconds=seconds)

    upload._backlog_loop(now_fn=lambda: now[0], sleep_fn=sleep,
                         worker=fake_worker(state))
    assert calls and sum(calls) >= 5 * 60
    assert now[0].hour == 0 and now[0].minute >= 10
    assert json.loads(queue.read_text())["day"] == "2026-12-12"


def test_count_is_persisted_and_resumed_on_same_day(backlog_env):
    recordings, queue, state = backlog_env
    (recordings / "clip.mkv").write_bytes(b"x")
    add_items(queue, ["clip.mkv"], count=3)
    zone = PACIFIC
    now = datetime(2026, 12, 12, 12, tzinfo=zone)
    upload._backlog_loop(now_fn=lambda: now, sleep_fn=lambda _: None,
                         worker=fake_worker(state))
    saved = json.loads(queue.read_text())
    assert saved["count"] == 4
    assert saved["day"] == "2026-12-12"


def test_quota_keeps_item_pending_waits_three_hours_retries_and_continues(backlog_env, monkeypatch):
    recordings, queue, state = backlog_env
    names = ["clip.mkv", "next.mkv"]
    for name in names:
        (recordings / name).write_bytes(b"x")
    add_items(queue, names)
    zone = PACIFIC
    now = [datetime(2026, 12, 12, 12, tzinfo=zone)]
    sleeps = []
    attempts = []
    results = iter(("quota", None, None))
    logs = []
    monkeypatch.setattr(upload, "_log", lambda _, line: logs.append(line))

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += timedelta(seconds=seconds)

    def worker(channel, video_url, path):
        name = os.path.basename(path)
        attempts.append((name, now[0]))
        result = next(results)
        current = json.loads(state.read_text()) if state.exists() else {}
        current[name] = {"status": "failed" if result == "quota" else "done"}
        state.write_text(json.dumps(current))
        return result

    upload._backlog_loop(now_fn=lambda: now[0], sleep_fn=sleep, worker=worker)
    saved = json.loads(queue.read_text())
    assert [name for name, _ in attempts] == ["clip.mkv", "clip.mkv", "next.mkv"]
    assert attempts[1][1] - attempts[0][1] == upload.BACKLOG_LIMIT_RETRY
    assert sleeps and set(sleeps) == {upload.BACKLOG_POLL_SECONDS}
    assert sum(sleeps) == upload.BACKLOG_LIMIT_RETRY.total_seconds()
    assert [item["status"] for item in saved["items"]] == ["done", "done"]
    assert saved["count"] == 2
    assert json.loads(state.read_text())["clip.mkv"]["status"] == "done"
    assert "backlog: upload limit or quota reached, retrying in 3 hours" in logs


def test_expired_pauses_until_restart_and_keeps_item_pending(backlog_env, monkeypatch):
    recordings, queue, state = backlog_env
    (recordings / "clip.mkv").write_bytes(b"x")
    add_items(queue, ["clip.mkv"])
    logs = []
    monkeypatch.setattr(upload, "_log", lambda _, line: logs.append(line))
    zone = PACIFIC
    now = datetime(2026, 12, 12, 12, tzinfo=zone)
    upload._backlog_loop(now_fn=lambda: now, sleep_fn=lambda _: None,
                         worker=lambda *_: "expired")
    assert json.loads(queue.read_text())["items"][0]["status"] == "pending"
    assert json.loads(state.read_text())["clip.mkv"]["status"] == "pending"
    assert sum("sign-in expired" in line for line in logs) == 1


def test_busy_channel_waits_without_counting(backlog_env):
    recordings, queue, state = backlog_env
    (recordings / "clip.mkv").write_bytes(b"x")
    add_items(queue, ["clip.mkv"])
    server.STATE["channel"]["status"] = "recording"
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        server.STATE["channel"]["status"] = "idle"

    zone = PACIFIC
    now = datetime(2026, 12, 12, 12, tzinfo=zone)
    upload._backlog_loop(now_fn=lambda: now, sleep_fn=sleep,
                         worker=fake_worker(state))
    assert slept == [upload.BACKLOG_POLL_SECONDS]
    saved = json.loads(queue.read_text())
    assert saved["count"] == 1
    assert saved["items"][0]["status"] == "done"


def test_already_done_and_active_items_are_skipped(backlog_env):
    recordings, queue, state = backlog_env
    names = ["already.mkv", "in-progress.mkv"]
    for name in names:
        (recordings / name).write_bytes(b"x")
    add_items(queue, names)
    state.write_text(json.dumps({names[0]: {"status": "done"}}))
    upload._active.add(names[1])
    slept = []

    def sleep(_):
        slept.append(True)
        upload._active.discard(names[1])

    zone = PACIFIC
    now = datetime(2026, 12, 12, 12, tzinfo=zone)
    upload._backlog_loop(now_fn=lambda: now, sleep_fn=sleep,
                         worker=fake_worker(state))
    saved = json.loads(queue.read_text())
    assert [item["status"] for item in saved["items"]] == ["done", "done"]
    assert saved["count"] == 1
    assert slept == [True]


def test_missing_file_is_marked_and_thread_finishes_after_last_item(backlog_env, monkeypatch):
    recordings, queue, state = backlog_env
    add_items(queue, ["missing.mkv"])
    zone = PACIFIC
    now = datetime(2026, 12, 12, 12, tzinfo=zone)
    upload._backlog_loop(now_fn=lambda: now, sleep_fn=lambda _: None,
                         worker=lambda *_: pytest.fail("missing file uploaded"))
    saved = json.loads(queue.read_text())
    assert saved["items"][0]["status"] == "missing"
    assert saved["count"] == 0

    (recordings / "ok.mkv").write_bytes(b"x")
    add_items(queue, ["ok.mkv"])
    ended = []

    class InlineThread:
        def __init__(self, target, **kwargs):
            self.target = target
        def start(self):
            self.target()
            ended.append(True)

    monkeypatch.setattr(upload.threading, "Thread", InlineThread)
    real_loop = upload._backlog_loop
    monkeypatch.setattr(upload, "_backlog_loop", lambda: (
        real_loop(now_fn=lambda: now, sleep_fn=lambda _: None, worker=fake_worker(state)),
        ended.append("complete")))
    assert upload.start_backlog() is True
    assert ended == ["complete", True]


@pytest.mark.parametrize(("exception", "expected"), [
    (upload._QuotaExceeded("quota"), "quota"),
    (upload._ExpiredSignIn(), "expired"),
    (upload._UploadFailure("failed"), "failed"),
])
def test_worker_returns_result_code_without_changing_call_pattern(
        backlog_env, monkeypatch, exception, expected):
    recordings, _, state = backlog_env
    path = recordings / "clip.mkv"
    path.write_bytes(b"x")
    logs = []
    monkeypatch.setattr(upload, "_log", lambda _, line: logs.append(line))
    monkeypatch.setattr(upload, "_credentials", lambda: {})
    monkeypatch.setattr(upload, "_upload", lambda *args: (_ for _ in ()).throw(exception))
    assert upload._worker("channel", "", str(path)) == expected
    saved = json.loads(state.read_text())["clip.mkv"]
    assert saved["status"] == ("retry" if expected == "quota" else "failed")
    if expected == "quota":
        assert "upload: failed (quota)" in logs


def test_backlog_worker_quota_still_uses_backlog_status(backlog_env, monkeypatch):
    recordings, _, state = backlog_env
    path = recordings / "clip.mkv"
    path.write_bytes(b"x")
    monkeypatch.setattr(upload, "_credentials", lambda: {})
    monkeypatch.setattr(upload, "_upload", lambda *args: (_ for _ in ()).throw(
        upload._QuotaExceeded("uploadLimitExceeded")))
    assert upload._worker("channel", "", str(path), backlog=True) == "quota"
    assert json.loads(state.read_text())["clip.mkv"]["status"] == "failed"


def test_non_backlog_quota_worker_sets_three_hour_retry(backlog_env, monkeypatch):
    recordings, _, state = backlog_env
    path = recordings / "clip.mkv"
    path.write_bytes(b"x")
    state.write_text(json.dumps({"clip.mkv": {"status": "uploading", "channel": "channel",
                                               "video_url": "https://youtube.com/watch?v=id"}}))
    monkeypatch.setattr(upload, "_credentials", lambda: {})
    monkeypatch.setattr(upload, "_upload", lambda *args: (_ for _ in ()).throw(
        upload._QuotaExceeded("uploadLimitExceeded")))
    assert upload._worker("channel", "https://youtube.com/watch?v=id", str(path),
                          now_fn=lambda: 1234) == "quota"
    saved = json.loads(state.read_text())["clip.mkv"]
    assert saved == {"channel": "channel", "video_url": "https://youtube.com/watch?v=id",
                     "status": "retry", "retry_at": 1234 + 3 * 60 * 60}

