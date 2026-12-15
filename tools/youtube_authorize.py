#!/usr/bin/env python3
"""Create a refresh token for optional LiveMonitor YouTube uploads."""
import getpass
import http.server
import json
import os
import secrets
import socket
import time
import urllib.parse

import requests

AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]


class Callback(http.server.BaseHTTPRequestHandler):
    code = None
    expected_state = None

    def do_GET(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if query.get("state", [None])[0] == self.expected_state:
            Callback.code = query.get("code", [None])[0]
        body = b"You can close this page and return to LiveMonitor setup."
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def main():
    client_id = input("Google OAuth client ID: ").strip()
    client_secret = getpass.getpass("Google OAuth client secret (hidden): ")
    state = secrets.token_urlsafe(24)
    server = http.server.HTTPServer(("127.0.0.1", 0), Callback)
    server.timeout = 5
    Callback.expected_state = state
    port = server.server_port
    redirect = f"http://127.0.0.1:{port}"
    params = {"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
              "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state}
    auth_url = AUTH + "?" + urllib.parse.urlencode(params)
    print("Open this Google sign-in URL in a browser:")
    print(auth_url)
    print("Waiting up to 3 minutes for the sign-in redirect...")
    deadline = time.monotonic() + 180
    while not Callback.code and time.monotonic() < deadline:
        server.handle_request()
    code = Callback.code
    if not code:
        pasted = input("No redirect arrived. Paste the full address-bar URL here: ").strip()
        query = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query)
        if query.get("state", [None])[0] != state:
            raise SystemExit("That URL did not match this sign-in request.")
        code = query.get("code", [None])[0]
    server.server_close()
    if not code:
        raise SystemExit("No authorization code was received.")
    response = requests.post(TOKEN, data={"code": code, "client_id": client_id,
                              "client_secret": client_secret, "redirect_uri": redirect,
                              "grant_type": "authorization_code"}, timeout=120)
    response.raise_for_status()
    token_data = response.json()
    refresh_token = token_data.get("refresh_token")
    if not refresh_token:
        raise SystemExit("Google did not return a refresh token. Run the authorization again.")
    destination = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "youtube_credentials.json")
    if os.path.exists(destination):
        backup = destination + ".bak-" + time.strftime("%Y%m%d-%H%M%S")
        if os.path.exists(backup):
            raise SystemExit("A credentials backup already exists for this timestamp; refusing to overwrite it.")
        import shutil
        shutil.copy2(destination, backup)
        print("Existing credentials backed up to " + os.path.basename(backup) + ".")
    granted_scopes = token_data.get("scope", "").split()
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"client_id": client_id, "client_secret": client_secret,
                   "refresh_token": refresh_token, "scopes": granted_scopes}, stream, indent=2)
        stream.write("\n")
    os.chmod(destination, 0o600)
    with open(destination, encoding="utf-8") as stream:
        saved_credentials = json.load(stream)
    print("Credentials saved with file permissions 600.")
    print("Granted scopes:")
    for scope in saved_credentials["scopes"]:
        print(scope)
    print("Copy youtube_credentials.json to the VM project folder, run chmod 600 there, then enable youtube_upload in config.json.")


if __name__ == "__main__":
    main()
