"""Runs the app as a child and restarts it after a crash, backing off exponentially."""
from __future__ import annotations

import subprocess
import sys
import time
import urllib.request

from ..config import ROOT, Settings
from ..runtime import EXIT_CONFIG, EXIT_OK, EXIT_REFUSED

BACKOFF_START, BACKOFF_MAX, HEALTHY_AFTER_S, ALERT_AFTER = 2, 300, 600, 3


def next_backoff(current: float, ran_s: float) -> float:
    """Doubles on every quick failure; resets after a long healthy run."""
    return BACKOFF_START if ran_s >= HEALTHY_AFTER_S else min(current * 2, BACKOFF_MAX)


def alert(s: Settings, text: str) -> None:
    """Best effort, no third-party imports: the app itself may be what is broken."""
    if not (s.telegram_bot_token and s.chat_ids):
        return
    for chat in s.chat_ids:
        try:
            body = f"chat_id={chat}&text={urllib.request.quote(text)}".encode()
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{s.telegram_bot_token}/sendMessage", data=body), timeout=10).read()
        except Exception:
            pass


def supervise(s: Settings, python: str | None = None, command: list[str] | None = None, sleep=time.sleep,
              clock=time.monotonic) -> int:
    command = command or [python or sys.executable, "-m", "neeldesk", "run"]
    backoff, crashes = BACKOFF_START / 2, 0
    while True:
        started = clock()
        try:
            proc = subprocess.Popen(command, cwd=ROOT)
            code = proc.wait()
        except KeyboardInterrupt:
            try:
                code = proc.wait(timeout=90)  # the child got the same Ctrl+C and is stopping itself
            except Exception:
                proc.kill()
                code = 1
            return EXIT_OK if code in (0, None) else code
        if code in (EXIT_OK, EXIT_REFUSED, EXIT_CONFIG):
            return code
        ran = clock() - started
        crashes = 1 if ran >= HEALTHY_AFTER_S else crashes + 1
        backoff = next_backoff(backoff, ran)
        print(f"NEELDESK exited with code {code} after {ran:.0f}s; restarting in {backoff:.0f}s", file=sys.stderr, flush=True)
        if crashes == ALERT_AFTER:
            alert(s, f"CRITICAL: NEELDESK is crash-looping (exit code {code}). Open positions keep their exchange stops. "
                     "Check the logs.")
        sleep(backoff)
