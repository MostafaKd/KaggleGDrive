"""Google sign-in through the ``gcloud`` CLI, which is preinstalled on Kaggle.

This is the same command Colab's own library runs. Users need no Google Cloud project and no
OAuth client: they open a link, approve and paste a code. The package cannot ship a client of
its own, because Google's API terms forbid embedding credentials in open source projects.

gcloud keeps the login on disk, so it gets a private temporary folder that is outside
``/kaggle/working`` (and so never part of the notebook's output). The folder is deleted when
the last mount is closed or the kernel exits.
"""

from __future__ import annotations

import atexit
import getpass
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from google.auth import credentials, exceptions

from .errors import AuthError

_LOGIN = ("auth", "login", "--enable-gdrive-access", "--no-launch-browser", "--quiet")
_URL = re.compile(r"https://accounts\.google\.com/\S+(?=\s)")
_TIMEOUT = 120

_current: GcloudCredentials | None = None


class GcloudCredentials(credentials.Credentials):
    """Access tokens from a private gcloud login."""

    def __init__(self, config_dir: str) -> None:
        super().__init__()
        self._config_dir = config_dir
        self._refresh_lock = threading.Lock()  # gcloud's token store dislikes parallel use.

    def refresh(self, _request: Any) -> None:
        # No expiry is set, so google-auth calls this once at the start and again whenever
        # Drive answers 401, which happens when the token has expired after about an hour.
        with self._refresh_lock:
            try:
                done = subprocess.run(
                    [_gcloud(), "auth", "print-access-token"],
                    env=_env(self._config_dir),
                    capture_output=True,
                    text=True,
                    timeout=_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                raise exceptions.TransportError("gcloud did not respond") from None
            if done.returncode or not done.stdout.strip():
                raise exceptions.RefreshError(_last_error(done.stderr))
            self.token = done.stdout.strip()

    def delete(self) -> None:
        shutil.rmtree(self._config_dir, ignore_errors=True)


def sign_in() -> GcloudCredentials:
    """Return this session's login, asking the user to sign in only if there is none."""
    global _current
    if _current is None:
        if os.environ.get("KAGGLE_KERNEL_RUN_TYPE", "").lower() == "batch":
            raise AuthError(
                "This is a 'Save & Run All' run, so nobody can approve the Google sign-in. "
                "Run the notebook interactively, or pass credentials=... to drive.mount()."
            )
        config_dir = tempfile.mkdtemp(prefix="kagglegdrive-")  # Readable by this user only.
        atexit.register(shutil.rmtree, config_dir, ignore_errors=True)
        try:
            _login(config_dir)
        except BaseException:
            shutil.rmtree(config_dir, ignore_errors=True)
            raise
        _current = GcloudCredentials(config_dir)
    return _current


def sign_out() -> None:
    """Delete this session's login. The next ``mount()`` asks the user to sign in."""
    global _current
    if _current is not None:
        _current.delete()
        _current = None


def _login(config_dir: str) -> None:
    log = Path(config_dir) / "login.log"
    with open(log, "w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [_gcloud(), *_LOGIN],
            env=_env(config_dir),
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            url = _wait_for_url(process, log)
            print("1. Open this link, choose your Google account and allow access:\n")
            print(f"{url}\n")
            print("   Google calls the app 'Google Cloud SDK'. That is Google's own tool.")
            print("2. Copy the code Google shows you and paste it here.", flush=True)
            # getpass keeps the code out of the saved notebook output.
            code = getpass.getpass("Code: ").strip()
            process.communicate(code + "\n", timeout=_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise AuthError("Google sign-in timed out. Run drive.mount() again.") from None
        finally:
            _finish(process)
    if process.returncode:
        raise AuthError(
            f"Google sign-in failed. Run drive.mount() again. ({_last_error(_read(log))})"
        )


def _finish(process: subprocess.Popen[str]) -> None:
    """Let an abandoned gcloud exit by itself, which it does when its input ends."""
    if process.poll() is None:
        if process.stdin:
            process.stdin.close()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _wait_for_url(process: subprocess.Popen[str], log: Path) -> str:
    deadline = time.monotonic() + _TIMEOUT
    while time.monotonic() < deadline:
        running = process.poll() is None
        found = _URL.search(_read(log))
        if found:
            return found[0]
        if not running:
            raise AuthError(f"gcloud could not start the sign-in: {_last_error(_read(log))}")
        time.sleep(0.2)
    raise AuthError("gcloud did not produce a sign-in link in time. Is Internet turned on?")


def _gcloud() -> str:
    path = shutil.which("gcloud")
    if not path:
        raise AuthError(
            "The gcloud command was not found. Kaggle includes it; elsewhere, install the "
            "Google Cloud CLI or pass credentials=... to drive.mount()."
        )
    return path


def _env(config_dir: str) -> dict[str, str]:
    return {**os.environ, "CLOUDSDK_CONFIG": config_dir}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _last_error(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR")]
    return (errors or lines or ["no details from gcloud"])[-1]
