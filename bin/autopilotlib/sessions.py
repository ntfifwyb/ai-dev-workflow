"""sessions: reading a session: its stream (limits, result, what it is doing), its model, and what
its outcome means for the repo (pure, but for the handoff files)."""
import json
import os
import re
from pathlib import Path
from .common import env_num, handoff


STALE_SESSIONS = max(1, int(env_num("AUTOPILOT_STALE_SESSIONS", 3)))


MODEL = os.environ.get("AUTOPILOT_MODEL", "sonnet").strip()


CHALLENGE_MODEL = os.environ.get("AUTOPILOT_CHALLENGE_MODEL", "opus").strip()


def parse_stream(lines):
    """{session_id, limits: {window: {utilization, resetsAt, status}}, result} from stream-json lines."""
    sid, limits, result, signed_out = None, {}, None, False
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        sid = e.get("session_id") or sid
        if e.get("type") == "rate_limit_event":
            info = e.get("rate_limit_info") or {}
            for name, w in (info.get("unifiedWindows") or {}).items():
                if isinstance(w, dict):
                    limits[name] = dict(w)
            if info.get("status") == "rejected" and info.get("rateLimitType"):
                w = limits.setdefault(info["rateLimitType"], {})
                w["status"] = "rejected"
                w.setdefault("resetsAt", info.get("resetsAt"))
        elif e.get("type") == "result":
            result = e
        elif e.get("type") == "assistant":   # one refused call may be retried: the last reply counts
            signed_out = e.get("error") == "authentication_failed"
    return {"session_id": sid, "limits": limits, "result": result, "signed_out": signed_out}


def api_error(session):
    """The error a session died on (its result is the error, not a reply), in one line, or ''."""
    r = session["result"] or {}
    return " ".join(str(r.get("result") or "").split())[:300] if r.get("is_error") else ""


def signed_out(session):
    """Why Claude Code's login was refused, when that is what ended the session, or ''. No repo
    is at fault: every session would end so until the owner signs in."""
    return (api_error(session) or "not signed in") if session["signed_out"] else ""


def cut_off(session):
    """The session ended without finishing because the plan limit refused it."""
    r = session["result"]
    refused = any(w.get("status") == "rejected" for w in session["limits"].values())
    return refused and (r is None or bool(r.get("is_error")))


def standing(snap, ready=0):
    """Why a repo has nothing for autopilot now, or None. snap: (handoff text, later text,
    night text); ready: night tasks whose jobs are all done (waiting ones aren't work)."""
    text, later = snap[0], snap[1]
    if text is None:
        if handoff.open_later(later) or ready:
            return None
        n = handoff_later(later)
        return (f"waiting on you: {n} later task{'s' * (n != 1)}, each tagged [needs …]" if n
                else "done: nothing left")
    if q := handoff.blocked(text):
        return f"blocked: {q}"
    return None


def session_model(text):
    """The model for a session on this handoff: its own 'Model:' line, else AUTOPILOT_MODEL;
    '' leaves it to Claude Code."""
    line = next((l for l in (text or "").splitlines() if l.startswith("Model:")), "")
    return (line[len("Model:"):].split() or [MODEL])[0] if line else MODEL


def handoff_later(later):
    return handoff.count_later(later)


def reply_blocked(session):
    """The 'Blocked: <why>' line a session ended its reply with (markdown bold allowed), or ''.
    A session with nothing it can do says why there instead of saving a Blocked handoff, which
    would keep the repo blocked after its jobs finish."""
    text = (session.get("result") or {}).get("result") or ""
    return handoff.blocked("\n".join(reversed(text.splitlines())))


def outcome(before, after, session, moved=True, still=0, ready=0):
    """What a finished session means for its repo: 'resume', 'next', or why the repo stops.
    before, after: (handoff, later file, night file) as the session found and left them. moved:
    whether the session moved any of the repo's git refs; still: sessions in a row before it that
    didn't; ready: night tasks left ready. The handoff alone can't show progress: a stuck session
    still rewrites its State line. A session paused at the 5-hour threshold resumes, like one
    cut off. A session that commits but leaves the files as they were (it
    finished a task that was in none of them) still made progress."""
    if cut_off(session) or session.get("paused"):
        return "resume"
    if why := standing(after, ready):
        return why
    why = (f": {q}" if (q := reply_blocked(session)) else "")
    if after == before and not moved and (error := api_error(session)):
        return f"stopped: the session failed: {error}"
    if after == before and not moved:
        return (f"stopped, nothing it could do{why}" if why else
                "stopped: the session changed neither the handoff, the later tasks nor the night tasks")
    if not moved and still + 1 >= STALE_SESSIONS:
        return f"stopped: {still + 1} session(s) in a row without a commit (no git ref moved){why}"
    return "next"


def status_word(result):
    """The Telegram line's status: a result's first words, without the why ('blocked: which
    size?' -> 'blocked', 'stopped after 20 sessions (…)' -> 'stopped'); the digest has the rest."""
    return re.split(r"[:,(]| after ", result, maxsplit=1)[0].strip()


def challenge(before, after, moved):
    """The untagged later tasks a session left undone when it did nothing at all with no handoff
    to follow, or []. Such a session claimed nothing could be done unattended; the tags say
    otherwise, so its claim is checked once instead of taken as the reason to stop."""
    if moved or after != before or after[0] is not None:
        return []
    return handoff.open_later(after[1])


def challenge_prompt(tasks):
    """The prompt of the session sent to check a 'nothing could be done' stop."""
    return ("continue\n\nThe previous autopilot session in this repo ended with nothing done, but these "
            f"later tasks carry no [needs …] tag, so they can be done unattended:\n"
            + "\n".join(tasks[:handoff.SHOWN_OPEN]) +
            "\nTake the first one that is useful now and follow the handoff steps. If one truly needs "
            "the owner, a program on the desktop or an autopilot job's result, tag its line '[needs <what>]' in "
            "the later file and take the next. Ending with nothing done again stops autopilot here.")


def tool_text(call):
    """A few words for a tool call: Bash's own description, else the tool and its target."""
    i = call.get("input") or {}
    if isinstance(i.get("description"), str) and i["description"].strip():
        return i["description"].strip()
    for k in ("file_path", "notebook_path", "path"):
        if isinstance(i.get(k), str):
            return f"{call.get('name')} {Path(i[k]).name}"
    if isinstance(i.get("pattern"), str):
        return f"{call.get('name')} {i['pattern']}"
    return call.get("name") or "working"


def doing(lines):
    """What the last tool call in these stream lines does, or None."""
    last = None
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("type") == "assistant":
            for c in (e.get("message") or {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    last = tool_text(c)
    return last
