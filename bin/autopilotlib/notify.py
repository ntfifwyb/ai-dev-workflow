"""notify: telling the owner: the run's summary, the digest email (with its one-sentence summary
call), Telegram."""
import json
import os
import re
import shlex
import subprocess
import time
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from .common import STATE, duration, money, handoff, jobs
from .schedule import refs


NOTIFY = Path(os.environ.get("AUTOPILOT_NOTIFY")   # how to reach the owner: Telegram, email
              or Path.home() / ".config" / "autopilot" / "notify.env")


NOTIFY_SECONDS = 30   # a Telegram or msmtp call taking longer counts as failed


SUMMARY_MODEL = os.environ.get("AUTOPILOT_SUMMARY_MODEL", "haiku").strip()


SUMMARY_SECONDS = 120   # the digest's summary call taking longer: the plain git version instead


def totals(sessions, now):
    return (sum((s["ended"] or now) - s["started"] for s in sessions),
            sum(s.get("cost") or 0 for s in sessions))


def said(result):
    return {"next": "next", "resume": "cut off by the plan limit; resuming",
            "login": "can't sign in to Claude; will retry"}.get(result, result)


def summary_text(st, now):
    """The run's summary, from its status: one line per repo it reached."""
    lines = []
    for rec in st["repos"]:
        ss = rec["sessions"]
        if rec["result"] is None and not ss:
            continue
        t, cost = totals(ss, now)
        line = f"{rec['key']}: {len(ss)} session(s)" + (f", {duration(t)}" if ss else "")
        line += (f", {money(cost)}" if cost else "") + f", {rec['result'] or 'running'}"
        lines.append(line + (f". Next: {rec['next']}" if rec.get("next") else ""))
    end = time.strftime("%H:%M", time.localtime(st["ended"])) if st.get("ended") else "now (still running)"
    done = st.get("jobs_done") or []
    return (f"# Autopilot run {time.strftime('%Y-%m-%d %H:%M', time.localtime(st['started']))} to {end}\n\n"
            + "".join(f"- {l}\n" for l in lines)
            + (f"\nJobs ({jobs.STATE}):\n" + "".join(f"- {l}\n" for l in done) if done else "")
            + (f"\nRun stopped: {st['stopped']}\n" if st.get("stopped") else ""))


def notify_settings(text):
    """notify.env's KEY=value lines; blank lines, # comments and quotes around a value ignored."""
    out = {}
    for l in (text or "").splitlines():
        k, sep, v = l.strip().partition("=")
        if sep and k.strip() and not k.startswith("#"):
            out[k.strip()] = v.strip().strip("'\"")
    return out


TEMPLATES = {   # the wording; each one can be set in notify.env (\n for a new line)
    "EMAIL_SUBJECT": "{repo}: {reason}",
    "EMAIL_BODY": "{sessions}\n\nWhat changed: {changed}\n\nIn short: {summary}\n\nLogs: {logs}",
    "TELEGRAM_TEXT": "{repo}: {status}",
    "ALERT_SUBJECT": "{what}",
    "ALERT_BODY": "{what}\n\n{details}\n\nLogs: {logs}",
    "ALERT_TELEGRAM": "{event}",
    "TELEGRAM_EMAILED": "{text}\n\ndigest in email",
}


def render(template, fields):
    """A template filled in: {name} is the field (an unknown name stays as written, so a typo
    shows); a line whose fields are all empty is left out, and blank lines don't pile up."""
    keep = []
    for line in template.replace("\\n", "\n").split("\n"):
        names = [n for n in re.findall(r"\{(\w+)\}", line) if n in fields]
        if names and not any(str(fields[n]) for n in names):
            continue
        keep.append(re.sub(r"\{(\w+)\}", lambda m: str(fields.get(m.group(1), m.group(0))), line))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(keep)).strip("\n")


def template(cfg, key):
    """notify.env's wording for key, or today's (TEMPLATES) when it isn't set there."""
    return cfg[key] if key in cfg else TEMPLATES[key]


def message(cfg, kind, fields):
    """(Telegram line, email subject, email body) for a "digest" or an "alert", from the
    fields and notify.env's templates (TEMPLATES where one isn't set)."""
    t = lambda k: render(template(cfg, k), fields)
    line, subject, body = ((t("TELEGRAM_TEXT"), t("EMAIL_SUBJECT"), t("EMAIL_BODY")) if kind == "digest"
                           else (t("ALERT_TELEGRAM"), t("ALERT_SUBJECT"), t("ALERT_BODY")))
    return line, " ".join(subject.split())[:200], body + "\n"


def digest(rec, reason, status, now, summary, changed, log_dir=None):
    """The fields of the message about a repo leaving the run. rec: its record in the status;
    reason: why it stopped; status: the word for it (done, blocked, ...); summary: one sentence
    on the whole run there; changed: a paragraph on what changed (both from summarize)."""
    ss = rec["sessions"]
    t, cost = totals(ss, now)
    sessions = (f"{len(ss)} session" + ("" if len(ss) == 1 else "s") + (f", {duration(t)}" if ss else "")
                + (f", {money(cost)}" if cost else ""))
    return {"repo": rec["key"], "reason": reason, "status": status, "sessions": sessions,
            "changed": changed, "summary": summary, "logs": log_dir or ""}


def changes(repo, base):
    """What the run changed in a repo since base (the default branch's commit before its first
    session): {commits: subjects, oldest first; files: name-status lines; stat: the shortstat}.
    The end is the default branch's commit now (origin's, else the local HEAD)."""
    end = default_tip(refs(repo)) or handoff.git(repo, "rev-parse", "HEAD").strip()
    if not end or end == base:
        return {"commits": [], "files": [], "stat": ""}
    span = f"{base}..{end}" if base else end
    rng = [base, end] if base else ["4b825dc642cb6eb9a060e54bf8d69288fbee4904", end]   # the empty tree
    return {"commits": handoff.git(repo, "log", "--reverse", "--format=%s", span).splitlines(),
            "files": handoff.git(repo, "diff", "--name-status", *rng).splitlines(),
            "stat": handoff.git(repo, "diff", "--shortstat", *rng).strip()}


def plain_changes(ch):
    """The paragraph on what changed, from git alone (when the summary call fails)."""
    if not ch["commits"]:
        return "Nothing reached the default branch."
    kinds = {"A": 0, "D": 0, "M": 0}
    for l in ch["files"]:
        k = l[:1] if l[:1] in kinds else "M"
        kinds[k] += 1
    files = ", ".join(f"{n} file(s) {w}" for n, w in ((kinds["A"], "added"), (kinds["D"], "deleted"),
                                                       (kinds["M"], "changed")) if n)
    return (f"{len(ch['commits'])} commit(s): " + "; ".join(ch["commits"][:10])
            + (f"; and {len(ch['commits']) - 10} more" if len(ch["commits"]) > 10 else "")
            + (f". {files}." if files else "."))


def first_sentence(text):
    text = " ".join((text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    return (m.group(1) if m else text)[:300]


def summary_prompt(key, reason, ch, said):
    return (f"Autopilot worked unattended in the repo {key} and just stopped there ({reason}). Tell its owner "
            "what happened, in plain words. Reply with exactly two lines and nothing else:\n"
            "SUMMARY: one sentence on the whole run: what got done and, if anything, what it is waiting on.\n"
            "CHANGED: one short paragraph on what changed in the repo: what was added, removed or changed, "
            "as a person would say it. No file lists, no PR or commit numbers, no markdown. If nothing "
            "changed, say so.\n\n"
            "Commits that reached the default branch, oldest first:\n" + ("\n".join(ch["commits"][:80]) or "(none)")
            + "\n\nFiles (git name-status):\n" + ("\n".join(ch["files"][:150]) or "(none)")
            + (f"\n{ch['stat']}" if ch["stat"] else "")
            + "\n\nThe last session's final reply:\n" + ((said or "")[-3000:] or "(none)"))


def summarize(key, reason, ch, said):
    """(summary, changed) for the digest: one short Claude call (SUMMARY_MODEL, no tools, no
    settings, nothing saved) writes both; on any failure, the last reply's first sentence and
    the plain git version."""
    fallback = (first_sentence(said) or reason, plain_changes(ch))
    cmd = shlex.split(os.environ.get("AUTOPILOT_SUMMARY_CLAUDE", "claude")) + [
        "-p", summary_prompt(key, reason, ch, said), "--tools", "", "--no-session-persistence",
        "--setting-sources", "", "--output-format", "json"] + (["--model", SUMMARY_MODEL] if SUMMARY_MODEL else [])
    try:
        r = subprocess.run(cmd, cwd=STATE, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=SUMMARY_SECONDS, env={**os.environ, "CLAUDE_AUTOPILOT": "1"})
        reply = json.loads(r.stdout).get("result") or ""
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return fallback
    got = {}
    for l in reply.splitlines():
        k, sep, v = l.partition(":")
        if sep and k.strip().upper() in ("SUMMARY", "CHANGED") and v.strip():
            got[k.strip().upper()] = v.strip()
    return got.get("SUMMARY", fallback[0]), got.get("CHANGED", fallback[1])


def alert(event, what, lines=(), log_dir=None):
    """The fields of the message about a stop or restart of the whole run. event: the short
    line (run stopped); what: with the why, which the Telegram line leaves out; lines: more
    detail (the recovery's git fsck lines)."""
    return {"event": event, "what": what, "details": "\n".join(lines), "logs": log_dir or ""}


def merged_prs(subjects):
    """The PR numbers a squash or merge commit's subject names at its end: 'feat: x (#12)'."""
    return [m.group(1) for l in subjects if (m := re.search(r"\(#(\d+)\)\s*$", l))]


def default_tip(refs_text):
    """The commit of the remote's default branch, from refs(): origin/HEAD, else origin/main or master."""
    tips = dict(l.split(" ", 1) for l in (refs_text or "").splitlines() if " " in l)
    return next((tips[r] for r in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main",
                                   "refs/remotes/origin/master") if r in tips), None)


def telegram(cfg, text):
    """Send one Telegram message (Bot API sendMessage); raises on failure."""
    api = cfg.get("TELEGRAM_API") or "https://api.telegram.org"
    data = urllib.parse.urlencode({"chat_id": cfg["TELEGRAM_CHAT_ID"], "text": text}).encode()
    with urllib.request.urlopen(f"{api}/bot{cfg['TELEGRAM_BOT_TOKEN']}/sendMessage", data,
                                timeout=NOTIFY_SECONDS) as r:
        if not json.loads(r.read() or b"{}").get("ok"):
            raise OSError("Telegram didn't answer ok")


def email(cfg, subject, body):
    """Send one email with msmtp (its own config holds the account); raises on failure."""
    m = EmailMessage()
    m["To"], m["Subject"] = cfg["EMAIL_TO"], subject
    m.set_content(body)
    r = subprocess.run(shlex.split(cfg.get("MSMTP") or "msmtp") + ["-t"], input=m.as_bytes(),
                       capture_output=True, timeout=NOTIFY_SECONDS)
    if r.returncode:
        raise OSError((r.stderr or r.stdout).decode(errors="replace").strip()[:200] or f"msmtp exit {r.returncode}")
