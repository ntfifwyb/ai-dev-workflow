"""common: the state files, settings and small helpers every part of autopilot shares; bin/handoff
and bin/jobs.py loaded once, so every part sees the same module."""
import importlib.util
import json
import os
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent
SCRIPT = BIN / "autopilot"   # what the unit and a background run start
_loader = SourceFileLoader("handoff", str(BIN / "handoff"))
handoff = importlib.util.module_from_spec(importlib.util.spec_from_loader("handoff", _loader))
_loader.exec_module(handoff)
_jloader = SourceFileLoader("jobs", str(BIN / "jobs.py"))
jobs = importlib.util.module_from_spec(importlib.util.spec_from_loader("jobs", _jloader))
_jloader.exec_module(jobs)


STATE = Path(os.environ.get("AUTOPILOT_DIR") or Path.home() / ".cache" / "autopilot")


ORGS = Path(os.environ.get("AUTOPILOT_ORGS") or Path.home() / "organizations")


STATUS = STATE / "status.json"   # the current or last run, read by the view


STOP = STATE / "stop"            # asks the run to stop after the current session


PICKED = STATE / "picked.json"   # the picked repos, in run order


WEEK = STATE / "week.json"       # the day's pace: {resetsAt, until, base, allowed}


BEAT = STATE / "heartbeat.json"  # {pid, beat}: rewritten every HEARTBEAT seconds while a run is alive


CRASHED = STATE / "crashed.json"  # a crashed run's status, kept aside by `start` for the next run


HISTORY = STATE / "history.jsonl"   # one line per finished session, every run: the screen's totals for today


DAY = 86400


UNIT = os.environ.get("AUTOPILOT_UNIT", "autopilot")   # another name only for tests


def env_num(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


class Stop(Exception):
    """Ends the whole run, not just one repo. final: nothing more runs, not even pending jobs
    (the owner's stop, machine-guard); otherwise (a plan limit) the jobs still run, as they
    cost no plan usage."""

    def __init__(self, msg, final=False, urgent=False):
        super().__init__(msg)
        self.final = final
        self.urgent = urgent   # the owner hears at once (machine-guard): it won't clear on its own


def duration(seconds):
    s = max(0, int(seconds))
    h, m = divmod(s // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s % 60:02d}s" if m else f"{s}s"


def money(cost):
    return f"${cost:.2f}" if cost else ""


def plural(n, word):
    return f"{n} {word}{'s' * (n != 1)}"


def clock(epoch):
    return time.strftime("%a %H:%M", time.localtime(epoch))


def read(path):
    try:
        return path.read_text()
    except FileNotFoundError:
        return None


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def load_status():
    try:
        return json.loads(STATUS.read_text())
    except (FileNotFoundError, ValueError):
        return None


def load_picked():
    """The picked repos' paths, in run order: the screen and `pick`/`unpick` write them, the run
    reads them before each session. Cleared when a run ends, so each run starts from new picks."""
    try:
        data = json.loads(PICKED.read_text())
    except (FileNotFoundError, ValueError):
        return []
    return [p for p in data if isinstance(p, str)] if isinstance(data, list) else []


def save_picked(paths):
    STATE.mkdir(parents=True, exist_ok=True)
    write_json(PICKED, list(dict.fromkeys(paths)))
