"""Tests for bin/statusline, bin/handoff, bin/local-ci, bin/machine-guard and install. Run: python3 -m unittest discover -s tests"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOLKIT = Path(__file__).resolve().parent.parent
STATUSLINE = TOOLKIT / "bin" / "statusline"
HANDOFF = TOOLKIT / "bin" / "handoff"
LOCAL_CI = TOOLKIT / "bin" / "local-ci"
GUARD = TOOLKIT / "bin" / "machine-guard"
ANSI = re.compile(r"\033\[[0-9;]*m")


def statusline(payload, columns=200):
    out = subprocess.run([sys.executable, STATUSLINE], input=json.dumps(payload), text=True,
                         env={**os.environ, "COLUMNS": str(columns)},
                         capture_output=True, check=True).stdout
    return ANSI.sub("", out)


class StatuslineTest(unittest.TestCase):
    def ctx(self, **context_window):
        return statusline({"model": {"display_name": "Opus"}, "context_window": context_window})

    def test_context_is_measured_against_the_handoff_budget(self):
        out = self.ctx(used_percentage=8.4, context_window_size=1_000_000)
        self.assertIn("84k/150k", out)
        self.assertNotIn("handoff", out)

    def test_current_usage_wins_over_the_session_total(self):
        out = self.ctx(used_percentage=26, context_window_size=1_000_000, total_input_tokens=9_000_000,
                       current_usage={"input_tokens": 5, "cache_read_input_tokens": 259_000,
                                      "cache_creation_input_tokens": 1_200})
        self.assertIn("260k/150k", out)
        self.assertNotIn("handoff", out)

    def test_narrow_terminals_drop_the_least_important_parts(self):
        d = {"model": {"display_name": "Opus 5.5"}, "effort": {"level": "medium"}, "cwd": "/nowhere/repo",
             "context_window": {"used_percentage": 8.4, "context_window_size": 1_000_000},
             "rate_limits": {"five_hour": {"used_percentage": 63}, "seven_day": {"used_percentage": 22}}}
        self.assertEqual(statusline(d).strip(), "Opus 5.5 · medium · repo · 84k/150k · 5h 63% · week 22%")
        self.assertEqual(statusline(d, 47).strip(), "Opus 5.5 · repo · 84k/150k · 5h 63%")
        self.assertEqual(statusline(d, 27).strip(), "84k/150k · 5h 63%")
        self.assertEqual(statusline(d, 10).strip(), "84k/150k")

    def test_missing_fields_are_skipped(self):
        self.assertEqual(statusline({}).strip(), "?")

    def test_bad_input_never_raises(self):
        r = subprocess.run([sys.executable, STATUSLINE], input="not json", text=True,
                           capture_output=True)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.stdout.startswith("statusline: "))


class HelpTest(unittest.TestCase):
    """The README points at each tool's --help for the details, so every tool must answer it."""

    def test_every_tool_answers_help(self):
        for tool in ["statusline", "handoff", "local-ci", "machine-guard", "autopilot", "backlog",
                     "recall", "rules-hook"]:
            with self.subTest(tool=tool):
                out = subprocess.run([TOOLKIT / "bin" / tool, "--help"], capture_output=True, text=True,
                                     stdin=subprocess.DEVNULL, timeout=60)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertTrue(out.stdout.startswith(f"{tool}:"), out.stdout[:80])

    def test_local_ci_help_is_its_header(self):
        out = subprocess.run([LOCAL_CI, "--help"], capture_output=True, text=True, check=True).stdout
        self.assertIn("local-ci wait [SHA] [--timeout SECONDS]", out)
        self.assertIn("local-ci: PASSED in XmYs", out)
        self.assertNotIn("set -euo", out)
        self.assertNotIn("#", out.splitlines()[0])


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.env = {k: v for k, v in os.environ.items() if k not in ("AUTOPILOT_DIR", "CLAUDE_AUTOPILOT")}
        self.env["HOME"] = str(self.home)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", self.repo], check=True)

    def tearDown(self):
        shutil.rmtree(self.home)

    def handoff(self, *args, stdin=""):
        return subprocess.run([sys.executable, HANDOFF, *args], input=stdin, text=True,
                              capture_output=True, cwd=self.repo, env=self.env)

    def remote(self, url):
        subprocess.run(["git", "-C", self.repo, "remote", "add", "origin", url], check=True)

    def test_path_is_keyed_by_the_origin_remote(self):
        for url in ("git@github.com:org/repo.git", "https://github.com/org/repo",
                    "https://github.com/org/repo.git/"):
            with self.subTest(url=url):
                subprocess.run(["git", "-C", self.repo, "remote", "remove", "origin"],
                               capture_output=True)
                self.remote(url)
                self.assertEqual(self.handoff("path").stdout.strip(),
                                 f"{self.home}/.claude/handoffs/org/repo.md")

    def test_repo_without_remote_uses_its_folder_name(self):
        self.assertEqual(self.handoff("path").stdout.strip(),
                         f"{self.home}/.claude/handoffs/local/repo.md")

    def test_hook_hands_the_saved_prompt_to_claude(self):
        self.remote("git@github.com:org/repo.git")
        saved = self.home / ".claude" / "handoffs" / "org" / "repo.md"
        saved.parent.mkdir(parents=True)
        saved.write_text("Goal: ship the feature\n")
        out = json.loads(self.handoff("hook", stdin=json.dumps({"cwd": str(self.repo)})).stdout)
        self.assertIn("Goal: ship the feature", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("org/repo (today)", out["systemMessage"])

    def test_hook_is_silent_without_a_handoff(self):
        self.remote("git@github.com:org/repo.git")
        r = self.handoff("hook", stdin=json.dumps({"cwd": str(self.repo)}))
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    GOOD = "Project: ~/w\nGoal: ship it\nState: PR #3 open\nDone when: merged\n"

    def hook_out(self, env=None):
        r = subprocess.run([sys.executable, HANDOFF, "hook"], input=json.dumps({"cwd": str(self.repo)}),
                           text=True, capture_output=True, cwd=self.repo, env={**self.env, **(env or {})})
        return json.loads(r.stdout)

    def test_save_writes_a_short_handoff(self):
        self.remote("git@github.com:org/repo.git")
        r = self.handoff("save", stdin=self.GOOD.replace("State:", "State (2026-10-31):"))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.handoff("save", stdin=self.GOOD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.home / ".claude/handoffs/org/repo.md").read_text(), self.GOOD)

    def test_save_refuses_later_sections_long_text_and_missing_fields(self):
        self.remote("git@github.com:org/repo.git")
        cases = {
            "Later section": self.GOOD + "\nLater:\n- more\n",
            "lines": self.GOOD + "".join(f"Note {i}\n" for i in range(17)),
            "characters": self.GOOD.replace("ship it", "x" * 2500),
            "'Done when:'": "Project: ~/w\nGoal: g\nState: s\n",
        }
        for why, text in cases.items():
            with self.subTest(why=why):
                r = self.handoff("save", stdin=text)
                self.assertEqual(r.returncode, 1)
                self.assertIn(why, r.stderr)
        self.assertFalse((self.home / ".claude/handoffs/org/repo.md").exists())

    def test_save_refuses_a_drifted_blocked_line(self):
        self.remote("git@github.com:org/repo.git")
        for line, why in (("**Blocked:** which size?", "write it 'Blocked: which size?…' at the start of the line"),
                          ("Blocked:", "an empty Blocked line")):
            with self.subTest(line=line):
                r = self.handoff("save", stdin=self.GOOD + line + "\n")
                self.assertEqual(r.returncode, 1)
                self.assertIn(f"a Blocked line to fix ({why}", r.stderr)
        self.assertFalse((self.home / ".claude/handoffs/org/repo.md").exists())

    def test_check_and_hook_flag_lines_no_reader_sees(self):
        self.remote("git@github.com:org/repo.git")
        self.handoff("save", stdin=self.GOOD)
        later = Path(self.handoff("later").stdout.strip())
        later.write_text("- fine\n- [needs owner] fine\n")
        self.assertEqual(self.handoff("check").returncode, 0)
        later.write_text("- fine\n- [need owner] drifted tag\n")
        Path(self.handoff("night").stdout.strip()).write_text("- PR #3: merge once checks pass\n")
        r = self.handoff("check")
        self.assertEqual(r.returncode, 1)
        bad = ("later file line 2: a needs tag is written '- [needs <what>] task', first thing on the line: "
               "- [need owner] drifted tag\n"
               "night file line 1: names no job ID (YYYY-MM-DD-NNN-name), so it can never be ready: "
               "- PR #3: merge once checks pass")
        self.assertEqual(r.stderr, "handoff: fix these lines:\n" + bad + "\n")
        context = self.hook_out()["hookSpecificOutput"]["additionalContext"]
        self.assertIn("These lines in the later or night file aren't read as meant; fix them "
                      "(`handoff check` shows what is left):\n" + bad, context)

    def test_hook_counts_later_tasks_without_showing_them(self):
        self.remote("git@github.com:org/repo.git")
        self.handoff("save", stdin=self.GOOD)
        Path(self.handoff("later").stdout.strip()).write_text("- secret task one\n- task two\n")
        context = self.hook_out()["hookSpecificOutput"]["additionalContext"]
        self.assertIn("2 later task(s)", context)
        self.assertNotIn("secret task one", context)

    def test_blocked_handoff_asks_the_user_and_stops_autopilot(self):
        self.remote("git@github.com:org/repo.git")
        self.handoff("save", stdin=self.GOOD + "Blocked: which disc size?\n")
        self.assertEqual(self.hook_out()["systemMessage"], "📌 org/repo is waiting on you: which disc size?")
        auto = self.hook_out({"CLAUDE_AUTOPILOT": "1"})
        self.assertIn("do nothing and end", auto["hookSpecificOutput"]["additionalContext"])

    def test_autopilot_takes_a_later_task_when_no_handoff_is_left(self):
        self.remote("git@github.com:org/repo.git")
        self.handoff("save", stdin=self.GOOD)
        Path(self.handoff("later").stdout.strip()).write_text("- task one\n")
        (self.home / ".claude/handoffs/org/repo.md").unlink()
        out = self.hook_out({"CLAUDE_AUTOPILOT": "1"})
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("These 1 later task(s) carry no '[needs <what>]' tag, so they are yours to do unattended:\n- task one\nTake the first one", context)
        self.assertIn("Pending autopilot jobs block only the night file's tasks, never these.", context)
        self.assertNotIn("systemMessage", out)
        self.assertIn("offer them", self.hook_out()["hookSpecificOutput"]["additionalContext"])

    def test_autopilot_is_shown_the_untagged_later_tasks_only(self):
        # A real stop: 35 later tasks were only counted, and the session
        # called the doable ones speculative. Untagged tasks are now named; tagged ones aren't.
        self.remote("git@github.com:org/repo.git")
        later = Path(self.handoff("later").stdout.strip())
        later.parent.mkdir(parents=True, exist_ok=True)
        later.write_text("- [needs the app running] screenshots of the menu\n- Parser: the nested case\n"
                         "- [Needs the owner's OK] delete the bench builds\n- SHA-1 check of entries\n")
        context = self.hook_out({"CLAUDE_AUTOPILOT": "1"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("These 2 later task(s) carry no '[needs <what>]' tag, so they are yours to do unattended:\n"
                      "- Parser: the nested case\n- SHA-1 check of entries\nTake", context)
        self.assertNotIn("screenshots of the menu", context)
        self.assertNotIn("bench builds", context)
        # Many untagged tasks: the first 12 are named, the rest counted.
        later.write_text("".join(f"- task {i}\n" for i in range(15)))
        context = self.hook_out({"CLAUDE_AUTOPILOT": "1"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("- task 11\n(and 3 more untagged in the later file)", context)
        self.assertNotIn("- task 12", context)
        # Every task tagged: say why in a Blocked line, never a saved handoff.
        later.write_text("- [needs the app running] screenshots\n")
        context = self.hook_out({"CLAUDE_AUTOPILOT": "1"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Every later task is tagged '[needs <what>]'", context)
        self.assertIn("end your reply with a last line 'Blocked: <why nothing can be done now>'", context)
        self.assertIn("Don't save it as a handoff", context)

    def test_autopilot_follows_without_asking(self):
        self.remote("git@github.com:org/repo.git")
        self.handoff("save", stdin=self.GOOD)
        out = self.hook_out({"CLAUDE_AUTOPILOT": "1"})
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Follow the handoff now without asking", context)
        self.assertIn("First run `git status` and `git worktree list`", context)
        self.assertIn("Never deploy to production", context)
        self.assertIn("without one: if you are stuck, say why in a 'Blocked:' line", context)
        self.assertNotIn("systemMessage", out)

    def job(self, state, name, finished, repo=None):
        d = self.home / ".cache/autopilot/jobs" / state / name
        d.mkdir(parents=True)
        m = {"repo": str(repo or self.repo), "key": "repo", "result": "exit 0, 9 s",
             "finished": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(finished))}
        (d / "job.json").write_text(json.dumps(m))
        (d / "run-1.log").write_text("ok\n")
        return d

    def test_hook_shows_jobs_finished_since_the_handoff(self):
        saved = self.home / ".claude/handoffs/local/repo.md"
        saved.parent.mkdir(parents=True)
        saved.write_text(self.GOOD)
        old = time.time() - 7200
        os.utime(saved, (old, old))
        new = self.job("done", "2026-11-15-001-bench", time.time() - 600)
        self.job("done", "2026-11-14-001-seen", old - 600)          # before the handoff
        self.job("failed", "2026-11-15-002-other", time.time(), repo=self.home)
        self.job("pending", "2026-11-16-001-next", time.time())
        out = self.hook_out()
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Goal: ship it", context)
        self.assertIn(f"- 2026-11-15-001-bench (done, exit 0, 9 s, finished", context)
        self.assertIn(f"results in {new}, log run-1.log", context)
        self.assertIn("still pending (they run before autopilot's next session): 2026-11-16-001-next.", context)
        self.assertNotIn("seen", context)
        self.assertNotIn("other", context)
        self.assertTrue(out["systemMessage"].endswith("🌙 Job results for this repo."))

    def test_night_file_marks_each_parked_task_by_its_jobs(self):
        self.handoff("save", stdin=self.GOOD)
        self.job("done", "2026-11-16-001-ring64", time.time())
        self.job("done", "2026-11-16-002-ring128", time.time())
        self.job("pending", "2026-11-16-003-media", time.time())
        self.job("failed", "2026-11-16-004-broken", time.time())
        Path(self.handoff("night").stdout.strip()).write_text(
            "- pick the ring size (2026-11-16-001-ring64, 2026-11-16-002-ring128)\n"
            "- publish the page (2026-11-16-003-media)\n"
            "- read the probe (2026-11-16-004-broken, 2026-11-16-003-media)\n")
        out = self.hook_out()
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("- pick the ring size (2026-11-16-001-ring64, 2026-11-16-002-ring128)  [ready]", context)
        self.assertIn("- publish the page (2026-11-16-003-media)  [waiting: 2026-11-16-003-media]", context)
        self.assertIn("[failed: 2026-11-16-004-broken]", context)
        self.assertIn("🌙 1 parked task(s) ready.", out["systemMessage"])
        self.assertNotIn("night", self.handoff("list").stdout.split("(")[0])
        auto = self.hook_out({"CLAUDE_AUTOPILOT": "1"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[ready]", auto)
        self.assertIn("The night file is extra work, never the end of the session", auto)
        self.assertIn("if one of your PRs still waits on its checks (you just pushed a fix), end the session there", auto)
        self.assertNotIn("offer it alongside", auto)

    def test_without_a_handoff_recent_job_results_still_show(self):
        self.job("done", "2026-11-15-001-bench", time.time() - 3600)
        self.job("done", "2026-11-01-001-old", time.time() - 10 * 86400)
        out = self.hook_out()
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("2026-11-15-001-bench", context)
        self.assertNotIn("old", context)
        self.assertEqual(out["systemMessage"], "🌙 Job results for this repo.")

    def test_pending_jobs_alone_are_context_not_news(self):
        self.job("pending", "2026-11-16-001-next", time.time())
        out = self.hook_out()
        self.assertIn("2026-11-16-001-next", out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("systemMessage", out)

    def test_outside_a_repo_old_handoffs_are_only_counted(self):
        base = self.home / ".claude/handoffs/org"
        base.mkdir(parents=True)
        (base / "fresh.md").write_text(self.GOOD)
        (base / "fresh.later.md").write_text("- x\n")
        stale = base / "stale.md"
        stale.write_text(self.GOOD)
        old = time.time() - 30 * 86400
        os.utime(stale, (old, old))
        r = subprocess.run([sys.executable, HANDOFF, "hook"], input=json.dumps({"cwd": str(self.home)}),
                           text=True, capture_output=True, env=self.env)
        out = json.loads(r.stdout)
        self.assertEqual(out["systemMessage"], "📌 Saved handoffs: fresh (today) (+1 older)")
        self.assertNotIn("fresh.later", out["hookSpecificOutput"]["additionalContext"])


class HandoffSyncTest(unittest.TestCase):
    """Two machines (homes) sharing handoffs through a bare repo."""
    GOOD = HandoffTest.GOOD

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def root(self, pc):
        return self.tmp / pc / ".claude" / "handoffs"

    def write(self, pc, name, text):
        p = self.root(pc) / "org" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def run_on(self, pc, *args, stdin=""):
        home = self.tmp / pc
        repo = home / "w"
        if not repo.exists():
            subprocess.run(["git", "init", "-q", repo], check=True)
            subprocess.run(["git", "-C", repo, "remote", "add", "origin", "https://github.com/org/repo3"], check=True)
        env = {**os.environ, "HOME": str(home), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        for k in ("CLAUDE_AUTOPILOT", "AUTOPILOT_DIR"):
            env.pop(k, None)
        return subprocess.run([sys.executable, HANDOFF, *args], input=stdin, text=True, cwd=repo,
                              capture_output=True, env=env)

    def both(self):
        for pc in ("a", "b"):
            r = self.run_on(pc, "setup", str(self.origin))
            self.assertEqual(r.returncode, 0, r.stderr)

    def hook(self, pc):
        out = self.run_on(pc, "hook", stdin=json.dumps({"cwd": str(self.tmp / pc / "w")})).stdout
        return json.loads(out) if out else {}

    def test_setup_joins_both_machines_files(self):
        self.write("a", "repo3.md", self.GOOD)
        self.write("b", "repo2.md", self.GOOD)
        self.both()
        self.run_on("a", "sync")
        for pc in ("a", "b"):
            self.assertEqual((self.root(pc) / "org/repo3.md").read_text(), self.GOOD)
            self.assertEqual((self.root(pc) / "org/repo2.md").read_text(), self.GOOD)

    def test_setup_refuses_files_that_differ_and_leaves_them(self):
        self.write("a", "repo3.md", self.GOOD)
        self.write("b", "repo3.md", "mine")
        self.run_on("a", "setup", str(self.origin))
        r = self.run_on("b", "setup", str(self.origin))
        self.assertEqual(r.returncode, 1)
        self.assertIn("org/repo3.md", r.stderr)
        self.assertEqual((self.root("b") / "org/repo3.md").read_text(), "mine")
        self.assertFalse((self.root("b") / ".git").exists())

    def test_a_saved_handoff_is_shown_on_the_other_machine(self):
        self.both()
        self.run_on("a", "save", stdin=self.GOOD)
        self.assertIn("Goal: ship it", self.hook("b")["hookSpecificOutput"]["additionalContext"])

    def test_pulled_files_keep_their_age(self):
        self.both()
        self.write("a", "repo3.md", self.GOOD)
        day = str(int(time.time()) - 3 * 86400)
        a = ["git", "-C", self.root("a")]
        subprocess.run([*a, "add", "-A"], check=True)
        subprocess.run([*a, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x",
                        "--date", f"@{day}"], check=True)
        self.run_on("a", "sync")
        self.assertIn("(3 days ago)", self.hook("b")["systemMessage"])

    def test_deletions_and_hand_edits_travel_night_files_do_not(self):
        self.both()
        self.run_on("a", "save", stdin=self.GOOD)
        self.run_on("b", "sync")
        (self.root("a") / "org/repo3.md").unlink()
        self.write("a", "repo3.later.md", "- one\n")
        self.write("a", "repo3.night.md", "- night\n")
        self.run_on("a", "sync", "--if-changed")
        self.run_on("b", "sync")
        self.assertEqual([p.name for p in (self.root("b") / "org").iterdir()], ["repo3.later.md"])

    def test_later_lines_from_both_machines_are_kept(self):
        self.both()
        self.write("a", "repo3.later.md", "- one\n")
        self.run_on("a", "sync")
        self.run_on("b", "sync")
        self.write("a", "repo3.later.md", "- one\n- from a\n")
        self.write("b", "repo3.later.md", "- one\n- from b\n")
        self.run_on("a", "sync")
        self.assertEqual(self.run_on("b", "sync").returncode, 0)
        self.assertEqual(set((self.root("b") / "org/repo3.later.md").read_text().splitlines()),
                         {"- one", "- from a", "- from b"})

    def memory(self, pc, folder="-w"):
        """A project folder's memory dir, as Claude Code would have it; folder "-w" is ~/w."""
        home = self.tmp / pc
        name = re.sub(r"[^A-Za-z0-9]", "-", str(home / "w")) if folder == "-w" else folder
        return home / ".claude" / "projects" / name / "memory"

    def test_memory_moves_into_the_synced_folder_and_reaches_the_other_machine(self):
        self.both()
        mem = self.memory("a")
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("- [Fact](fact.md) — x\n")
        (mem / "fact.md").write_text("fact\n")
        self.hook("a")
        self.assertTrue(mem.is_symlink())
        self.assertEqual((mem / "fact.md").read_text(), "fact\n")
        self.assertEqual((self.root("a") / "memory/org/repo3/fact.md").read_text(), "fact\n")
        self.hook("b")   # a session starting in the same repo on the other machine
        self.assertEqual((self.memory("b") / "fact.md").read_text(), "fact\n")
        # A memory written later, through the link, travels with the next sync.
        (self.memory("b") / "new.md").write_text("new\n")
        self.run_on("b", "sync", "--if-changed")
        self.run_on("a", "sync")
        self.assertEqual((mem / "new.md").read_text(), "new\n")

    def test_old_project_folders_are_found_by_their_transcripts(self):
        self.both()
        other = self.tmp / "a" / "notes"   # a folder under ~ that isn't a repo
        other.mkdir()
        mem = self.memory("a", "-notes")
        mem.mkdir(parents=True)
        (mem / "x.md").write_text("x\n")
        (mem.parent / "s.jsonl").write_text('{"type":"mode"}\n' + json.dumps({"cwd": str(other)}) + "\n")
        outside = self.memory("a", "-tmp-x")   # sessions outside ~ keep their own memory
        outside.mkdir(parents=True)
        (outside.parent / "s.jsonl").write_text(json.dumps({"cwd": "/tmp"}) + "\n")
        self.hook("a")
        self.assertEqual((self.root("a") / "memory/_home/notes/x.md").read_text(), "x\n")
        self.assertTrue(mem.is_symlink())
        self.assertFalse(outside.is_symlink())

    def test_a_memory_that_differs_is_kept_beside_and_merged_by_claude(self):
        self.both()
        for pc, text in (("a", "from a\n"), ("b", "from b\n")):
            mem = self.memory(pc)
            mem.mkdir(parents=True)
            (mem / "fact.md").write_text(text)
            (mem / "MEMORY.md").write_text(f"- [Fact](fact.md) — {pc}\n")
        self.hook("a")
        self.run_on("a", "sync")
        out = self.hook("b")
        store = self.root("b") / "memory/org/repo3"
        self.assertEqual((store / "fact.md").read_text(), "from a\n")
        mine = [p for p in store.iterdir() if p.name.startswith("fact.") and p.name != "fact.md"]
        self.assertEqual([p.read_text() for p in mine], ["from b\n"])
        self.assertEqual((store / "MEMORY.md").read_text(), "- [Fact](fact.md) — a\n- [Fact](fact.md) — b\n")
        self.assertIn("org/repo3/fact.md", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("1 memory file(s) to merge", out["systemMessage"])

    def test_index_lines_added_on_both_machines_are_kept(self):
        self.both()
        self.hook("a")
        self.hook("b")
        for pc in ("a", "b"):
            (self.memory(pc) / "MEMORY.md").write_text(f"- {pc}\n")
        self.run_on("a", "sync")
        self.assertEqual(self.run_on("b", "sync").returncode, 0)
        self.assertEqual(set((self.memory("b") / "MEMORY.md").read_text().splitlines()), {"- a", "- b"})

    def test_memory_is_left_alone_until_sync_is_set_up(self):
        mem = self.memory("a")
        mem.mkdir(parents=True)
        (mem / "x.md").write_text("x\n")
        self.hook("a")
        self.assertFalse(mem.is_symlink())

    def test_a_conflict_keeps_the_local_file_and_is_reported(self):
        self.both()
        self.run_on("a", "save", stdin=self.GOOD)
        self.run_on("b", "sync")
        self.write("a", "repo3.md", self.GOOD.replace("ship it", "from a"))
        self.write("b", "repo3.md", self.GOOD.replace("ship it", "from b"))
        self.run_on("a", "sync")
        self.assertIn("conflict: org/repo3.md", self.run_on("b", "sync").stderr)
        self.assertIn("from b", (self.root("b") / "org/repo3.md").read_text())
        self.assertIn("conflict", self.hook("b")["systemMessage"])

    def test_a_file_written_during_sync_is_not_a_conflict(self):
        # recall's SessionStart hook writes digests while handoff's syncs: a post-commit hook stands in.
        self.both()
        self.run_on("a", "save", stdin=self.GOOD)
        self.run_on("b", "sync")
        self.write("a", "repo3.md", self.GOOD.replace("ship it", "from a"))
        self.run_on("a", "sync")
        digest = self.write("b", "d.md", "old\n")
        self.run_on("b", "sync")
        hook = self.root("b") / ".git" / "hooks" / "post-commit"
        hook.write_text(f"#!/bin/sh\necho new > {digest}\n")
        hook.chmod(0o755)
        self.write("b", "repo2.md", self.GOOD)
        r = self.run_on("b", "sync")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("from a", (self.root("b") / "org/repo3.md").read_text())
        self.assertEqual(digest.read_text(), "new\n")

    def test_offline_still_saves_and_pushes_later(self):
        self.both()
        away = self.origin.with_name("away.git")
        self.origin.rename(away)
        r = self.run_on("a", "save", stdin=self.GOOD)
        self.assertEqual(r.returncode, 0)
        self.assertIn("not synced", r.stderr)
        self.assertIn("Goal: ship it", self.hook("a")["hookSpecificOutput"]["additionalContext"])
        away.rename(self.origin)
        self.run_on("a", "sync", "--if-changed")
        self.assertIn("Goal: ship it", self.hook("b")["hookSpecificOutput"]["additionalContext"])

    def test_not_set_up_sync_does_nothing(self):
        r = self.run_on("a", "sync")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.env = {**os.environ, "HOME": str(self.home)}
        self.settings = self.home / ".claude" / "settings.json"
        self.settings.parent.mkdir()
        self.settings.write_text(json.dumps({"theme": "dark", "permissions": {
            "allow": ["Bash(ls)"], "deny": ["Bash(mine)"]}, "hooks": {"SessionStart": [
            {"matcher": "startup", "hooks": [{"type": "command", "command": "other-hook"}]},
            {"matcher": "startup|clear", "hooks": [{"type": "command",
                                                    "command": "/old/path/bin/handoff hook"}]},
        ]}}))

    def tearDown(self):
        shutil.rmtree(self.home)

    def install(self, *args):
        return subprocess.run([sys.executable, TOOLKIT / "install", *args], text=True,
                              capture_output=True, env=self.env)

    def test_install_links_everything_merges_settings_and_converges(self):
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual((self.home / ".claude" / "skills" / "handoff").resolve(),
                         TOOLKIT / "skills" / "handoff")
        self.assertEqual((self.home / ".claude" / "skills" / "quiet-footer").resolve(),
                         TOOLKIT / "mods" / "quiet-footer")
        self.assertEqual((self.home / "organizations" / "CLAUDE.md").resolve(),
                         TOOLKIT / "workspace" / "CLAUDE.md")
        self.assertEqual((self.home / ".local" / "bin" / "local-ci").resolve(),
                         TOOLKIT / "bin" / "local-ci")
        s = json.loads(self.settings.read_text())
        self.assertEqual(s["theme"], "dark")
        self.assertEqual(s["permissions"]["allow"], ["Bash(ls)"])
        self.assertEqual(s["permissions"]["deny"][0], "Bash(mine)")
        self.assertIn("Read(~/.ssh/**)", s["permissions"]["deny"])
        self.assertIn("Bash(git push --force*)", s["permissions"]["deny"])
        self.assertEqual(s["statusLine"]["command"], str(TOOLKIT / "bin" / "statusline"))
        commands = [h["command"] for g in s["hooks"]["SessionStart"] for h in g["hooks"]]
        self.assertEqual(commands, ["other-hook", f"{TOOLKIT}/bin/handoff hook",
                                    f"{TOOLKIT}/bin/recall index --quiet",
                                    f"{TOOLKIT}/bin/machine-guard hook"])
        self.assertEqual(s["cleanupPeriodDays"], 365)
        matchers = [g["matcher"] for g in s["hooks"]["SessionStart"]]
        self.assertEqual(matchers[-1], "startup|resume|clear|compact")
        self.assertEqual([h["command"] for g in s["hooks"]["Stop"] for h in g["hooks"]],
                         [f"{TOOLKIT}/bin/handoff sync --if-changed", f"{TOOLKIT}/bin/rules-hook stop"])
        self.assertEqual(s["hooks"]["PreToolUse"], [{"matcher": "Bash", "hooks": [{
            "type": "command", "timeout": 30, "command": f"{TOOLKIT}/bin/rules-hook bash"}]}])
        self.assertEqual(s["hooks"]["PostToolBatch"], [{"hooks": [{
            "type": "command", "timeout": 30, "command": f"{TOOLKIT}/bin/rules-hook batch"}]}])

        again = self.install("--check")
        self.assertEqual((again.returncode, again.stdout), (0, "install: everything is in place\n"))

    def test_links_to_removed_tools_are_removed_and_others_kept(self):
        bin_ = self.home / ".local" / "bin"
        bin_.mkdir(parents=True)
        (bin_ / "nightq").symlink_to(TOOLKIT / "bin" / "nightq")          # a removed tool of ours
        (bin_ / "theirs").symlink_to(self.home / "gone")                   # someone else's, broken
        self.assertIn(f"would remove {bin_ / 'nightq'} (its tool nightq is gone)", self.install("--check").stdout)
        self.assertEqual(self.install().returncode, 0)
        self.assertFalse((bin_ / "nightq").is_symlink())
        self.assertTrue((bin_ / "theirs").is_symlink())

    def test_existing_files_are_never_replaced(self):
        mine = self.home / "organizations" / "CLAUDE.md"
        mine.parent.mkdir()
        mine.write_text("my own rules")
        r = self.install()
        self.assertEqual(mine.read_text(), "my own rules")
        self.assertIn("exists and isn't a link", r.stderr)


class MachineGuardTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.env = {**os.environ, "MACHINE_GUARD_DIR": str(self.dir / "state"),
                    "MACHINE_GUARD_PATHS": str(self.dir), "MACHINE_GUARD_BOOT_ID": "boot-2",
                    "MACHINE_GUARD_MIN_GB": "0", "MACHINE_GUARD_STOP_GB": "0",
                    "MACHINE_GUARD_CLEAN_GB": "0", "MACHINE_GUARD_POLL": "0.1",
                    "MACHINE_GUARD_BUILD_GLOBS": f"{self.dir}/repos/*/target* {self.dir}/win/.*/target*"}

    def tearDown(self):
        shutil.rmtree(self.dir)

    def guard(self, *args, stdin="", cwd=None, **env):
        return subprocess.run([sys.executable, GUARD, *args], text=True, input=stdin, cwd=cwd,
                              capture_output=True, env={**self.env, **env}, timeout=30)

    def crashed_job(self, label="local-ci o/r@abc1234"):
        running = self.dir / "state" / "running"
        running.mkdir(parents=True)
        (running / "4242.json").write_text(json.dumps({
            "boot": "boot-1", "pid": 4242, "label": label, "cwd": "/w", "started": "then"}))

    def test_runs_the_job_and_passes_its_exit_code(self):
        r = self.guard("run", "--label", "ok", "--", "sh", "-c", "echo hi; exit 3")
        self.assertEqual((r.returncode, r.stdout), (3, "hi\n"))
        self.assertEqual(list((self.dir / "state" / "running").iterdir()), [])

    def test_refuses_to_start_on_a_nearly_full_drive(self):
        r = self.guard("run", "--", "touch", str(self.dir / "ran"), MACHINE_GUARD_MIN_GB="1e9")
        self.assertEqual(r.returncode, 75)
        self.assertIn("not starting", r.stderr)
        self.assertFalse((self.dir / "ran").exists())

    def test_stops_the_job_when_the_drive_fills_up(self):
        start = time.monotonic()
        r = self.guard("run", "--", "sleep", "20", MACHINE_GUARD_STOP_GB="1e9")
        self.assertEqual(r.returncode, 75)
        self.assertIn("stopped", r.stderr)
        self.assertLess(time.monotonic() - start, 10)

    def test_a_crash_blocks_jobs_until_acknowledged_and_the_hook_says_so(self):
        self.crashed_job()
        r = self.guard("run", "--", "true")
        self.assertEqual(r.returncode, 75)
        self.assertIn("local-ci o/r@abc1234", r.stderr)
        out = json.loads(self.guard("hook", stdin="{}").stdout)
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("local-ci o/r@abc1234", context)
        self.assertIn("machine-guard ack", context)
        self.assertIn("Crashed during", out["systemMessage"])
        self.assertEqual(self.guard("check").returncode, 1)
        self.assertIn("acknowledged: local-ci o/r@abc1234", self.guard("ack").stdout)
        self.assertEqual(self.guard("run", "--", "true").returncode, 0)
        self.assertNotIn("local-ci o/r@abc1234", self.guard("hook", stdin="{}").stdout)

    def test_hook_gives_claude_the_specs_without_showing_the_user_anything(self):
        out = json.loads(self.guard("hook", stdin="{}").stdout)
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"This machine ({os.uname().nodename}): ", context)
        self.assertIn(f"{os.cpu_count()} threads", context)
        self.assertRegex(context, r"\d+\.\d GiB of memory")
        self.assertNotIn("systemMessage", out)

    def test_a_job_killed_in_this_boot_is_not_a_crash(self):
        self.crashed_job()
        self.assertEqual(self.guard("run", "--", "true", MACHINE_GUARD_BOOT_ID="boot-1").returncode, 0)
        self.assertEqual(list((self.dir / "state" / "running").iterdir()), [])

    def build(self, where, days_old, tag=True):
        d = self.dir / where
        (d / "debug").mkdir(parents=True)
        (d / "debug" / "big").write_bytes(b"x" * 1000)
        if tag:
            (d / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
        old = time.time() - days_old * 86400
        for p in [d / "debug" / "big", d / "debug", d]:
            os.utime(p, (old, old))
        return d

    def test_clean_deletes_only_stale_cargo_build_folders(self):
        stale = self.build("repos/a/target", 10)
        stale_win = self.build("win/.a/target-msvc", 10)
        fresh = self.build("repos/b/target", 0)
        untagged = self.build("repos/c/target", 10, tag=False)
        mine = self.build("repos/d/target", 10)
        dry = self.guard("clean", "--dry-run", cwd=self.dir / "repos" / "d")
        self.assertIn("would delete", dry.stderr)
        self.assertTrue(stale.exists())
        self.guard("clean", cwd=self.dir / "repos" / "d")
        self.assertFalse(stale.exists())
        self.assertFalse(stale_win.exists())
        for kept in (fresh, untagged, mine):
            self.assertTrue(kept.exists(), kept)

    def test_run_cleans_first_when_space_is_short(self):
        stale = self.build("repos/a/target", 10)
        self.assertEqual(self.guard("run", "--", "true", MACHINE_GUARD_CLEAN_GB="1e9").returncode, 0)
        self.assertFalse(stale.exists())
        stale = self.build("repos/a/target", 10)
        self.assertEqual(self.guard("run", "--", "true").returncode, 0)
        self.assertTrue(stale.exists())

    def test_run_cleans_every_time_by_default(self):
        stale = self.build("repos/a/target", 10)
        del self.env["MACHINE_GUARD_CLEAN_GB"]
        self.assertEqual(self.guard("run", "--", "true").returncode, 0)
        self.assertFalse(stale.exists())

    def test_clean_deletes_an_oversized_folder_once_idle(self):
        idle = self.build("repos/a/target", 0.5)
        busy = self.build("repos/b/target", 0.1)
        self.guard("clean")
        self.assertTrue(idle.exists())
        self.guard("clean", MACHINE_GUARD_MAX_GB="0")
        self.assertFalse(idle.exists())
        self.assertTrue(busy.exists())

    def test_clean_keeps_a_folder_a_program_runs_from(self):
        used = self.build("repos/a/target", 10)
        exe = used / "debug" / "sleep"
        shutil.copy(shutil.which("sleep"), exe)
        for p in [exe, used / "debug", used]:
            os.utime(p, (time.time() - 10 * 86400,) * 2)
        program = subprocess.Popen([exe, "30"])
        try:
            self.guard("clean")
            self.assertTrue(used.exists())
        finally:
            program.kill()
            program.wait()
        self.guard("clean")
        self.assertFalse(used.exists())

    def test_by_default_watches_home_and_finds_builds_kept_outside_repos(self):
        for name in ("MACHINE_GUARD_PATHS", "MACHINE_GUARD_BUILD_GLOBS"):
            del self.env[name]
        shared = self.build(".cache/claude-worktrees/a-target", 10)
        bench = self.build(".a/target-bench", 10)
        home = self.dir
        # A drive counts once: "/" unless home is on one of its own.
        watched = str(home) if os.stat(home).st_dev != os.stat("/").st_dev else "/"
        self.assertIn(f"{watched} ", self.guard("check", HOME=str(home)).stdout)
        self.guard("clean", HOME=str(home))
        self.assertFalse(shared.exists())
        self.assertFalse(bench.exists())

    def history(self):
        path = self.dir / "state" / "history.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [json.loads(line) for line in lines]

    def test_history_records_each_job_with_its_outcome(self):
        self.guard("run", "--label", "ok", "--", "true")
        self.guard("run", "--label", "bad", "--", "sh", "-c", "exit 3")
        self.guard("run", "--label", "full", "--", "true", MACHINE_GUARD_MIN_GB="1e9")
        self.guard("run", "--label", "filling", "--", "sleep", "20", MACHINE_GUARD_STOP_GB="1e9")
        self.guard("run", "--label", "missing", "--", str(self.dir / "no-such-command"))
        events = self.history()
        self.assertEqual([(e["label"], e["outcome"], e["exit"]) for e in events],
                         [("ok", "ok", 0), ("bad", "failed", 3), ("full", "refused", None),
                          ("filling", "stopped", -15), ("missing", "failed", 127)])
        self.assertEqual(len({e["id"] for e in events}), 5)
        for e in events:
            self.assertRegex(e["started"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertGreaterEqual(e["seconds"], 0)
            self.assertEqual(e["cwd"], os.getcwd())
        self.assertEqual(list((self.dir / "state" / "running").iterdir()), [])

    def test_history_logs_a_crash_once_and_the_refusals_it_causes(self):
        running = self.dir / "state" / "running"
        running.mkdir(parents=True)
        (running / "4242.json").write_text(json.dumps({
            "boot": "boot-1", "pid": 4242, "label": "build", "cwd": "/w",
            "started": "then", "t0": 1764000000}))
        self.guard("check")
        self.guard("hook", stdin="{}")
        self.guard("run", "--label", "next", "--", "true")
        self.guard("ack")
        self.guard("run", "--label", "next", "--", "true")
        self.assertEqual([(e["label"], e["outcome"]) for e in self.history()],
                         [("build", "crashed"), ("next", "refused"), ("next", "ok")])
        crash = self.history()[0]
        self.assertEqual((crash["id"], crash["started"], crash["seconds"]),
                         ("1764000000-4242", "2025-11-24T16:00:00Z", None))

    def test_history_logs_a_job_whose_guard_was_killed(self):
        self.crashed_job()
        self.guard("run", "--", "true", MACHINE_GUARD_BOOT_ID="boot-1")
        self.assertEqual([e["outcome"] for e in self.history()], ["killed", "ok"])

    def test_hook_warns_about_a_low_disk_and_never_fails(self):
        out = json.loads(self.guard("hook", MACHINE_GUARD_MIN_GB="1e9").stdout)
        self.assertIn("Low disk", out["systemMessage"])
        r = self.guard("hook", stdin="not json", MACHINE_GUARD_DIR="/proc/nope")
        self.assertEqual(r.returncode, 0)


class LocalCiPruneTest(unittest.TestCase):
    """`local-ci prune` against a bare origin, with a fake gh listing merged and open PRs."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.origin, self.repo, fake = self.tmp / "origin.git", self.tmp / "repo", self.tmp / "bin"
        self.merged, self.open = self.tmp / "merged", self.tmp / "open"
        self.merged.write_text("")
        self.open.write_text("")
        self.env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        self.git("init", "-q", "--bare", "-b", "main", self.origin, cwd=self.tmp)
        self.git("clone", "-q", self.origin, self.repo, cwd=self.tmp)
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        self.git("push", "-q", "-u", "origin", "main")
        self.git("remote", "set-head", "origin", "main")
        fake.mkdir()
        (fake / "gh").write_text(f"""#!/bin/sh
case "$*" in
	"repo view"*) echo org/repo main ;;
	*"--state merged"*) cat {self.merged} ;;
	*"--state open"*) cat {self.open} ;;
esac
""")
        (fake / "gh").chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *map(str, args)], cwd=cwd or self.repo, check=True,
                              capture_output=True, text=True, env=self.env).stdout.strip()

    def branch(self, name):
        """Push a one-commit branch, return to main, and return the branch's tip."""
        self.git("checkout", "-q", "-b", name, "main")
        self.git("commit", "-q", "--allow-empty", "-m", name)
        self.git("push", "-q", "origin", name)
        self.git("checkout", "-q", "main")
        return self.git("rev-parse", name)

    def heads(self):
        local = self.git("for-each-ref", "--format=%(refname:short)", "refs/heads").split()
        remote = self.git("ls-remote", "--heads", "origin").split()[1::2]
        return sorted(local), sorted(r.removeprefix("refs/heads/") for r in remote)

    def prune(self):
        r = subprocess.run([LOCAL_CI, "prune"], cwd=self.repo, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_only_branches_still_at_their_merged_head_are_deleted(self):
        done = self.branch("feat/done")
        moved = self.branch("feat/moved")
        self.branch("feat/open")
        # feat/moved got a commit after its PR merged: it holds new work.
        self.git("checkout", "-q", "feat/moved")
        self.git("commit", "-q", "--allow-empty", "-m", "after merge")
        self.git("push", "-q", "origin", "feat/moved")
        self.git("checkout", "-q", "main")
        self.merged.write_text(f"feat/done {done}\nfeat/moved {moved}\nmain {self.git('rev-parse', 'main')}\n")

        out = self.prune()
        self.assertEqual(self.heads(), (["feat/moved", "feat/open", "main"],
                                        ["feat/moved", "feat/open", "main"]))
        self.assertIn("deleted merged branch origin/feat/done", out)

    def test_branches_already_on_main_are_deleted_unless_a_pr_is_open(self):
        self.branch("feat/merged-in")
        self.branch("feat/reviewing")
        self.branch("feat/wip")
        # main takes in feat/merged-in and feat/reviewing (no squash), so both are on it.
        self.git("merge", "-q", "--no-edit", "feat/merged-in", "feat/reviewing")
        self.git("push", "-q", "origin", "main")
        self.git("branch", "stale", "main~1")  # local only, its commit is on main
        self.open.write_text("feat/reviewing\n")

        self.prune()
        self.assertEqual(self.heads(), (["feat/reviewing", "feat/wip", "main"],
                                        ["feat/reviewing", "feat/wip", "main"]))


class LocalCiAutopilotTest(unittest.TestCase):
    """`local-ci push` under autopilot queues the checks as a job instead of running them."""
    git = LocalCiPruneTest.git

    def setUp(self):
        LocalCiPruneTest.setUp(self)
        fake = self.tmp / "bin"
        self.statuses, self.ran = self.tmp / "statuses", self.tmp / "ran"
        (fake / "gh").write_text(f"""#!/bin/sh
case "$*" in
	"repo view"*) echo org/repo ;;
	"api -X POST"*) echo "$*" >>{self.statuses} ;;
esac
""")
        (fake / "local-ci").write_text(f"""#!/bin/sh
echo "$PWD $(git rev-parse HEAD) $LOCAL_CI_JOB" >>{self.ran}
""")
        (fake / "local-ci").chmod(0o755)
        (fake / "autopilot").symlink_to(TOOLKIT / "bin" / "autopilot")
        (fake / "systemd-run").write_text(f"#!/bin/sh\necho \"$@\" >{self.tmp / 'background'}\n")
        (fake / "systemd-run").chmod(0o755)
        self.env.update(HOME=str(self.tmp), AUTOPILOT_DIR=str(self.tmp / "ap"))
        self.git("checkout", "-q", "-b", "feat/x")
        (self.repo / ".local-ci").write_text("#!/bin/sh\n")
        (self.repo / ".local-ci").chmod(0o755)
        self.git("add", ".local-ci")
        self.git("commit", "-q", "-m", "x")
        self.sha = self.git("rev-parse", "HEAD")

    tearDown = LocalCiPruneTest.tearDown

    def push(self, **env):
        r = subprocess.run([LOCAL_CI, "push", "-q", "-u", "origin", "feat/x"], cwd=self.repo,
                           env={**self.env, **env}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def job(self):
        pending = list((self.tmp / "ap" / "jobs" / "pending").iterdir())
        self.assertEqual(len(pending), 1)
        return pending[0]

    def run_job(self, job):
        subprocess.run(["bash", job / "job.sh"], cwd=self.repo, env=self.env, check=True,
                       capture_output=True, text=True)
        return self.ran.read_text().split()

    def test_push_queues_a_job_that_checks_the_pushed_commit(self):
        out = self.push(CLAUDE_AUTOPILOT="1")
        job = self.job()
        self.assertEqual(job.name, f"{time.strftime('%Y-%m-%d')}-001-local-ci-{self.sha[:7]}")
        self.assertIn(f"as autopilot job {job.name}.", out)
        self.assertIn(f"Queued as autopilot job {job.name}", self.statuses.read_text())
        self.assertEqual(self.git("rev-parse", "origin/feat/x"), self.sha)
        # Still on the commit, clean: the checks run in place.
        self.assertEqual(self.run_job(job), [str(self.repo), self.sha, "1"])

    def test_the_job_uses_a_throwaway_worktree_once_the_checkout_moved_on(self):
        self.push(CLAUDE_AUTOPILOT="1")
        self.git("checkout", "-q", "main")   # the next session took another task
        wt = self.tmp / ".cache" / "claude-worktrees" / f"local-ci-repo-{self.sha[:12]}"
        self.assertEqual(self.run_job(self.job()), [str(wt), self.sha, "1"])
        self.assertFalse(wt.exists())
        self.assertNotIn(str(wt), self.git("worktree", "list"))

    def test_attended_push_runs_no_job(self):
        self.env.pop("CLAUDE_AUTOPILOT", None)
        out = self.push()
        self.assertIn("in the background", out)
        self.assertIn("LOCAL_CI_BACKGROUND=1", (self.tmp / "background").read_text())
        self.assertFalse((self.tmp / "ap" / "jobs" / "pending").exists())


class LocalCiRetryTest(unittest.TestCase):
    """A failed run of the checks is retried once; a pass on the retry is marked flaky."""
    git = LocalCiPruneTest.git

    def setUp(self):
        LocalCiPruneTest.setUp(self)
        fake = self.tmp / "bin"
        self.statuses, self.runs, self.out = self.tmp / "statuses", self.tmp / "runs", self.tmp / "out"
        self.out.mkdir()
        (fake / "gh").write_text(f"""#!/bin/sh
case "$*" in
	"repo view --json nameWithOwner,"*) echo org/repo main ;;
	"repo view"*) echo org/repo ;;
	"api -X POST"*) echo "$*" >>{self.statuses} ;;
	"api repos/"*) cat {self.tmp / "posted"} ;;
esac
""")
        (fake / "machine-guard").write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done; shift; exec "$@"\n')
        (fake / "machine-guard").chmod(0o755)
        self.env.update(HOME=str(self.tmp))
        self.git("checkout", "-q", "-b", "feat/x")
        # Fails its first FAILS runs (counted outside the tree), then passes.
        (self.repo / ".local-ci").write_text(
            f'#!/bin/sh\necho run >>{self.runs}\n[ "$(wc -l <{self.runs})" -gt "$FAILS" ] || exit 3\n')
        (self.repo / ".local-ci").chmod(0o755)
        self.git("add", ".local-ci")
        self.git("commit", "-q", "-m", "x")
        self.git("push", "-q", "-u", "origin", "feat/x")

    tearDown = LocalCiPruneTest.tearDown

    def local_ci(self, fails):
        # A foreground run, even when these tests run inside a background local-ci.
        env = {k: v for k, v in self.env.items() if k != "LOCAL_CI_BACKGROUND"}
        r = subprocess.run([LOCAL_CI], cwd=self.repo, capture_output=True, text=True,
                           env={**env, "FAILS": str(fails), "AUTOPILOT_OUT": str(self.out)})
        final = self.statuses.read_text().splitlines()[-1]
        return r, len(self.runs.read_text().split()), final

    def test_a_pass_is_not_retried(self):
        r, runs, final = self.local_ci(0)
        self.assertEqual((r.returncode, runs), (0, 1))
        self.assertIn("state=success", final)
        self.assertIn("description=Passed in", final)
        self.assertFalse((self.out / "note").exists())

    def test_a_pass_on_the_retry_is_success_marked_flaky(self):
        r, runs, final = self.local_ci(1)
        self.assertEqual((r.returncode, runs), (0, 2))
        self.assertIn("state=success", final)
        self.assertIn("description=Flaky: passed on retry", final)
        self.assertIn("the first run failed (exit 3)", final)
        self.assertIn("FLAKY", r.stderr)
        self.assertEqual((self.out / "note").read_text(), "flaky: the first run failed (exit 3)\n")
        # local-ci wait passes, and says so.
        (self.tmp / "posted").write_text("success Flaky: passed on retry in 0m0s\n")
        w = subprocess.run([LOCAL_CI, "wait"], cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(w.returncode, 0, w.stderr)
        self.assertIn("local-ci: Flaky: passed on retry", w.stderr)

    def test_failing_twice_fails(self):
        r, runs, final = self.local_ci(2)
        self.assertEqual((r.returncode, runs), (1, 2))
        self.assertIn("state=failure", final)
        self.assertIn("First run failed (exit 3); retrying", self.statuses.read_text())
        self.assertFalse((self.out / "note").exists())

    def log_lines(self):
        sha = self.git("rev-parse", "HEAD").strip()
        return (self.tmp / ".cache" / "local-ci" / "org" / "repo" / f"{sha}.log").read_text().splitlines()

    def test_a_foreground_log_ends_with_the_result_line(self):
        self.local_ci(0)
        self.assertRegex(self.log_lines()[-1], r"^local-ci: PASSED in \d+m\d+s$")

    def test_a_foreground_failure_log_ends_with_the_result_line(self):
        self.local_ci(2)
        self.assertRegex(self.log_lines()[-1], r"^local-ci: FAILED after \d+m\d+s \(exit 3\), log ")

    def test_a_background_log_has_the_result_line_once(self):
        # As `local-ci push` starts it: output appended to the log by systemd.
        sha = self.git("rev-parse", "HEAD").strip()
        log = self.tmp / ".cache" / "local-ci" / "org" / "repo" / f"{sha}.log"
        log.parent.mkdir(parents=True)
        with open(log, "a") as f:
            subprocess.run([LOCAL_CI], cwd=self.repo, stdout=f, stderr=f,
                           env={**self.env, "FAILS": "0", "LOCAL_CI_BACKGROUND": "1"})
        lines = self.log_lines()
        self.assertRegex(lines[-1], r"^local-ci: PASSED in \d+m\d+s$")
        self.assertEqual(sum(l.startswith("local-ci: PASSED") for l in lines), 1)


if __name__ == "__main__":
    unittest.main()
