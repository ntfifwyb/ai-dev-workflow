"""recovery: crash recovery: the heartbeat, the run's lock, a crashed run's status and leftover
worktrees."""
import fcntl
import json
import shutil
from pathlib import Path
from .common import BEAT, STATE, clock, duration, env_num, load_status


HEARTBEAT = env_num("AUTOPILOT_HEARTBEAT", 15)   # seconds between heartbeats


STALE_AFTER = 4 * HEARTBEAT   # a heartbeat older than this: the run is hung or frozen


FSCK_SECONDS = 1800   # a git fsck after a crash taking longer counts as failed


def crashed(prev):
    """Why the last run ended without stopping (killed, the machine restarted), or None. A run
    that stops for any reason sets 'ended' in its status; prev: that status."""
    if not prev or prev.get("ended"):
        return None
    beat = prev.get("beat") or prev.get("started")
    return (f"the run started {clock(prev['started'])} ended without stopping"
            + (f" (last heartbeat {clock(beat)})" if beat else ""))


def beat_state(beat, now):
    """'alive', or how long the heartbeat has been silent: a run that is hung or frozen."""
    if beat is None:
        return None
    return "alive" if now - beat <= STALE_AFTER else f"stale: no heartbeat for {duration(now - beat)}"


def leftover_worktrees(porcelain):
    """The worktrees other than the main one, from `git worktree list --porcelain`: [(path,
    note)], note naming a prunable (its folder gone) or locked one."""
    out = []
    for block in porcelain.strip().split("\n\n")[1:]:
        f = dict(l.partition(" ")[::2] for l in block.splitlines())
        if "worktree" in f:
            note = ("prunable" if "prunable" in f else "locked" if "locked" in f else "")
            out.append((f["worktree"], note))
    return out


def recovery_prompt(worktrees):
    """The prompt of a repo's first session after a crash, naming what the crash left there."""
    return ("continue\n\nAutopilot restarted after a crash (git fsck passed). The last run left these "
            "worktrees in this repo:\n" + "\n".join(f"- {p}" + (f" ({n})" if n else "") for p, n in worktrees)
            + "\nBefore your task, look at each: finish work it holds, or remove it once its branch is "
            "merged or pushed.")


def held(lock):
    """Another process holds this lock file (a run of autopilot)."""
    if not lock.exists():
        return False
    with open(lock, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False


def running():
    """A run holds the lock (foreground or background)."""
    return held(STATE / "lock")


def load_beat(pid):
    """The last heartbeat of the run with this pid, or None."""
    try:
        b = json.loads(BEAT.read_text())
    except (FileNotFoundError, ValueError):
        return None
    return b.get("beat") if isinstance(b, dict) and b.get("pid") == pid else None


def last_stop(last):
    """Why the last run (its status) ended, for the screen when none is running: its stop, or
    that it crashed."""
    if not last:
        return None
    if why := crashed({**last, "beat": load_beat(last.get("pid"))}):
        return f"crashed: {why}; the next start checks its repos (git fsck, leftover worktrees)"
    return last.get("stopped")


def live_status():
    """The running run's status, or None when no run is going or it predates status.json."""
    st = load_status()
    if st and running() and not st.get("ended") and Path(f"/proc/{st.get('pid')}").exists():
        return st
    return None


def inhibited(argv, env):
    """argv under systemd-inhibit, so the PC doesn't suspend (idle, or the lid closed) during the
    run; None when already under it or there is none."""
    inhibit = shutil.which("systemd-inhibit")
    if not inhibit or env.get("AUTOPILOT_INHIBITED") == "1":
        return None
    return [inhibit, "--what=sleep:idle:handle-lid-switch", "--who=autopilot",
            "--why=autopilot run going", "env", "AUTOPILOT_INHIBITED=1", *argv]
