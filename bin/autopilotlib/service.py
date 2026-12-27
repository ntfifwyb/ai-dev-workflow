"""service: the systemd unit: enable, disable, and starting a run in the background."""
import os
import subprocess
import sys
import time
from pathlib import Path
from .common import CRASHED, SCRIPT, STATE, STATUS, UNIT, load_status, write_json
from .recovery import crashed, live_status, load_beat, running


def unit_path():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / f"{UNIT}.service"


def unit_text(python, script, path, log, env=()):
    """The systemd user unit that runs autopilot from boot (with lingering) and restarts it after
    a crash. A stop (autopilot stop, machine-guard) exits 0, so it stays stopped until
    `autopilot start` or the next boot. It waits for DNS first: sessions started before the
    network is up would fail and leave their repos stopped."""
    q = lambda v: '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return "\n".join([
        "[Unit]",
        "Description=autopilot: Claude Code sessions on the picked repos, and the job queue",
        "",
        "[Service]",
        "ExecStartPre=/bin/sh -c 'until getent hosts api.anthropic.com >/dev/null 2>&1; do sleep 5; done'",
        "TimeoutStartSec=infinity",
        f"ExecStart={q(python)} {q(script)} run",
        f"Environment={q('PATH=' + path)}",
        *(f"Environment={q(f'{k}={v}')}" for k, v in env),
        "NoNewPrivileges=yes",   # no sudo in its sessions and jobs: nobody is there to see it
        "Restart=on-failure",
        "RestartSec=60",
        f"StandardOutput=append:{log}",
        f"StandardError=append:{log}",
        "",
        "[Install]",
        "WantedBy=default.target",
        ""])


def enable():
    """Install and enable the unit, start it, and let it run without a login (lingering)."""
    STATE.mkdir(parents=True, exist_ok=True)
    u = unit_path()
    u.parent.mkdir(parents=True, exist_ok=True)
    u.write_text(unit_text(sys.executable, str(SCRIPT), os.environ.get("PATH", ""),
                           STATE / "background.log",
                           sorted((k, v) for k, v in os.environ.items()
                                  if k.startswith("AUTOPILOT_") and k != "AUTOPILOT_INHIBITED")))
    print(f"autopilot: wrote {u}")
    for cmd in (["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", f"{UNIT}.service"],
                ["loginctl", "enable-linger"]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"autopilot: {' '.join(cmd)} failed: {(r.stderr or r.stdout).strip()}")
    print("autopilot: enabled; it starts at boot, before any login")
    if why := start_background():
        print(f"autopilot: {why}")


def disable():
    """Disable and remove the unit; a run going goes on until `autopilot stop`."""
    u = unit_path()
    if not u.exists():
        print("autopilot: not enabled")
        return
    subprocess.run(["systemctl", "--user", "disable", f"{UNIT}.service"], capture_output=True)
    u.unlink()
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    print("autopilot: disabled; it no longer starts at boot"
          + ("; the run going goes on until `autopilot stop`" if running() else ""))


def start_background():
    """Start autopilot in the background: the enabled unit, or else a transient systemd user unit,
    so it outlives the shell and the screen; then wait (briefly) for its status. None, or why not."""
    if running():
        return "already running"
    STATE.mkdir(parents=True, exist_ok=True)
    if crashed(prev := load_status()):   # the run reads it to recover; the view waits for its own
        write_json(CRASHED, {**prev, "beat": load_beat(prev.get("pid"))})
    STATUS.unlink(missing_ok=True)   # the view waits for this run's own status
    if unit_path().exists():
        cmd = ["systemctl", "--user", "start", "--no-block", f"{UNIT}.service"]
    else:
        cmd = ["systemd-run", "--user", "--collect", "--quiet", "--unit", UNIT,
               "-p", f"StandardOutput=append:{STATE / 'background.log'}",
               "-p", f"StandardError=append:{STATE / 'background.log'}",
               "-p", "NoNewPrivileges=yes",   # as the unit
               "-p", "Restart=on-failure", "-p", "RestartSec=60",   # a crash restarts it, as the unit does
               "-E", f"PATH={os.environ.get('PATH', '')}", "-E", f"HOME={Path.home()}",
               *(f"-E{k}={v}" for k, v in os.environ.items() if k.startswith("AUTOPILOT_")),
               sys.executable, str(SCRIPT), "run"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return "could not start: " + (r.stderr.strip() or f"{cmd[0]} exited {r.returncode}")
    for _ in range(50):
        if live_status():
            break
        time.sleep(0.1)
    return None
