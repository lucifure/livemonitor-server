import http.server
import threading
import urllib.request

from tools import youtube_authorize


def _send_callback(server, state, code="fake-code"):
    thread = threading.Thread(target=server.handle_request)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/?state={state}&code={code}"
    with urllib.request.urlopen(url, timeout=2) as response:
        assert response.status == 200
    thread.join(timeout=2)
    assert not thread.is_alive()


def test_callback_saves_code_only_for_expected_state():
    callback_server = http.server.HTTPServer(("127.0.0.1", 0), youtube_authorize.Callback)
    callback_server.timeout = 2
    youtube_authorize.Callback.expected_state = "expected-state"
    youtube_authorize.Callback.code = None
    try:
        _send_callback(callback_server, "wrong-state")
        assert youtube_authorize.Callback.code is None

        _send_callback(callback_server, "expected-state")
        assert youtube_authorize.Callback.code == "fake-code"
    finally:
        callback_server.server_close()
