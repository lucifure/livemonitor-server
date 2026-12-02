"""Finished video repair tests use local files and mocked yt-dlp results."""
from types import SimpleNamespace

import livemonitor_server as server


def run_repair(tmp_path, monkeypatch, stated, status="was_live", original_seconds=80,
               repaired_seconds=100, unavailable=False):
    output_dir = tmp_path / "recordings"
    output_dir.mkdir()
    original = output_dir / "clip.mkv"
    original.write_bytes(b"original live recording")
    logs = []
    downloads = []
    invalidated = []
    monkeypatch.setattr(server, "log", lambda channel, message: logs.append(message))
    monkeypatch.setattr(server.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(server, "_audio_length_seconds",
                        lambda path: repaired_seconds if ".repair" in path else original_seconds)
    monkeypatch.setattr(server, "_finished_video_info", lambda _video, _proxy, _channel:
                        (None, None, "unavailable") if unavailable else (stated, status, None))
    monkeypatch.setattr(server.shutil, "disk_usage",
                        lambda _path: SimpleNamespace(free=3 * 1024 ** 3))

    def download(args, _proxy, channel_name=None):
        downloads.append(args)
        destination = args[args.index("-o") + 1]
        with open(destination, "wb") as repaired:
            repaired.write(b"finished video")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(server, "_run_repair_ytdlp", download)
    monkeypatch.setattr(server, "GLOBALS", {
        "cookies_file": "", "invalidate_media_cache": invalidated.append,
    })
    server._finished_video_repair_worker(
        "alpha", "video123", "clip", "", str(output_dir), "720p", str(original),
        initial_wait=0, retry_wait=0, max_tries=1,
    )
    return output_dir, original, logs, downloads, invalidated


def test_complete_recording_does_not_download(tmp_path, monkeypatch):
    _, _, logs, downloads, _ = run_repair(
        tmp_path, monkeypatch, stated=100, original_seconds=90)
    assert downloads == []
    assert any("repair: recording complete (diff 10s)" in line for line in logs)


def test_short_recording_downloads_verifies_and_saves_joined_file(tmp_path, monkeypatch):
    output_dir, original, logs, downloads, invalidated = run_repair(
        tmp_path, monkeypatch, stated=110, original_seconds=80, repaired_seconds=110)
    assert len(downloads) == 1
    assert "--live-from-start" not in downloads[0]
    assert "height<=720" in " ".join(downloads[0])
    assert original.read_bytes() == b"original live recording"
    joined = output_dir / "clip_joined.mkv"
    assert joined.read_bytes() == b"finished video"
    assert invalidated == []
    assert any("repair: saved clip_joined.mkv (110 s vs original 80 s)" in line for line in logs)


def test_failed_verification_keeps_original_and_deletes_download(tmp_path, monkeypatch):
    output_dir, original, logs, downloads, _ = run_repair(
        tmp_path, monkeypatch, stated=110, original_seconds=80, repaired_seconds=65)
    assert len(downloads) == 1
    assert original.read_bytes() == b"original live recording"
    assert not (output_dir / ".repair" / "video123.mkv").exists()
    assert any("repair: download verification failed" in line for line in logs)


def test_existing_joined_file_skips_repair(tmp_path, monkeypatch):
    output_dir = tmp_path / "recordings"
    output_dir.mkdir()
    original = output_dir / "clip.mkv"
    original.write_bytes(b"original live recording")
    joined = output_dir / "clip_joined.mkv"
    joined.write_bytes(b"already repaired")
    downloads = []
    monkeypatch.setattr(server, "_audio_length_seconds", lambda _path: 80)
    monkeypatch.setattr(server, "_finished_video_info", lambda *_args: (110, "was_live", None))
    monkeypatch.setattr(server, "_run_repair_ytdlp", lambda *args, **kwargs: downloads.append(args))
    server._finished_video_repair_worker("alpha", "video123", "clip", "", str(output_dir),
                                         "720p", str(original), initial_wait=0, max_tries=1)
    assert downloads == []
    assert original.read_bytes() == b"original live recording"
    assert joined.read_bytes() == b"already repaired"


def test_joined_recording_is_not_repaired_again(tmp_path, monkeypatch):
    output_dir = tmp_path / "recordings"
    output_dir.mkdir()
    original = output_dir / "clip_joined.mkv"
    original.write_bytes(b"already joined")
    downloads = []
    monkeypatch.setattr(server, "_run_repair_ytdlp", lambda *args, **kwargs: downloads.append(args))
    server._finished_video_repair_worker("alpha", "video123", "clip", "", str(output_dir),
                                         "720p", str(original), initial_wait=0, max_tries=1)
    assert downloads == []
    assert original.read_bytes() == b"already joined"


def test_private_video_stops_without_downloading(tmp_path, monkeypatch):
    _, _, logs, downloads, _ = run_repair(
        tmp_path, monkeypatch, stated=None, unavailable=True)
    assert downloads == []
    assert logs[-1] == "repair: video not available"
