"""Scratch only: build this commit's server image, start it with Compose, connect to a stand-in."""

import http.cookiejar
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
DOCKER = REPO / "deploy/docker"
BASE = "http://localhost:8000"
NONCE = "nonce-" + "n" * 20
CODE = "code-" + "c" * 38
FAKE = f'''
import json, time, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
WS = {{"schema_version": 1, "workspace_id": "0", "company_id": "company-a", "company_name": "Example Co", "connected_at": "2026-12-01T00:00:00Z"}}
class H(BaseHTTPRequestHandler):
    def answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        self.answer(200, WS)
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        if self.path.endswith("/complete"):
            assert "{NONCE}" in self.path
            return self.answer(201, {{"schema_version": 1, "instance_id": "instance-1", "credential_id": "credential-1", "credential": "zni_" + "a1B-" * 10 + "c3D", "workspace": WS}})
        soon = datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=9)
        self.answer(201, {{"nonce": "{NONCE}", "console_url": "https://console.example.com/connect/neutral?enrollment={NONCE}", "expires_at": soon.strftime("%Y-%m-%dT%H:%M:%SZ")}})
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", 9999), H).serve_forever()
'''


def compose(*args, timeout=3000):
    ran = subprocess.run(["docker", "compose", *args], cwd=DOCKER, env={n: os.environ[n] for n in ("PATH", "HOME")}, capture_output=True, text=True, timeout=timeout)
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-6000:]
    return ran.stdout


def healthy():
    for _ in range(90):
        try:
            if urllib.request.urlopen(BASE + "/health", timeout=3).status == 200:
                return
        except OSError:
            time.sleep(2)
    raise AssertionError(compose("logs", "zof-neutral")[-6000:])


def sign_in(web):
    web.open(urllib.request.Request(BASE + "/auth/login", data=json.dumps({"username": "root", "password": "example-password-1"}).encode(), headers={"Origin": BASE, "Content-Type": "application/json"}))


def test_server_image():
    (DOCKER / ".env").write_text(
        "POSTGRES_PASSWORD=example\nZOF_NEUTRAL_IMAGE=neutral-server-check\nZOF_NEUTRAL_IMAGE_TAG=t\n"
        f"ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_PASSWORD=example-password-1\nZOF_NEUTRAL_ACCOUNTS_BASE_URL={BASE}\n"
    )
    (DOCKER / "zof.env").write_text(
        "ZOF_CONSOLE_ORIGIN=https://console.example.com\nZOF_CONTROL_PLANE_URL=http://127.0.0.1:9999\n"
        "ZOF_NEUTRAL_CREDENTIAL_CIPHER=local\n"
    )
    try:
        compose("build", "zof-neutral")
        compose("up", "-d", "--no-build")
        healthy()
        web = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        sign_in(web)
        status = json.load(web.open(BASE + "/v1/zof/status"))
        assert (status["state"], status["reason"]) == ("not_connected", "instance_not_connected"), status
        compose("exec", "-d", "zof-neutral", "python", "-c", FAKE)
        time.sleep(3)
        ask = urllib.request.Request(BASE + "/v1/zof/connect", data=b"{}", headers={"Origin": BASE, "Content-Type": "application/json"})
        try:
            started = json.load(web.open(ask))
        except urllib.error.HTTPError as error:
            raise AssertionError(f"{error.code} {error.read()!r}") from None
        assert NONCE in started["console_url"]
        done = web.open(f"{BASE}/v1/zof/connect/callback?code={CODE}&state_hint={NONCE}")
        assert done.url.endswith("zof_connect=connected"), done.url
        log = compose("logs", "--no-color", "zof-neutral")
        print(log[-5000:])
        assert "/v1/zof/connect/callback" in log
        assert CODE not in log and NONCE not in log
        assert "a1B-" * 10 not in log
        key = compose("exec", "-T", "zof-neutral", "sha256sum", "/data/credential-key")
        compose("up", "-d", "--no-build", "--force-recreate", "zof-neutral")
        healthy()
        assert compose("exec", "-T", "zof-neutral", "sha256sum", "/data/credential-key") == key
        # A restart ends browser sign-ins by design.
        sign_in(web)
        compose("exec", "-d", "zof-neutral", "python", "-c", FAKE)
        time.sleep(3)
        status = json.load(web.open(BASE + "/v1/zof/status"))
        assert status["state"] == "connected", status
        assert "can't be read" not in compose("logs", "--no-color", "zof-neutral")
        print("GATE server image connected, restarted, still connected")
    except urllib.error.HTTPError as error:
        raise AssertionError(f"{error.url} {error.code} {error.read()!r} " + compose("logs", "--no-color", "zof-neutral")[-5000:]) from None
    finally:
        compose("down", "-v")
