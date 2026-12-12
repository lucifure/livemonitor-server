import os
import subprocess
import sys
from pathlib import Path


def test_upload_helpers_use_script_globals(tmp_path):
    root = Path(__file__).resolve().parents[1]
    server_path = root / "livemonitor_server.py"
    source = server_path.read_text()
    main_guard = '\nif __name__ == "__main__":\n    main()\n'
    assert source.endswith(main_guard)

    # Run the entry-point source as __main__, suppressing only server startup.
    source = source[:-len(main_guard)] + '''
if __name__ == "__main__":
    GLOBALS["youtube_upload_state_file"] = "/tmp/upload-state-test.json"
    GLOBALS["youtube_upload"] = {"enabled": True, "privacy": "unlisted"}
    import youtube_upload
    assert youtube_upload._state_path() == "/tmp/upload-state-test.json"
    assert youtube_upload._config() == {"enabled": True, "privacy": "unlisted"}
'''
    script_path = tmp_path / "livemonitor_server.py"
    script_path.write_text(source)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
