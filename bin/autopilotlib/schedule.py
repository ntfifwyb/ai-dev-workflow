"""schedule: which picked repo works next: their handoffs, night tasks and jobs, and the turn order."""
import re
import sys
from pathlib import Path
from .common import ORGS, read, handoff, jobs
from .sessions import handoff_later, standing


def night_ready(path):
    """Night tasks of the repo whose handoff is at path that are work for a run: ready (all their
    jobs done), failed (a job failed: its log to read, a PR's checks to fix), or waiting only on
    pending jobs, which the run executes before the next session."""
    def pending(job):
        found = jobs.find(job)
        return found is not None and found.parent.name == "pending"
    return sum(state == "ready" or state.startswith("failed: ") or state.startswith("waiting: ")
               and all(pending(j) for j in state[len("waiting: "):].split(", "))
               for _, state in handoff.night_tasks(path))


def night_work(path):
    """(resumable, checks) of a repo's night file: how many tasks a session can take now (all
    their jobs done, or one failed), and the pending local-ci jobs tasks wait on (an open PR
    whose checks haven't run)."""
    resumable, checks = 0, []
    for _, state in handoff.night_tasks(path):
        if state == "ready" or state.startswith("failed: "):
            resumable += 1
        elif state.startswith("waiting: "):
            checks += [j for j in state[len("waiting: "):].split(", ") if "-local-ci-" in j
                       and (f := jobs.find(j)) is not None and f.parent.name == "pending"]
    return resumable, checks


def job_order(pending):
    """The pending jobs in the order they run: a PR's checks (local-ci jobs) first, as they hold
    a repo's pipeline; then the rest, oldest first."""
    return sorted(pending, key=lambda j: "-local-ci-" not in j.name)


def refs(repo):
    """The repo's branches, remote branches and tags with their commits: moves with any commit,
    push, new branch or tag (worktrees share them)."""
    return handoff.git(repo, "for-each-ref", "--format=%(refname) %(objectname)",
                       "refs/heads", "refs/remotes", "refs/tags")


def repo_task(path):
    """(key, {goal, later, pr, branch}) for a picked repo: its handoff's goal, its untagged later
    tasks, the PR its night file names, and the branch checked out."""
    key = handoff.repo_key(path) or path
    h = handoff.ROOT / f"{key}.md"
    goal = next((l[5:].strip() for l in (read(h) or "").splitlines() if l.startswith("Goal:")), None)
    pr = next((m.group(0)[3:] for l in (read(handoff.night_path(h)) or "").splitlines()
               if (m := re.search(r"PR #\d+", l))), None)
    return key, {"goal": goal, "later": len(handoff.open_later(read(handoff.later_path(h)))), "pr": pr,
                 "branch": handoff.git(path, "branch", "--show-current")}


def toplevel(path):
    top = handoff.git(path, "rev-parse", "--show-toplevel")
    if not top:
        sys.exit(f"autopilot: {path} is not in a git repository")
    return top


def repo_state(repo):
    path = handoff.ROOT / f"{handoff.repo_key(repo)}.md"
    later_text = read(handoff.later_path(path))
    text, later = read(path), handoff_later(later_text)
    needs = later - len(handoff.open_later(later_text))
    ready = night_ready(path)
    tasks = ", ".join(t for t in (f"{later} later task{'s' * (later != 1)}" if later else "",
                                  f"{needs} need{'s' * (needs == 1)} you" if needs else "",
                                  f"{ready} night task{'s' * (ready != 1)} ready" if ready else "") if t)
    if bad := handoff.file_problems(path):   # wording drift: flagged on the screen, never silent
        tasks = ", ".join(t for t in (tasks, f"{len(bad)} malformed line{'s' * (len(bad) != 1)} (handoff check)") if t)
    if text is None:
        return tasks or "nothing left"
    if handoff.blocked(text):
        return f"blocked: {handoff.blocked(text)}"
    return "ready" + (f", {tasks}" if tasks else "")


def candidates(picked=()):
    """[(key, path, state)] for every repo with a saved handoff or later tasks, by key, then the
    picked repos that have neither (so they can be unpicked)."""
    keys = set()
    for p in handoff.ROOT.glob("*/*.md"):
        if p.name.endswith(".later.md"):   # tasks tagged [needs …] aren't work for autopilot
            if handoff.open_later(read(p)):
                keys.add(f"{p.parent.name}/{p.name[:-len('.later.md')]}")
        elif p.name.endswith(".night.md"):   # only ready tasks are work; waiting ones aren't
            if night_ready(p.with_name(p.name[:-len(".night.md")] + ".md")):
                keys.add(f"{p.parent.name}/{p.name[:-len('.night.md')]}")
        else:
            keys.add(f"{p.parent.name}/{p.stem}")
    out = []
    for key in sorted(keys):
        for d in (ORGS / key, ORGS / key.split("/")[1]):   # owner/repo, or a repo at the top
            if (d / ".git").exists() and handoff.repo_key(d) == key:
                out.append((key, str(d), repo_state(d)))
                break
    listed = {path for _, path, _ in out}
    return out + [(handoff.repo_key(p), p, repo_state(p)) for p in picked
                  if p not in listed and Path(p).is_dir()]


def work_key(path):
    """What a repo has for autopilot, as it stands: (handoff, later file, night file), how many
    night tasks are ready, and night_work's (resumable, checks). A repo that stopped isn't taken
    again until this changes."""
    p = handoff.ROOT / f"{handoff.repo_key(path)}.md"
    return (read(p), read(handoff.later_path(p)), read(handoff.night_path(p))), night_ready(p), night_work(p)


RESUME, READY, NEW = 0, 1, 2   # what a turn does, most urgent first


def choose(picked, keys, stuck, last=None, resuming=()):
    """The picked repo whose turn is next, or None, and every picked repo's line: why it has
    nothing (standing), its last stop (stuck: its work key hasn't changed since), that its PR's
    checks are pending, or 'queued'. Like a merge queue: a session cut off by the plan limit
    first (resuming), then a repo with a night task to resume (its jobs ready or failed: a PR to
    merge or fix), then a new task; within each, the repo whose last turn is oldest (last: {path:
    turn number}), then pick order. A repo whose open PR still waits on its checks takes no new
    task. keys: {path: work_key}; stuck: {path: work_key when it last stopped}."""
    last, ranked, lines = last or {}, [], {}
    for i, path in enumerate(picked):
        snap, ready, (resumable, checks) = keys[path]
        if path in resuming:
            kind = RESUME
        elif checks and not resumable:   # one open PR per repo: nothing new until it merges
            lines[path] = f"waiting: its PR's checks ({checks[0]})"
            continue
        elif why := standing(snap, ready):
            lines[path] = why
            continue
        elif stuck.get(path) == keys[path]:
            lines[path] = None   # keeps its last result
            continue
        else:
            kind = READY if resumable else NEW
        ranked.append(((kind, last.get(path, 0), i), path))
    ranked.sort()
    for _, path in ranked[1:]:
        lines[path] = "queued"
    return (ranked[0][1] if ranked else None), lines
