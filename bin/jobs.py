"""jobs: autopilot's job queue, shared by bin/autopilot (which runs it) and bin/handoff (which
tells sessions about results). Not a command: `autopilot add|jobs|rm|results` are its CLI.

A job is a bash script queued by a session (`autopilot add`) for work that must not share the
machine with anything else: measurements, long builds, VM runs. An autopilot run executes every
pending job, oldest first, before its next session and while it waits for the plan limit, each
under `machine-guard run`. A --timing job (a measurement) also waits for no build (cargo, rustc,
local-ci) outside it, and is redone if one starts during it; the third such try fails it.

Files: <AUTOPILOT_DIR>/jobs (~/.cache/autopilot/jobs): pending/, done/, failed/, one folder per
job (ID is DAY-NNN-NAME) with job.sh, job.json and run-N.log. The job sees AUTOPILOT_JOB (its
ID) and AUTOPILOT_OUT (its folder, for result files); a line in $AUTOPILOT_OUT/note joins
its result line (local-ci notes a flaky pass there).
"""
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

BIN = Path(__file__).resolve().parent
STATE = Path(os.environ.get("AUTOPILOT_DIR") or Path.home() / ".cache" / "autopilot") / "jobs"
STATES = ("pending", "done", "failed")
REFUSED = 75        # machine-guard refused or stopped the job
MAX_TRIES = 3       # runs a build disturbed before a timing job fails
BUILDS = ("cargo", "rustc", "local-ci")
POLL = 2            # seconds between looks at a running job


class Refused(Exception):
    """machine-guard refused or stopped a job: the run must stop."""


# ---- the queue ----

def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "job"


def jobs(state):
    d = STATE / state
    return sorted(p for p in d.iterdir() if (p / "job.json").exists()) if d.is_dir() else []


def meta(job):
    return json.loads((job / "job.json").read_text())


def save_meta(job, m):
    (job / "job.json").write_text(json.dumps(m, indent=1) + "\n")


def find(job_id):
    for s in STATES:
        if (STATE / s / job_id / "job.json").exists():
            return STATE / s / job_id
    return None


def repo_of(path):
    r = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True)
    return Path(r.stdout.strip()) if r.returncode == 0 else Path(path).resolve()


def repo_key(repo):
    try:
        return str(repo.relative_to(Path.home() / "organizations"))
    except ValueError:
        return str(repo)


def add(script, name=None, repo=None, timing=False):
    text = sys.stdin.read() if script == "-" else Path(script).read_text()
    if not text.strip():
        sys.exit("autopilot: the script is empty")
    repo = repo_of(repo or os.getcwd())
    name = slug(name or ("stdin" if script == "-" else Path(script).stem))
    day = time.strftime("%Y-%m-%d")
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "lock-add", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        taken = [int(p.name[11:14]) for s in STATES for p in jobs(s) if p.name.startswith(day + "-")]
        job_id = f"{day}-{max(taken, default=0) + 1:03d}-{name}"
        job = STATE / "pending" / job_id
        job.mkdir(parents=True)
    (job / "job.sh").write_text(text)
    save_meta(job, {"repo": str(repo), "key": repo_key(repo), "timing": timing,
                    "added": time.strftime("%Y-%m-%d %H:%M:%S"), "tries": 0})
    return job_id


def finished_at(job, m):
    """When a done or failed job finished, as an epoch (job.json's mtime for older jobs)."""
    try:
        return time.mktime(time.strptime(m["finished"], "%Y-%m-%d %H:%M:%S"))
    except (KeyError, ValueError):
        return (job / "job.json").stat().st_mtime


def same_repo(m, repo):
    return repo is None or Path(m["repo"]).resolve() == Path(repo).resolve()


def finished_jobs(repo=None, since=0.0):
    """[(job, meta, finished epoch)] done or failed after `since`, for `repo` (None: any), newest first."""
    out = []
    for s in ("done", "failed"):
        for j in jobs(s):
            m = meta(j)
            if same_repo(m, repo) and (t := finished_at(j, m)) > since:
                out.append((j, m, t))
    return sorted(out, key=lambda r: r[2], reverse=True)


def pending_jobs(repo=None):
    return [j for j in jobs("pending") if same_repo(meta(j), repo)]


def result_line(job, m, t):
    logs = sorted(job.glob("run-*.log"), key=lambda p: p.stat().st_mtime)
    return (f"{job.name} ({job.parent.name}, {m.get('result', '?')}, finished "
            f"{time.strftime('%a %H:%M', time.localtime(t))}): results in {job}"
            + (f", log {logs[-1].name}" if logs else ""))


def repo_note(repo, since):
    """What the handoff hook tells a session in `repo` about its jobs ('' if nothing)."""
    done, waiting = finished_jobs(repo, since), pending_jobs(repo)
    if not done and not waiting:
        return ""
    lines = []
    if done:
        lines.append("Autopilot jobs for this repo finished since the handoff was saved; "
                     "read their results before going on:")
        lines += [f"- {result_line(*r)}" for r in done]
    if waiting:
        lines.append(f"{len(waiting)} autopilot job(s) for this repo still pending (they run before "
                     "autopilot's next session): " + ", ".join(j.name for j in waiting) + ".")
    return "\n".join(lines)


def describe(job):
    m = meta(job)
    bits = ["timing"] if m.get("timing") else []
    if m.get("tries"):
        bits.append(f"{m['tries']} disturbed")
    if m.get("result"):
        bits.append(m["result"])
    return f"{job.name}" + (f"  ({', '.join(bits)})" if bits else "")


def list_jobs(show_all):
    states = STATES if show_all else ("pending",)
    rows = [(j.name[:10], meta(j)["key"], s, j) for s in states for j in jobs(s)]
    if not rows:
        print("autopilot: no pending jobs" if not show_all else "autopilot: no jobs")
    for day in sorted({r[0] for r in rows}):
        print(day)
        for key in sorted({r[1] for r in rows if r[0] == day}):
            print(f"  {key}")
            for _, _, s, j in sorted((r for r in rows if r[0] == day and r[1] == key), key=lambda r: r[3].name):
                print(f"    {describe(j)}" + ("" if s == "pending" else f"  [{s}]"))


# ---- running ----

def descendants(root):
    """PIDs under root, from /proc."""
    children = {}
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                ppid = int((p / "stat").read_text().rsplit(")", 1)[1].split()[1])
            except (OSError, IndexError, ValueError):
                continue
            children.setdefault(ppid, []).append(int(p.name))
    out, todo = set(), [root]
    while todo:
        for c in children.get(todo.pop(), []):
            if c not in out:
                out.add(c)
                todo.append(c)
    return out


def busy(own=None):
    """A build running that isn't part of the job `own` (a PID): its name, or ''."""
    mine = descendants(own) if own else set()
    r = subprocess.run(["pgrep", "-x", "-l", "|".join(BUILDS)], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        pid, _, name = line.partition(" ")
        if int(pid) not in mine:
            return name
    return ""


def after_disturbed(tries):
    """Where a timing job goes after its tries-th run disturbed by a build."""
    return "failed" if tries >= MAX_TRIES else "pending"


def kill(p):
    try:
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=20)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()


def finish(job, m, state):
    m["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_meta(job, m)
    (STATE / state).mkdir(exist_ok=True)
    dest = STATE / state / job.name
    job.rename(dest)
    return dest


def run(job, log):
    """Run one pending job to its end, in its repo, under machine-guard: (state, line), state
    'done', 'failed' or 'pending' (a build disturbed a timing job; it runs again). Raises
    Refused when machine-guard refused it. Any exception while it runs (the run stopped at
    once) kills it and leaves it pending, its log kept as run-N.stopped.log."""
    m = meta(job)
    n = m.get("tries", 0) + 1
    log_path = job / f"run-{n}.log"
    repo = m["repo"] if Path(m["repo"]).is_dir() else str(Path.home())
    log(f"job {job.name}: start in {repo}")
    start = time.time()
    why = ""
    with open(log_path, "w") as out:
        out.write(f"# {job.name} started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        out.flush()
        cmd = [sys.executable, str(BIN / "machine-guard"), "run", "--label", f"autopilot job {job.name}",
               "--", "bash", str(job / "job.sh")]
        p = subprocess.Popen(cmd, cwd=repo, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                             env={**os.environ, "AUTOPILOT_JOB": job.name, "AUTOPILOT_OUT": str(job)},
                             start_new_session=True)
        try:
            while p.poll() is None:
                time.sleep(POLL)
                if m.get("timing") and (b := busy(p.pid)):
                    why = f"a build ran during it ({b})"
                    kill(p)
        except BaseException:
            kill(p)
            out.write(f"# stopped {time.strftime('%Y-%m-%d %H:%M:%S')}: run stopped; back to pending\n")
            out.close()
            log_path.rename(job / f"run-{n}.stopped.log")
            raise
        code = p.wait()
        took = time.time() - start
        out.write(f"# finished {time.strftime('%Y-%m-%d %H:%M:%S')}, exit {code}, {took:.0f} s"
                  + (f", disturbed: {why}" if why else "") + "\n")
    if why:
        m["tries"] = n
        log_path.rename(job / f"run-{n}.disturbed.log")
        if after_disturbed(n) == "failed":
            m["result"] = f"disturbed {n} times"
            finish(job, m, "failed")
            return "failed", f"{job.name}: failed, disturbed {n} times ({why})"
        save_meta(job, m)
        return "pending", f"{job.name}: disturbed ({why}), back to pending"
    if code == REFUSED:
        raise Refused(f"machine-guard refused or stopped {job.name}: see {log_path}")
    # A job's note (local-ci's "flaky: ...") joins its result, so summaries show it.
    note = (job / "note").read_text().strip() if (job / "note").is_file() else ""
    m["result"] = f"exit {code}, {took:.0f} s" + (f", {note}" if note else "")
    state = "done" if code == 0 else "failed"
    finish(job, m, state)
    return state, f"{job.name}: {state}, {m['result']}"
