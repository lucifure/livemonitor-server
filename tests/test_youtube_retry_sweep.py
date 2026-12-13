import json
import os
from datetime import datetime, timezone

import livemonitor_server as server
import youtube_upload as upload


def retry_env(tmp_path, monkeypatch):
    output = tmp_path / "recordings"
    output.mkdir()
    state = tmp_path / "youtube_uploads.json"
    backlog = tmp_path / "youtube_backlog.json"
    monkeypatch.setattr(server, "GLOBALS", {
        "PROJECT_DIR": str(tmp_path), "output_dir": str(output),
        "youtube_upload_state_file": str(state),
        "youtube_upload": {"enabled": True, "privacy": "private"},
        "youtube_backlog": {"enabled": True, "file": str(backlog)},
    })
    monkeypatch.setattr(server, "STATE", {"channel": {"status": "idle"}})
    upload._active.clear()
    return output, state, backlog


class StopLoop(Exception):
    pass


def finish_after_one_cycle(_seconds):
    raise StopLoop


def test_retry_waits_until_due_and_marks_success_done(tmp_path, monkeypatch):
    output, state, _ = retry_env(tmp_path, monkeypatch)
    (output / "clip.mkv").write_bytes(b"video")
    now = [100]
    state.write_text(json.dumps({"clip.mkv": {"status": "retry", "retry_at": 200,
                                                  "channel": "old", "video_url": "watch"}}))
    attempts = []

    def worker(channel, video_url, path):
        attempts.append((channel, video_url, os.path.basename(path), now[0]))
        return None

    def sleep(seconds):
        now[0] += seconds
        if attempts:
            raise StopLoop

    try:
        upload._retry_loop(now_fn=lambda: now[0], sleep_fn=sleep, worker=worker)
    except StopLoop:
        pass
    assert attempts == [("old", "watch", "clip.mkv", 400)]
    saved = json.loads(state.read_text())["clip.mkv"]
    assert saved["status"] == "done"
    assert saved["channel"] == "old" and saved["video_url"] == "watch"


def test_retry_success_preserves_worker_video_id_and_existing_metadata(tmp_path, monkeypatch):
    output, state, _ = retry_env(tmp_path, monkeypatch)
    (output / "clip.mkv").write_bytes(b"video")
    state.write_text(json.dumps({"clip.mkv": {"status": "retry", "retry_at": 10,
                                                  "channel": "saved-channel",
                                                  "video_url": "saved-video-url"}}))

    def worker(_channel, _video_url, path):
        upload._set_entry(os.path.basename(path), {"status": "done", "video_id": "VID123"})
        return None

    try:
        upload._retry_loop(now_fn=lambda: 10, sleep_fn=finish_after_one_cycle, worker=worker)
    except StopLoop:
        pass
    saved = json.loads(state.read_text())["clip.mkv"]
    assert saved == {"status": "done", "video_id": "VID123",
                     "channel": "saved-channel", "video_url": "saved-video-url"}


def test_retry_quota_reschedules_three_hours_and_persists(tmp_path, monkeypatch):
    output, state, _ = retry_env(tmp_path, monkeypatch)
    (output / "clip.mkv").write_bytes(b"video")
    now = 50_000
    state.write_text(json.dumps({"clip.mkv": {"status": "retry", "retry_at": now,
                                                  "channel": "c", "video_url": "v"}}))

    try:
        upload._retry_loop(now_fn=lambda: now, sleep_fn=finish_after_one_cycle,
                           worker=lambda *_: "quota")
    except StopLoop:
        pass
    saved = json.loads(state.read_text())["clip.mkv"]
    assert saved["status"] == "retry"
    assert saved["retry_at"] == now + upload.UPLOAD_RETRY_SECONDS
    assert saved["channel"] == "c" and saved["video_url"] == "v"


def test_retry_expired_pauses_until_restart_and_keeps_retry_entry(tmp_path, monkeypatch):
    output, state, _ = retry_env(tmp_path, monkeypatch)
    (output / "clip.mkv").write_bytes(b"video")
    state.write_text(json.dumps({"clip.mkv": {"status": "retry", "retry_at": 10,
                                                  "channel": "c", "video_url": "v"}}))
    logs = []
    monkeypatch.setattr(upload, "_log", lambda _channel, line: logs.append(line))
    assert upload._retry_loop(now_fn=lambda: 10, sleep_fn=lambda _: None,
                              worker=lambda *_: "expired") is None
    saved = json.loads(state.read_text())["clip.mkv"]
    assert saved["status"] == "retry" and saved["retry_at"] == 10
    assert sum("paused until restart" in line for line in logs) == 1


def test_retry_other_failure_marks_failed_and_file_survives_restart(tmp_path, monkeypatch):
    output, state, _ = retry_env(tmp_path, monkeypatch)
    (output / "clip.mkv").write_bytes(b"video")
    original = {"status": "retry", "retry_at": 10, "channel": "c", "video_url": "v"}
    state.write_text(json.dumps({"clip.mkv": original}))
    # A new loop reads the persisted retry entry instead of relying on in-memory state.
    called = []
    try:
        upload._retry_loop(now_fn=lambda: 10, sleep_fn=finish_after_one_cycle,
                           worker=lambda channel, url, path: called.append((channel, url)) or "failed")
    except StopLoop:
        pass
    assert called == [("c", "v")]
    assert json.loads(state.read_text())["clip.mkv"]["status"] == "failed"


def test_start_retry_logs_count_and_respects_retry_config(tmp_path, monkeypatch):
    _, state, _ = retry_env(tmp_path, monkeypatch)
    state.write_text(json.dumps({"a.mkv": {"status": "retry"},
                                 "b.mkv": {"status": "retry"}}))
    logs = []
    threads = []
    monkeypatch.setattr(upload, "_log", lambda _channel, line: logs.append(line))

    class Thread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.daemon = kwargs["daemon"]
            threads.append(self)

        def is_alive(self):
            return False

        def start(self):
            pass

    monkeypatch.setattr(upload.threading, "Thread", Thread)
    assert upload.start_retry() is True
    assert logs == ["upload: 2 recording(s) waiting to retry"]
    assert threads[-1].daemon is True
    server.GLOBALS["youtube_upload"]["retry"] = False
    assert upload.start_retry() is False


def make_old_file(path, size=upload.SWEEP_MIN_SIZE, age=3600, now=None):
    path.write_bytes(b"x" * size)
    timestamp = (now or datetime(2026, 12, 13, 12, tzinfo=timezone.utc).timestamp()) - age
    os.utime(path, (timestamp, timestamp))


def test_sweep_filters_candidates_orders_oldest_and_respects_max(tmp_path, monkeypatch):
    output, state, backlog = retry_env(tmp_path, monkeypatch)
    server.GLOBALS["youtube_upload"].update(sweep_since="2026-12-12", sweep_max=2)
    now = datetime(2026, 12, 13, 12, tzinfo=timezone.utc).timestamp()
    for name, age in (("old.mkv", 5000), ("newer.mp4", 4000), ("later.mkv", 3000)):
        make_old_file(output / name, age=age, now=now)
    make_old_file(output / "part.f123.mkv", age=5000, now=now)
    make_old_file(output / "partial.part.mkv", age=5000, now=now)
    make_old_file(output / "fragment.ytdl.mp4", age=5000, now=now)
    make_old_file(output / "small.mkv", size=upload.SWEEP_MIN_SIZE - 1, age=5000, now=now)
    make_old_file(output / "recent.mkv", age=upload.SWEEP_MIN_AGE - 1, now=now)
    make_old_file(output / "too_old.mkv", age=3 * 86400, now=now)
    make_old_file(output / "handled.mkv", age=5000, now=now)
    make_old_file(output / "queued.mkv", age=5000, now=now)
    state.write_text(json.dumps({"handled.mkv": {"status": "failed"}}))
    backlog.write_text(json.dumps({"day": "", "count": 0,
                                   "items": [{"file": "queued.mkv", "status": "pending"}]}))
    selected = []
    logs = []
    monkeypatch.setattr(upload, "_log", lambda _channel, line: logs.append(line))
    count = upload._sweep_once(now_fn=lambda: now,
                               worker=lambda channel, url, path: selected.append(
                                   (channel, url, os.path.basename(path))) or True)
    assert count == 2
    assert selected == [("", "", "old.mkv"), ("", "", "newer.mp4")]
    assert logs == ["sweep: queued old.mkv", "sweep: queued newer.mp4"]


def test_sweep_is_disabled_when_since_empty_and_skips_busy_channels(tmp_path, monkeypatch):
    output, _, _ = retry_env(tmp_path, monkeypatch)
    path = output / "eligible.mkv"
    now = datetime(2026, 12, 13, 12, tzinfo=timezone.utc).timestamp()
    make_old_file(path, now=now)
    selected = []
    assert upload._sweep_once(now_fn=lambda: now,
                              worker=lambda *args: selected.append(args) or True) == 0
    assert selected == []

    server.GLOBALS["youtube_upload"]["sweep_since"] = "2026-12-12"
    server.STATE["channel"]["status"] = "finalizing"
    assert upload._sweep_once(now_fn=lambda: now,
                              worker=lambda *args: selected.append(args) or True) == 0
    assert selected == []


def test_sweep_loop_waits_five_minutes_then_six_hours(monkeypatch):
    sleeps = []
    sweeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise StopLoop

    monkeypatch.setattr(upload, "_sweep_once", lambda **kwargs: sweeps.append(kwargs))
    try:
        upload._sweep_loop(now_fn=lambda: 0, sleep_fn=sleep, worker=lambda *_: True)
    except StopLoop:
        pass
    assert sleeps == [upload.SWEEP_INITIAL_DELAY, upload.SWEEP_INTERVAL]
    assert len(sweeps) == 1
