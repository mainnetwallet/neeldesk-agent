"""install-service: a systemd unit on Linux, a Task Scheduler task on Windows."""
from __future__ import annotations

import getpass
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"


def venv_python() -> Path:
    exe = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return exe if exe.exists() else Path(sys.executable)


def render_unit() -> str:
    text = (DEPLOY / "neeldesk.service").read_text()
    return text.replace("@USER@", getpass.getuser()).replace("@ROOT@", str(ROOT)).replace("@PYTHON@", str(venv_python()))


def render_task() -> str:
    text = (DEPLOY / "neeldesk-task.xml").read_text(encoding="utf-8")
    user = os.environ.get("USERDOMAIN", "") + "\\" + getpass.getuser() if os.environ.get("USERDOMAIN") else getpass.getuser()
    esc = lambda v: v.replace("&", "&amp;").replace("<", "&lt;")  # noqa: E731
    return (text.replace("@USERID@", esc(user)).replace("@ROOT@", esc(str(ROOT)))
            .replace("@PYTHON@", esc(str(venv_python()))))


def install(print_only: bool = False, uninstall: bool = False, user_unit: bool = False) -> int:
    system = platform.system()
    if system == "Windows":
        if print_only:
            print(render_task())
            return 0
        if uninstall:
            return subprocess.call(["schtasks", "/Delete", "/TN", "NEELDESK", "/F"])
        with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-16") as f:
            f.write(render_task())
            path = f.name
        code = subprocess.call(["schtasks", "/Create", "/TN", "NEELDESK", "/XML", path, "/F"])
        os.unlink(path)
        if code:
            print("Could not create the task. Open PowerShell as Administrator and run this command again.")
        else:
            print("Task NEELDESK created: it starts at boot. Start it now with: schtasks /Run /TN NEELDESK")
        return code
    unit = render_unit()
    if print_only:
        print(unit)
        return 0
    if user_unit:
        target = Path.home() / ".config/systemd/user/neeldesk.service"
        ctl = ["systemctl", "--user"]
    else:
        target = Path("/etc/systemd/system/neeldesk.service")
        ctl = ["systemctl"]
    if uninstall:
        subprocess.call(ctl + ["disable", "--now", "neeldesk"])
        target.unlink(missing_ok=True)
        return subprocess.call(ctl + ["daemon-reload"])
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(unit)
    except PermissionError:
        print(f"Cannot write {target}. Re-run with sudo, or use --user for a per-user service.")
        return 1
    subprocess.call(ctl + ["daemon-reload"])
    print(f"Installed {target}.\nStart it and enable it at boot with: {' '.join(ctl)} enable --now neeldesk")
    if user_unit:
        print("For a per-user service to start at boot without a login: sudo loginctl enable-linger " + getpass.getuser())
    return 0
