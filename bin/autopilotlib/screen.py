"""screen: the live screen: what it shows (pure renderers), the picker, and the view loop."""
import json
import os
import select
import shutil
import sys
import termios
import time
import tty
from pathlib import Path
from .common import (DAY, HISTORY, STATE, STOP, clock, duration, load_picked, load_status, money,
    plural, read, save_picked, handoff, jobs)
from .schedule import candidates, job_order, repo_state, repo_task
from .recovery import beat_state, last_stop, live_status, load_beat, running
from .notify import said, summary_text, totals
from .service import start_background


SHOWN = 6          # sessions listed per repo in the view; earlier ones share a line


FINISHED_SHOWN = 3  # finished jobs listed on the screen


GOAL_SHOWN = 50     # characters of a repo's goal on the screen, so its PR or branch still fits


EXTRA_EVERY = 5     # seconds between the screen's reads of tasks, jobs, totals and the machine


def midnight(now):
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def today_totals(history, finished, now):
    """Today's work, every run of it: sessions, their cost, the PRs they merged (history: the
    finished sessions' records), and the jobs that finished (finished: (state, finished epoch))."""
    since = midnight(now)
    ss = [h for h in history if (h.get("ended") or 0) >= since]
    js = [state for state, t in finished if t >= since]
    return {"sessions": len(ss), "cost": sum(h.get("cost") or 0 for h in ss),
            "merged": sum(len(h.get("merged") or []) for h in ss), "jobs": len(js),
            "failed": sum(s == "failed" for s in js)}


def today_line(t):
    return "  ".join(x for x in (
        "today", plural(t["sessions"], "session"), money(t["cost"]),
        plural(t["merged"], "PR") + " merged" if t["merged"] else "",
        plural(t["jobs"], "job") + (f" ({t['failed']} failed)" if t["failed"] else "") if t["jobs"] else "") if x)


def gib(n):
    return f"{n / 2**30:.1f}G" if n < 100 * 2**30 else f"{n / 2**30:.0f}G"


def machine_line(m):
    """disk free on /, memory used of total, the 1-minute load, the CPU's temperature: each
    left out when it couldn't be read."""
    bits = ["machine"]
    if m.get("disk_free") is not None:
        bits.append(f"disk {gib(m['disk_free'])} free")
    if m.get("mem_total"):
        bits.append(f"mem {gib(m['mem_used'])}/{gib(m['mem_total'])}")
    if m.get("load") is not None:
        bits.append(f"load {m['load']:.2f}" + (f"/{m['cpus']}" if m.get("cpus") else ""))
    if m.get("temp") is not None:
        bits.append(f"cpu {m['temp']:.0f}°C")
    return "  ".join(bits) if len(bits) > 1 else None


def plan_line(limits, pace, now):
    """The plan windows' use and when each resets: 5h 29% (resets 14:30)  week 47%, pace 52% (resets Mon 09:00)."""
    bits = []
    for name, label in (("five_hour", "5h"), ("seven_day", "week")):
        w = (limits or {}).get(name) or {}
        if w.get("utilization") is None:
            continue
        b = f"{label} {round(w['utilization'] * 100)}%"
        if name == "seven_day" and pace:
            b += f", pace {round(pace['allowed'] * 100)}%"
        if (r := w.get("resetsAt")) and r > now:
            b += f" (resets {time.strftime('%H:%M', time.localtime(r)) if r - now < DAY else clock(r)})"
        bits.append(b)
    return "plan  " + "  ".join(bits) if bits else None


def task_line(t):
    """A repo's task under its name: the handoff's goal, later tasks, its open PR or branch."""
    if not t:
        return None
    goal = t.get("goal") or ""
    bits = [goal if len(goal) <= GOAL_SHOWN else goal[:GOAL_SHOWN - 1].rstrip() + "…"] if goal else []
    if t.get("later"):
        bits.append(f"+{t['later']} later")
    if t.get("pr"):
        bits.append(f"PR {t['pr']}")
    elif t.get("branch") and t["branch"] not in ("main", "master"):
        bits.append(f"on {t['branch']}")
    return "  task: " + "  ·  ".join(bits) if bits else None


def jobs_lines(pending, extra):
    """The job queue: how many pending and which, then the last finished ones."""
    out = []
    listed = extra.get("pending") or []
    if pending or listed:
        out.append(f"{plural(max(pending, len(listed)), 'job')} pending")
        out += [f"  {jid}  {key}" for jid, key in listed]
    if fin := extra.get("finished"):
        out.append("jobs finished")
        out += [f"  {jid}  {key}  {state}, {result}" for jid, key, state, result in fin]
    return out


def events_lines(events):
    """The run's recent events, newest first."""
    return ["recent"] + [f"  {time.strftime('%H:%M', time.localtime(t))}  {what}"
                         for t, what in reversed(events)] if events else []


def fit(head, tail, foot, width, height):
    """The screen: head always, tail's lines while they fit the terminal's height, then foot."""
    if height:
        tail = tail[:max(0, height - len(head) - len(foot))]
    return [l[:max(20, width - 1)] for l in head + tail + foot]


def render(st, now, width=80, stop_asked=False, beat=None, extra=None, height=None):
    """The view's screen, as lines no wider than the terminal (and, given height, no more of them
    than fit: the job list and recent events go first). beat: the run's last heartbeat; extra:
    what the view reads beside the status (screen_extra)."""
    extra = extra or {}
    ended = st.get("ended")
    _, total = totals([s for r in st["repos"] for s in r["sessions"]], now)
    head = ["autopilot", f"finished after {duration(ended - st['started'])}" if ended
            else f"running {duration(now - st['started'])}"]
    if not ended and (b := beat_state(beat, now)):
        head.append(b)
    if total:
        head.append(money(total))
    out = ["  ".join(head)]
    if p := plan_line(st.get("limits"), st.get("pace"), now):
        out.append(p)
    if t := extra.get("today"):
        out.append(today_line(t))
    if m := extra.get("machine"):
        if line := machine_line(m):
            out.append(line)
    if not ended:
        if job := st.get("job"):
            out.append(f"job {job['id']}  {job['key']}  {duration(now - job['started'])}")
        if st.get("waiting_build"):
            out.append(f"waiting for a build to end ({st['waiting_build']}): the next job is a timing job")
        if st.get("waiting_until"):
            out.append(f"waiting for the plan limit until {clock(st['waiting_until'])}"
                       + (f": {st['waiting_why']}" if st.get("waiting_why") else ""))
        if st.get("waiting_login"):
            out.append(f"can't sign in to Claude: {st['waiting_login']}")
        if stop_asked:
            out.append("after this session: stop (autopilot stop)")
        elif st.get("stopping"):
            out.append(f"after this session: {st['stopping']}")
        if st.get("idle"):
            out.append("waiting for work: a picked repo's handoff or tasks, or a job")
    elif st.get("stopped"):
        out.append(f"stopped: {st['stopped']}")
    if st.get("recovered"):
        out += [f"recovered: {l}" for l in st["recovered"]]
    out.append("")
    tasks = extra.get("tasks") or {}
    for rec in st["repos"]:
        ss = rec["sessions"]
        task = task_line(tasks.get(rec["key"])) if rec.get("picked", True) else None
        if rec["result"] is not None:   # not being worked on: one line
            t, cost = totals(ss, now)
            out.append("  ".join(x for x in (rec["key"], plural(len(ss), "session") if ss else "", duration(t) if ss else "",
                                             money(cost), rec["result"],
                                             "" if rec.get("picked", True) else "(unpicked)") if x))
            out += [task] if task else []
            continue
        if not ss:
            out.append(f"{rec['key']}  queued")
            out += [task] if task else []
            continue
        out.append(rec["key"])
        out += [task] if task else []
        if len(ss) > SHOWN:
            t, cost = totals(ss[:-SHOWN], now)
            out.append(f"  +{len(ss) - SHOWN} earlier  {duration(t)}  {money(cost)}".rstrip())
        for s in ss[-SHOWN:]:
            what = said(s["result"]) if s["ended"] else (s.get("doing") or "starting")
            out.append(f"  {s['n']:>2}  {duration((s['ended'] or now) - s['started']):<7} {money(s.get('cost')):<6} {what}")
    tail = []
    for part in (jobs_lines(0 if ended else st.get("jobs_pending") or 0, {} if ended else extra),
                 events_lines(st.get("events") or [])):
        tail += [""] + part if part else []
    return fit(out, tail, ["", "a pick  q leave" if not ended else "q quit"], width, height)


def idle_lines(states, width=80, pending=0, stopped=None, extra=None, height=None):
    """The screen when autopilot isn't running: the picked repos and their state, the jobs a run
    would take (every pending one, picked or not), and why the last run stopped."""
    extra = extra or {}
    out = ["autopilot  not running"] + ([f"stopped: {stopped}"] if stopped else [])
    if t := extra.get("today"):
        out.append(today_line(t))
    if (m := extra.get("machine")) and (line := machine_line(m)):
        out.append(line)
    out.append("")
    tasks = extra.get("tasks") or {}
    for key, state in states:
        out.append(f"{key}  {state}")
        out += [t] if (t := task_line(tasks.get(key))) else []
    if not states:
        out.append("no repos picked (a to pick)")
    tail = [""] + j if (j := jobs_lines(pending, extra)) else []
    return fit(out, tail, ["", "a pick  s start  q quit" if states or pending else "a pick  q quit"], width, height)


def picker_lines(cands, picked, cursor, width=80, height=24):
    """The pick list: every candidate (key, path, state), its place in the run if picked, and the
    cursor; scrolled to keep the cursor on screen."""
    head = [f"pick repos for the run  {len(picked)} picked", ""]
    foot = ["", "up/down or j/k move  space pick  enter done"]
    if not cands:
        rows = ["no repo has a handoff or later tasks"]
    else:
        rows = []
        for i, (key, path, state) in enumerate(cands):
            mark = f"[{picked.index(path) + 1}]" if path in picked else "[ ]"
            rows.append(f"{'>' if i == cursor else ' '} {mark:>4} {key}  {state}")
        room = max(1, height - len(head) - len(foot) - 1)
        top = min(max(0, cursor - room // 2), max(0, len(rows) - room))
        rows = rows[top:top + room]
    return [l[:max(20, width - 1)] for l in head + rows + foot]


def pick_key(key, cands, picked, cursor):
    """One key in the pick list: (picked, cursor, done)."""
    n = len(cands)
    if key in (b"\x1b[A", b"k") and n:
        cursor = (cursor - 1) % n
    elif key in (b"\x1b[B", b"j") and n:
        cursor = (cursor + 1) % n
    elif key == b" " and n:
        path = cands[cursor][1]
        picked = [p for p in picked if p != path] if path in picked else picked + [path]
    elif key in (b"\n", b"\r", b"\x1b", b"a", b"q"):
        return picked, cursor, True
    return picked, cursor, False


def machine_health():
    """{disk_free, mem_used, mem_total, load, cpus, temp}: what can be read of this machine now."""
    m = {}
    try:
        m["disk_free"] = shutil.disk_usage("/").free
    except OSError:
        pass
    try:
        info = dict(l.split(":", 1) for l in Path("/proc/meminfo").read_text().splitlines() if ":" in l)
        kb = lambda k: int(info[k].split()[0]) * 1024
        m["mem_total"], m["mem_used"] = kb("MemTotal"), kb("MemTotal") - kb("MemAvailable")
    except (OSError, KeyError, ValueError):
        pass
    try:
        m["load"], m["cpus"] = os.getloadavg()[0], os.cpu_count()
    except OSError:
        pass
    zones = {}
    for z in Path("/sys/class/thermal").glob("thermal_zone*"):
        try:
            zones[(z / "type").read_text().strip()] = int((z / "temp").read_text()) / 1000
        except (OSError, ValueError):
            pass
    for name in ("x86_pkg_temp", "TCPU", "k10temp", "cpu_thermal", "acpitz"):
        if name in zones:
            m["temp"] = zones[name]
            break
    return m


def load_history():
    """The finished sessions' records, every run's (HISTORY), the last few thousand."""
    out = []
    for l in (read(HISTORY) or "").splitlines()[-5000:]:
        try:
            out.append(json.loads(l))
        except ValueError:
            pass
    return out


def screen_extra(picked):
    """What the screen shows beside the run's status: each picked repo's task, the job queue,
    today's totals, the machine's health."""
    finished = jobs.finished_jobs()
    return {"tasks": dict(repo_task(p) for p in picked),
            "pending": [(j.name, jobs.meta(j).get("key", "?")) for j in job_order(jobs.jobs("pending"))],
            "finished": [(j.name, m.get("key", "?"), j.parent.name, m.get("result", "?"))
                         for j, m, _ in finished[:FINISHED_SHOWN]],
            "today": today_totals(load_history(), [(j.parent.name, t) for j, _, t in finished], time.time()),
            "machine": machine_health()}


def view():
    """The screen, redrawn every second: the run live, or the picked repos when it isn't running
    (s starts it). a picks and unpicks repos at any time; the run takes the change before its
    next session. Leaving prints the summary of a run seen here."""
    st = live_status()
    if st is None and running():
        log = (read(STATE / "background.log") or "").splitlines()[-3:]
        print("autopilot: a run started by an older autopilot is going; it has no live view."
              " Its last lines:\n" + "\n".join(log))
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        if st:
            print("\n".join(render(st, time.time(), shutil.get_terminal_size().columns, STOP.exists(),
                                   load_beat(st["pid"]), screen_extra(load_picked()))))
        else:
            text = read(STATE / "summary.md")
            why = last_stop(load_status())
            print((text + "\n" if text else "") + "autopilot: not running (autopilot start)"
                  + (f"\n{why}" if why and why.startswith("crashed") else ""))
        return
    seen = st is not None   # a run was going or started here: its summary follows on leaving
    problem = None          # why s could not start a run
    cands, cursor = None, 0   # cands: the pick list while it is open
    extra, extra_at = None, 0   # screen_extra, read again every EXTRA_EVERY seconds
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    sys.stdout.write("\033[?1049h\033[?25l")   # own screen, no cursor
    try:
        while True:
            width = shutil.get_terminal_size().columns
            live = live_status()
            seen = seen or live is not None
            picked = load_picked()
            height = shutil.get_terminal_size().lines
            if cands is None and (extra is None or time.time() - extra_at >= EXTRA_EVERY):
                extra, extra_at = screen_extra(picked), time.time()
            if cands is not None:
                lines = picker_lines(cands, picked, cursor, width, shutil.get_terminal_size().lines)
            elif live:
                lines = render(live, time.time(), width, STOP.exists(), load_beat(live["pid"]), extra, height)
            else:
                last = load_status()
                lines = idle_lines([(handoff.repo_key(r), repo_state(r)) for r in picked], width,
                                   len(jobs.jobs("pending")), last_stop(last), extra, height - bool(problem))
                if problem:
                    lines[1:1] = [problem[:max(20, width - 1)]]
            sys.stdout.write("\033[H" + "".join(l + "\033[K\n" for l in lines) + "\033[J")
            sys.stdout.flush()
            key = os.read(fd, 8) if select.select([fd], [], [], 1)[0] else b""
            key = key if key.startswith(b"\x1b") else key[:1].lower()
            if cands is not None:
                new, cursor, done = pick_key(key, cands, picked, cursor)
                if new != picked:
                    save_picked(new)
                if done:
                    cands = None
                extra = None   # the picks changed: read their tasks now
            elif key == b"a":
                cands, cursor, problem = candidates(picked), 0, None
            elif key == b"q":
                break
            elif key == b"s" and not live and not running():
                problem = start_background()
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\033[?25h\033[?1049l")
        sys.stdout.flush()
    if seen and (st := load_status()):
        print(summary_text(st, time.time()), end="")
