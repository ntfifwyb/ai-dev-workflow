"""runner: the run: sessions one after another over the picked repos, the job queue between them."""
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from .common import (BEAT, CRASHED, HISTORY, SCRIPT, STATE, STATUS, STOP, Stop, WEEK, clock,
    duration, env_num, load_picked, load_status, money, read, save_picked, write_json, handoff,
    jobs)
from .pacing import THRESHOLD, WEEK_PACE, day_pace, limit_wait, pause_now
from .sessions import (CHALLENGE_MODEL, challenge, challenge_prompt, doing, outcome, parse_stream,
    session_model, signed_out, standing, status_word)
from .schedule import choose, job_order, night_ready, refs, work_key
from .recovery import (FSCK_SECONDS, HEARTBEAT, crashed, inhibited, leftover_worktrees, load_beat,
    recovery_prompt)
from .notify import (NOTIFY, alert, changes, default_tip, digest, email, merged_prs,
    message, notify_settings, render, summarize, summary_text, telegram, template)


EVENTS = 20        # recent events a run keeps in its status, for the screen


MAX_SESSIONS = int(env_num("AUTOPILOT_MAX_SESSIONS", 0))   # 0: no limit


SESSION_SECONDS = env_num("AUTOPILOT_SESSION_HOURS", 4) * 3600


POLL = env_num("AUTOPILOT_POLL", 2)   # seconds between looks at a running session


IDLE_POLL = env_num("AUTOPILOT_IDLE_POLL", 10)   # seconds between looks for work when there is none


# seconds between probes of the plan while waiting out the weekly window (0: none): a reset the
# owner makes early is seen without a restart
LIMIT_PROBE = env_num("AUTOPILOT_LIMIT_PROBE", 3600)


LOGIN_PROBE = env_num("AUTOPILOT_LOGIN_PROBE", 900)   # seconds between tries of a refused login


class Run:
    def __init__(self, once=False):
        self.once = once   # end when nothing is left to do now (tests, `autopilot run --once`)
        self.dir = STATE / "runs" / time.strftime("%Y-%m-%d-%H%M%S")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.limits = {}
        self.status = {"pid": os.getpid(), "started": time.time(), "ended": None, "limits": self.limits,
                       "pace": None, "idle": False,
                       "waiting_until": None, "waiting_why": None, "waiting_login": None, "stopping": None, "stopped": None,
                       "job": None, "jobs_pending": len(jobs.jobs("pending")), "jobs_done": [],
                       "waiting_build": None, "recovered": [], "events": [], "repos": []}
        self.broken = {}      # path: why its git fsck failed after a crash; no session runs there
        self.recovering = {}  # path: the worktrees a crash left, for its first session's prompt
        self.sync_picked()

    def recover(self, why, prev):
        """After a crash: git fsck each repo the crashed run was using (its picked repos, and the
        repo of the job it was running) before any session or job, and read the worktrees left
        there. A repo whose fsck fails gets no session this run; one with leftover worktrees has
        its first session told to look at them."""
        self.event(f"recovering: {why}")
        start = len(self.status["recovered"]) + 1   # this recovery's lines, after its why
        self.status["recovered"].append(why)
        repos = [r["path"] for r in prev.get("repos") or [] if r.get("picked", True)]
        if (job := prev.get("job")) and (found := jobs.find(job.get("id") or "")):
            repos.append(jobs.meta(found).get("repo") or "")
        repos += [p for p in load_picked()]
        for repo in dict.fromkeys(r for r in repos if r and Path(r).is_dir()):
            key = handoff.repo_key(repo) or repo
            try:
                r = subprocess.run(["git", "-C", repo, "fsck", "--no-progress"], capture_output=True,
                                   text=True, timeout=FSCK_SECONDS)
                bad = r.returncode != 0 and ((r.stderr or r.stdout).strip().splitlines() or [f"exit {r.returncode}"])
            except subprocess.TimeoutExpired:
                bad = [f"took over {FSCK_SECONDS // 60} minutes"]
            if bad:
                self.broken[repo] = f"stopped: git fsck failed after the crash ({bad[0][:120]}); fix it, then start again"
                line = f"{key}: git fsck failed: {bad[0][:120]}"
            else:
                wts = leftover_worktrees(subprocess.run(["git", "-C", repo, "worktree", "list", "--porcelain"],
                                                        capture_output=True, text=True).stdout)
                if wts:
                    self.recovering[repo] = wts
                line = f"{key}: git fsck ok" + (f"; {len(wts)} leftover worktree(s): "
                                                + ", ".join(Path(w).name + (f" ({n})" if n else "") for w, n in wts)
                                                if wts else "")
            self.log(f"recovering: {line}")
            self.status["recovered"].append(line)
        self.save()
        failed = [handoff.repo_key(r) or r for r in self.broken]
        full = f"restarted after a crash ({why})" + (f"; git fsck failed in {', '.join(failed)}" if failed else "")
        self.notify("alert", alert("restarted after a crash", full, self.status["recovered"][start:], self.dir))

    def sync_picked(self):
        """Take in the picked set: a record per picked repo, in run order, then the unpicked
        ones that had sessions. Returns the picked paths."""
        picked = load_picked()
        recs = {r["path"]: r for r in self.status["repos"]}
        for p in picked:
            recs.setdefault(p, {"key": handoff.repo_key(p), "path": p, "result": "queued", "next": None,
                                "sessions": []})
        for r in recs.values():
            r["picked"] = r["path"] in picked
        self.status["repos"] = [recs[p] for p in picked] + [r for r in recs.values()
                                                            if not r["picked"] and r["sessions"]]
        return picked

    def log(self, msg):
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
        print(line, flush=True)
        with open(self.dir / "run.log", "a") as f:
            f.write(line + "\n")

    def save(self):
        write_json(STATUS, self.status)

    def event(self, what):
        """Something the screen's recent list shows (and the log keeps): a merge, a job's end, a
        repo stopping, a wait for the plan limit."""
        self.log(what)
        self.status["events"] = (self.status["events"] + [[time.time(), what]])[-EVENTS:]
        self.save()

    def notify(self, kind, fields):
        """Tell the owner: an email ("digest" or "alert", from fields), then one Telegram line.
        The settings and wording are read from notify.env each time; a channel not set up is
        skipped, and a failure is logged, never fatal."""
        cfg, sent = notify_settings(read(NOTIFY)), []
        line, subject, body = message(cfg, kind, fields)
        if cfg.get("EMAIL_TO"):
            try:
                email(cfg, subject, body)
                sent.append("email")
                line = render(template(cfg, "TELEGRAM_EMAILED"), {"text": line})
            except (OSError, subprocess.SubprocessError) as e:
                self.log(f"notify: email failed: {e}")
        if cfg.get("TELEGRAM_BOT_TOKEN") and cfg.get("TELEGRAM_CHAT_ID"):
            try:
                telegram(cfg, line)
                sent.append("telegram")
            except (OSError, ValueError) as e:
                self.log(f"notify: telegram failed: {e}")
        if sent:
            self.log(f"notified ({', '.join(sent)}): " + line.replace("\n\n", " / "))

    def summary(self):
        text = summary_text(self.status, time.time())
        (self.dir / "summary.md").write_text(text)
        (STATE / "summary.md").write_text(text)
        return text

    def note_limits(self, limits):
        self.limits.update(limits)
        self.refresh_pace()

    def refresh_pace(self):
        """Today's pace: kept while today lasts (in week.json too, so a restart keeps it);
        a new day, or a new week, takes the last weekly figure seen as its base."""
        week, now = self.limits.get("seven_day") or {}, time.time()
        u, reset = week.get("utilization"), week.get("resetsAt") or 0
        if not WEEK_PACE or u is None or reset <= now:
            self.status["pace"] = None
            return
        today = lambda p: isinstance(p, dict) and p.get("resetsAt") == reset and (p.get("until") or 0) > now
        if today(self.status["pace"]):
            return
        try:
            saved = json.loads(WEEK.read_text())
        except (FileNotFoundError, ValueError):
            saved = None
        self.status["pace"] = saved if today(saved) else day_pace(u, reset, now)
        write_json(WEEK, self.status["pace"])

    def pending_stop(self):
        """What happens after the current session instead of the next one, or None."""
        if STOP.exists():
            return "stop (autopilot stop)"
        self.refresh_pace()
        w = limit_wait(self.limits, time.time(), self.status["pace"])
        if w and w[1]:
            return ("stop: " if self.once else f"wait until {clock(w[0])}: ") + w[1]
        return None

    def check_owner_stop(self):
        if STOP.exists():
            raise Stop("stopped (autopilot stop)", final=True)

    def run_jobs(self):
        """Every pending job, oldest first, those queued meanwhile included. Jobs cost no plan
        usage, so only the owner's stop or machine-guard ends this; a timing job waits for
        builds (a session's local-ci still checking its push) to end."""
        while True:
            pending = job_order([j for j in jobs.jobs("pending") if jobs.meta(j).get("repo") not in self.broken])
            self.status["jobs_pending"] = len(pending)
            if not pending:
                self.save()
                return
            self.check_owner_stop()
            self.guard()
            job = pending[0]
            if jobs.meta(job).get("timing") and (b := jobs.busy()):
                if self.status["waiting_build"] != b:
                    self.log(f"job {job.name}: a timing job; waiting for {b} to end")
                self.status["waiting_build"] = b
                self.save()
                time.sleep(POLL)
                continue
            self.status["waiting_build"] = None
            m = jobs.meta(job)
            self.status["job"] = {"id": job.name, "key": m["key"], "started": time.time()}
            self.save()
            try:
                state, line = jobs.run(job, self.log)
            except jobs.Refused as e:
                raise Stop(str(e), final=True)
            finally:
                self.status["job"] = None
            if state != "pending":
                self.event(f"{m['key']}: job {line}")
            else:
                self.log(f"job {line}")
            if state != "pending":
                self.status["jobs_done"].append(f"{m['key']}: {line}")
            self.save()

    def wait_for_limits(self):
        """Wait out a used-up plan window, running jobs meanwhile: the 5-hour one, or the weekly
        one until the week resets, or today's pace until the next day (a once run stops on those
        instead)."""
        if not self.limits and LIMIT_PROBE > 0:
            self.probe_limits()   # a fresh run near the limit doesn't spend a session to find out
        self.refresh_pace()
        w = limit_wait(self.limits, time.time(), self.status["pace"])
        if not w:
            return
        until, why = w
        if why and self.once:
            raise Stop(why)
        self.event(f"plan limit reached{': ' + why if why else ''}; waiting until {clock(until)}")
        self.status["waiting_until"], self.status["waiting_why"] = until, why or None
        self.save()
        probe = time.time() + LIMIT_PROBE
        while time.time() < until:
            self.run_jobs()   # jobs queued during the wait run too
            self.check_owner_stop()
            if why and LIMIT_PROBE > 0 and time.time() >= probe:
                probe = time.time() + LIMIT_PROBE
                if self.probe_limits() and not limit_wait(self.limits, time.time(), self.status["pace"]):
                    self.event("plan limit lifted early; going on")
                    break
            time.sleep(min(POLL, max(0, until - time.time())))
        self.status["waiting_until"] = self.status["waiting_why"] = None

    def wait_for_login(self, why):
        """Claude Code's login was refused: tell the owner once, with the error, then run jobs and
        try the login every LOGIN_PROBE seconds until it works (a once run stops instead). A
        token the unit reads from a file is only read again by a restart, hence the hint."""
        what = f"can't sign in to Claude: {why}"
        if self.once:
            raise Stop(what, urgent=True)
        self.event(what)
        self.notify("alert", alert("can't sign in to Claude", what, [
            f"Sign in on {os.uname().nodename}; sessions go on by themselves (checked every {duration(LOGIN_PROBE)}).",
            "If autopilot has its own token (CLAUDE_CODE_OAUTH_TOKEN), renew it with `claude setup-token` "
            "and restart autopilot."], self.dir))
        while True:
            self.status["waiting_login"] = why
            self.save()
            until = time.time() + LOGIN_PROBE
            while time.time() < until:
                self.run_jobs()
                self.check_owner_stop()
                time.sleep(min(POLL, max(0, until - time.time())))
            s = self.probe()
            if s and s["result"] and not s["result"].get("is_error"):
                break
        self.status["waiting_login"] = None
        self.event("signed in to Claude again; going on")

    def probe(self):
        """The smallest call (a one-word reply on haiku, no tools, no session kept), parsed as a
        session, or None when it couldn't run."""
        cmd = shlex.split(os.environ.get("AUTOPILOT_CLAUDE", "claude")) + [
            "-p", "Reply with OK.", "--model", "haiku", "--tools", "", "--max-turns", "1",
            "--no-session-persistence", "--output-format", "stream-json", "--verbose"]
        try:
            r = subprocess.run(cmd, cwd=STATE, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as e:
            self.log(f"probe failed: {e}")
            return None
        return parse_stream(r.stdout.splitlines())

    def probe_limits(self):
        """Ask the plan where its windows stand: True when it reported them."""
        limits = (self.probe() or {"limits": {}})["limits"]
        if not limits:
            self.log("limit probe: no plan figures in its reply")
            return False
        self.note_limits(limits)
        self.save()
        return True

    def guard(self):
        if not shutil.which("machine-guard"):
            return
        r = subprocess.run(["machine-guard", "check"], capture_output=True, text=True)
        if r.returncode != 0:
            raise Stop("machine-guard: " + (r.stdout + r.stderr).strip().replace("\n", "; "), final=True, urgent=True)

    def session(self, repo, resume, log_path, rec, model="", prompt="continue"):
        cmd = shlex.split(os.environ.get("AUTOPILOT_CLAUDE", "claude")) + [
            "-p", prompt, "--permission-mode", "auto", "--output-format", "stream-json", "--verbose"]
        if model:
            cmd += ["--model", model]
        if resume:
            cmd += ["--resume", resume]
        deadline, paused = time.time() + SESSION_SECONDS, False
        with open(log_path, "w") as out, open(log_path) as tail:
            p = subprocess.Popen(cmd, cwd=repo, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                 env={**os.environ, "CLAUDE_AUTOPILOT": "1"}, start_new_session=True)
            partial = ""
            try:
                while True:
                    try:
                        p.wait(timeout=POLL)
                    except subprocess.TimeoutExpired:
                        pass
                    *new, partial = (partial + tail.read()).split("\n")
                    self.note_limits(parse_stream(new)["limits"])
                    rec["doing"] = doing(new) or rec["doing"]
                    self.status["stopping"] = self.pending_stop()
                    self.save()
                    if p.poll() is not None:
                        break
                    if pause_now(self.limits, time.time()):
                        self.log(f"5-hour window at {round(self.limits['five_hour']['utilization'] * 100)}% "
                                 f"(threshold {round(THRESHOLD * 100)}%); pausing the session until it resets")
                        paused = True
                        break
                    if time.time() > deadline:
                        self.log(f"session ran over {SESSION_SECONDS / 3600:g}h; stopping it")
                        break
            finally:  # also on `autopilot stop --now`: never leave a session running unwatched
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGTERM)
                    p.wait()
        session = parse_stream(log_path.read_text().splitlines())
        self.note_limits(session["limits"])
        session["paused"] = paused
        return session

    def turn(self, rec, t):
        """One session in a repo. t: the repo's state between its turns (resume: a cut-off
        session's ID; before, refs: where its task started; still: sessions in a row that moved
        no git ref; checking, prompt: a stop being checked). Returns 'next', 'resume', or why the
        repo stops."""
        key, repo = rec["key"], rec["path"]
        path = handoff.ROOT / f"{key}.md"
        snap = lambda: (read(path), read(handoff.later_path(path)), read(handoff.night_path(path)))
        if not t["resume"]:   # a resumed session goes on with the same task: same starting point
            t["before"], t["refs"] = snap(), refs(repo)
            t["model"] = CHALLENGE_MODEL if t["checking"] else session_model(t["before"][0])
            if why := standing(t["before"], night_ready(path)):
                return why
        if MAX_SESSIONS and len(rec["sessions"]) >= MAX_SESSIONS:
            return f"stopped after {MAX_SESSIONS} sessions (AUTOPILOT_MAX_SESSIONS)"
        self.wait_for_limits()
        self.check_owner_stop()
        if repo not in self.sync_picked():   # unpicked during the wait
            return "unpicked"
        self.guard()
        n, model, resume = len(rec["sessions"]) + 1, t["model"], t["resume"]
        s_rec = {"n": n, "started": time.time(), "ended": None, "cost": None, "result": None, "doing": None}
        rec["sessions"].append(s_rec)
        self.save()
        self.log(f"{key}: session {n}" + (f" on {model}" if model else "")
                 + (f" (resuming {resume})" if resume else ""))
        tip = default_tip(refs(repo))
        if "base" not in rec:   # where the run's changes in this repo start, for the digest
            rec["base"] = tip or handoff.git(repo, "rev-parse", "--verify", "-q", "HEAD").strip() or None
        s = self.session(repo, resume, self.dir / f"{key.replace('/', '-')}-{n}.jsonl", s_rec, model,
                         t["prompt"])
        now_refs = refs(repo)
        moved, after = now_refs != t["refs"], snap()
        t["login"] = signed_out(s)
        result = "login" if t["login"] else outcome(t["before"], after, s, moved, t["still"], night_ready(path))
        if result == "next":
            t["still"] = 0 if moved else t["still"] + 1
            t["checking"], t["prompt"] = False, "continue"
        elif result not in ("resume", "login") and (tasks := challenge(t["before"], after, moved)):
            if not t["checking"]:
                self.log(f"{key}: session {n} did nothing ({result}), but {len(tasks)} later task(s) "
                         f"carry no [needs …] tag; sending them to {CHALLENGE_MODEL or 'the default model'}")
                t["checking"], t["prompt"] = True, challenge_prompt(tasks)
                result = "next"
            else:
                result = (f"stopped: two sessions did nothing, though {len(tasks)} later task(s) carry "
                          f"no [needs …] tag (first: {tasks[0][2:100]})")
        s_rec.update(ended=time.time(), cost=(s["result"] or {}).get("total_cost_usd"), result=result, doing=None)
        rec["said"] = ((s["result"] or {}).get("result") or "").strip()[-4000:]   # for the digest email
        new_tip = default_tip(now_refs)   # the default branch moved: the session merged (and pulled)
        s_rec["merged"] = (merged_prs(handoff.git(repo, "log", "--format=%s", f"{tip}..{new_tip}").splitlines())
                           if tip and new_tip and tip != new_tip else [])
        for pr in s_rec["merged"]:
            self.event(f"{key}: merged PR #{pr}")
        if result == "resume":
            self.event(f"{key}: session {n} " + ("paused at the 5-hour threshold" if s["paused"]
                                                 else "cut off by the plan limit"))
        with open(HISTORY, "a") as f:
            f.write(json.dumps({"key": key, "started": s_rec["started"], "ended": s_rec["ended"],
                                "cost": s_rec["cost"], "merged": s_rec["merged"]}) + "\n")
        self.save()
        self.log(f"{key}: session {n} ended after {duration(s_rec['ended'] - s_rec['started'])}: {result}"
                 + (f" ({money(s_rec['cost'])} at list price)" if s_rec["cost"] else ""))
        if t["login"]:   # not this repo's doing: tell the owner, wait, and take the same task again
            self.wait_for_login(t["login"])
        for line in handoff.file_problems(path):   # what the session wrote that no reader sees as meant
            self.log(f"{key}: malformed {line}")
        t["resume"] = ((s["session_id"] or "") if result == "resume"
                       else resume if result == "login" else None)   # a refused resume is still to do
        return result

    def finish(self, rec):
        rec["next"] = next((l[5:].strip() for l in (read(handoff.ROOT / f"{rec['key']}.md") or "").splitlines()
                            if l.startswith("Goal:")), None)
        self.save()
        self.summary()

    def serve(self):
        """Pending jobs, then one session in the picked repo whose turn it is (choose), again and
        again. A repo that stopped waits until its handoff, later or night tasks change, or it is
        picked again. With nothing to do, wait for work (a once run ends instead). Ends only on
        a Stop: the owner's or machine-guard's (a once run: a plan limit too)."""
        stuck = {}   # path: its work key when it last stopped
        turns = {}   # path: its state between turns (Run.turn)
        last = {}    # path: the number of its last turn, for round-robin
        try:
            self.serve_turns(stuck, turns, last)
        except Stop:   # a repo stopped in or between its turns
            for rec in self.status["repos"]:
                if rec["sessions"] and rec["result"] in (None, "queued"):
                    rec["result"] = "interrupted"
                    self.finish(rec)
            raise

    def serve_turns(self, stuck, turns, last):
        while True:
            self.check_owner_stop()
            self.run_jobs()
            picked = self.sync_picked()
            for rec in self.status["repos"]:
                if rec["path"] in self.broken:
                    rec["result"] = self.broken[rec["path"]]
            picked = [p for p in picked if p not in self.broken]
            stuck = {p: k for p, k in stuck.items() if p in picked}   # picking again retries
            turns = {p: t for p, t in turns.items() if p in picked}   # and starts afresh
            keys = {p: work_key(p) for p in picked}
            path, lines = choose(picked, keys, stuck, last, {p for p, t in turns.items() if t["resume"]})
            for rec in self.status["repos"]:
                if lines.get(rec["path"]):
                    rec["result"] = lines[rec["path"]]
                elif not rec["picked"] and rec["result"] in (None, "queued"):   # between its turns
                    rec["result"] = "unpicked"
            if path is None:
                if self.once:
                    return
                if not self.status["idle"]:
                    self.log("nothing to do; waiting for work")
                self.status["idle"] = True
                self.save()
                time.sleep(IDLE_POLL)
                continue
            self.status["idle"] = False
            rec = next(r for r in self.status["repos"] if r["path"] == path)
            rec["result"] = None
            last[path] = max(last.values(), default=0) + 1
            t = turns.setdefault(path, {"resume": None, "still": 0, "checking": False, "prompt": "continue",
                                        "login": ""})
            if wts := self.recovering.pop(path, None):
                t["prompt"] = recovery_prompt(wts)
            self.save()
            try:
                result = self.turn(rec, t)
            except Stop:
                for s in rec["sessions"]:
                    if s["ended"] is None:
                        s.update(ended=time.time(), result="stopped", doing=None)
                raise
            finally:
                self.finish(rec)
            if result in ("next", "resume", "login"):
                continue   # its line stays empty until choose gives it one
            rec["result"] = result
            self.event(f"{rec['key']}: {result}")
            self.finish(rec)
            if result != "unpicked":   # the owner's own doing needs no message
                short = "done" if result == "done: nothing left" else result
                summary, changed = summarize(rec["key"], short, changes(path, rec.get("base")), rec.get("said"))
                self.notify("digest", digest(rec, short, status_word(result), time.time(), summary,
                                             changed, self.dir))
            turns.pop(path)
            if result != "unpicked":
                stuck[path] = work_key(path)


def run(once=False):
    if argv := inhibited([sys.executable, str(SCRIPT), "run", *(["--once"] if once else [])],
                         os.environ):
        os.execv(argv[0], argv)
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("autopilot: already running")
    STOP.unlink(missing_ok=True)
    prev = load_status()   # a crashed run's status: here after a restart, aside after `start`
    if not crashed(prev):
        try:
            prev = json.loads(CRASHED.read_text())
        except (FileNotFoundError, ValueError):
            prev = None
    why = prev and crashed({**prev, "beat": prev.get("beat") or load_beat(prev.get("pid"))})

    def beat_forever():
        while True:
            try:
                write_json(BEAT, {"pid": os.getpid(), "beat": time.time()})
            except OSError:
                pass
            time.sleep(HEARTBEAT)
    threading.Thread(target=beat_forever, daemon=True).start()

    def stop_now(*_):
        raise Stop("stopped (autopilot stop --now)", final=True)
    signal.signal(signal.SIGTERM, stop_now)

    r = Run(once)
    r.save()
    if why:
        r.recover(why, prev)
    CRASHED.unlink(missing_ok=True)
    picked = [rec["path"] for rec in r.status["repos"]]
    r.log(f"autopilot{' (once)' if once else ''}: {len(picked)} repo(s) picked"
          + (": " + ", ".join(picked) if picked else "") + f"; {r.status['jobs_pending']} pending job(s)")
    try:
        try:
            r.serve()
        except Stop as e:
            r.status["stopped"] = str(e)
            r.log(f"run stopped: {e}")
            if e.urgent:
                r.notify("alert", alert("run stopped", f"run stopped: {e}", log_dir=r.dir))
            if not e.final:
                try:   # a once run stopped on the plan limit: jobs left cost none
                    r.run_jobs()
                except Stop as e2:
                    r.log(f"run stopped: {e2}")
        r.summary()
    finally:
        r.status.update(ended=time.time(), stopping=None, waiting_until=None, waiting_login=None, idle=False)
        r.save()
        STOP.unlink(missing_ok=True)
        save_picked([])   # each run starts from the owner's own picks
    print(r.summary(), end="")
