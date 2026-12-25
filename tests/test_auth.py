"""Runs the real login code against a stand-in ``gcloud`` program."""

import os
import stat
import sys
from pathlib import Path

import pytest
from google_auth_httplib2 import AuthorizedHttp

from kagglegdrive import _auth as auth
from kagglegdrive._api import DriveClient
from kagglegdrive.errors import AuthError, NetworkError

URL = "https://accounts.google.com/o/oauth2/auth?response_type=code&client_id=x"

FAKE_GCLOUD = f"""
import os, pathlib, sys
config = pathlib.Path(os.environ["CLOUDSDK_CONFIG"])
if sys.argv[1:3] == ["auth", "login"]:
    assert "--enable-gdrive-access" in sys.argv
    if os.environ.get("FAKE_OFFLINE"):
        sys.exit("ERROR: gcloud crashed")
    print("Go to the following link in your browser:\\n\\n    {URL}\\n", flush=True)
    if sys.stdin.readline().strip() != "good-code":
        sys.exit("ERROR: (gcloud.auth.login) invalid_grant")
    (config / "login").write_text("0")
elif sys.argv[1:] == ["auth", "print-access-token"]:
    if not (config / "login").exists():
        sys.exit("ERROR: You do not currently have an active account selected.")
    count = int((config / "login").read_text()) + 1
    (config / "login").write_text(str(count))
    print(f"token-{{count}}")
"""


@pytest.fixture(autouse=True)
def gcloud(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    script = folder / "fake.py"
    script.write_text(FAKE_GCLOUD)
    if os.name == "nt":
        (folder / "gcloud.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = folder / "gcloud"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(folder))
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    return temp


def answer(monkeypatch, *codes):
    replies = list(codes)
    monkeypatch.setattr("getpass.getpass", lambda _prompt: replies.pop(0))


def test_sign_in_once_per_session(monkeypatch, gcloud, capsys):
    answer(monkeypatch, " good-code ")
    login = auth.sign_in()
    assert auth.sign_in() is login  # A second prompt would fail: there is only one reply.
    output = capsys.readouterr().out
    assert URL in output
    login.refresh(None)
    assert login.token == "token-1"
    assert "token-1" not in capsys.readouterr().out
    auth.sign_out()
    assert list(gcloud.iterdir()) == []


def test_wrong_code(monkeypatch, gcloud):
    answer(monkeypatch, "bad", "good-code")
    with pytest.raises(AuthError, match="invalid_grant"):
        auth.sign_in()
    assert list(gcloud.iterdir()) == []
    assert auth.sign_in()


def test_interrupting_the_prompt_cleans_up(monkeypatch, gcloud):
    def interrupt(_prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr("getpass.getpass", interrupt)
    with pytest.raises(KeyboardInterrupt):
        auth.sign_in()
    assert auth._current is None
    assert list(gcloud.iterdir()) == []


def test_gcloud_failing_to_start(monkeypatch):
    monkeypatch.setenv("FAKE_OFFLINE", "1")
    with pytest.raises(AuthError, match="gcloud crashed"):
        auth.sign_in()


def test_missing_gcloud(monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(AuthError, match="not found"):
        auth.sign_in()


def test_batch_runs_fail_fast(monkeypatch):
    monkeypatch.setenv("KAGGLE_KERNEL_RUN_TYPE", "Batch")
    with pytest.raises(AuthError, match="Save & Run All"):
        auth.sign_in()


def test_expired_token_is_renewed_mid_session(monkeypatch, server):
    answer(monkeypatch, "good-code")
    login = auth.sign_in()
    client = DriveClient(http_factory=lambda: AuthorizedHttp(login, http=server))
    client.start_page_token()
    server.failures.append(("GET", "/changes/startPageToken", 401, "authError"))
    client.start_page_token()
    assert login.token == "token-2"


def test_lost_login_is_reported(monkeypatch, server):
    answer(monkeypatch, "good-code")
    login = auth.sign_in()
    (Path(login._config_dir) / "login").unlink()
    client = DriveClient(http_factory=lambda: AuthorizedHttp(login, http=server))
    with pytest.raises(AuthError, match="active account"):
        client.start_page_token()


def test_hanging_gcloud_is_a_network_error(monkeypatch, server):
    def hang(*args, **kwargs):
        raise auth.subprocess.TimeoutExpired("gcloud", 1)

    monkeypatch.setattr(auth.subprocess, "run", hang)
    login = auth.GcloudCredentials("unused")
    client = DriveClient(http_factory=lambda: AuthorizedHttp(login, http=server))
    with pytest.raises(NetworkError):
        client.start_page_token()
