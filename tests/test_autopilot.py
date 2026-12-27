"""Tests for bin/autopilot: limit decisions from recorded stream lines, and whole runs
against a fake `claude`. Run: python3 -m unittest discover -s tests"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from email import message_from_bytes, policy
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

AUTOPILOT = Path(__file__).resolve().parent.parent / "bin" / "autopilot"
sys.path.insert(0, str(AUTOPILOT.parent))
from autopilotlib import common, pacing, sessions, schedule, recovery, notify, service, screen  # noqa: E402

NOW = 1794770000
# Recorded from `claude -p ... --output-format stream-json --verbose` (2026-11-15).
RATE = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "allowed", "resetsAt": 1794783600, "rateLimitType": "five_hour",
    "overageStatus": "rejected", "overageDisabledReason": "org_level_disabled", "isUsingOverage": False,
    "unifiedWindows": {"five_hour": {"utilization": 0.55, "resetsAt": 1794783600, "status": "allowed"},
                       "seven_day": {"utilization": 0.34, "resetsAt": 1795233600, "status": "allowed"}}},
    "uuid": "66666666-7777-4888-9999-aaaaaaaaaaaa", "session_id": "11111111-2222-4333-8444-555555555555"}
INIT = {"type": "system", "subtype": "init", "session_id": "11111111-2222-4333-8444-555555555555"}
RESULT = {"type": "result", "subtype": "success", "is_error": False, "terminal_reason": "completed",
          "total_cost_usd": 0.1074, "session_id": "11111111-2222-4333-8444-555555555555"}

# Recorded from an autopilot session on 2026-12-21, after the login expired.
SIGNED_OUT = [INIT, {"type": "assistant", "error": "authentication_failed", "is_api_error_message": True,
                     "message": {"model": "<synthetic>", "content": []}},
              {**RESULT, "is_error": True, "terminal_reason": "api_error", "total_cost_usd": 0,
               "result": "Failed to authenticate: this login reached its time limit and cannot be renewed."}]


def rate(five=0.55, week=0.34, status="allowed", five_reset=1794783600, week_reset=1795233600):
    e = json.loads(json.dumps(RATE))
    info = e["rate_limit_info"]
    info["status"], info["resetsAt"] = status, five_reset
    info["unifiedWindows"]["five_hour"].update(utilization=five, status=status, resetsAt=five_reset)
    info["unifiedWindows"]["seven_day"].update(utilization=week, resetsAt=week_reset)
    return e


def lines(*events):
    return [json.dumps(e) for e in events] + ["not json: a stderr line"]


class LimitTest(unittest.TestCase):
    def test_recorded_stream_is_parsed(self):
        s = sessions.parse_stream(lines(INIT, RATE, RESULT))
        self.assertEqual(s["session_id"], "11111111-2222-4333-8444-555555555555")
        self.assertEqual(s["limits"]["five_hour"], {"utilization": 0.55, "resetsAt": 1794783600, "status": "allowed"})
        self.assertEqual(s["limits"]["seven_day"]["utilization"], 0.34)
        self.assertFalse(s["result"]["is_error"])

    def test_go_below_the_threshold(self):
        self.assertEqual(pacing.limit_action(sessions.parse_stream(lines(RATE))["limits"], NOW), ("go", None))
        self.assertEqual(pacing.limit_action({}, NOW), ("go", None))

    def test_five_hour_at_90_percent_waits_until_the_reset(self):
        limits = sessions.parse_stream(lines(rate(five=0.9)))["limits"]
        self.assertEqual(pacing.limit_action(limits, NOW), ("wait", 1794783600 + 60))

    def test_a_window_that_already_reset_does_not_wait(self):
        limits = sessions.parse_stream(lines(rate(five=0.97)))["limits"]
        self.assertEqual(pacing.limit_action(limits, 1794783601), ("go", None))

    def test_weekly_at_90_percent_stops_the_run(self):
        action, reason = pacing.limit_action(sessions.parse_stream(lines(rate(week=0.92)))["limits"], NOW)
        self.assertEqual(action, "stop")
        self.assertTrue(reason.startswith("weekly limit at 92%, resets "), reason)

    def test_day_pace_divides_whats_left_by_the_days_left(self):
        reset = NOW + 7 * 86400
        p = pacing.day_pace(0.0, reset, NOW)   # a fresh week: 90% over 7 days
        self.assertEqual(p["until"], NOW + 86400)
        self.assertAlmostEqual(p["allowed"], 0.9 / 7)
        p = pacing.day_pace(0.30, reset, NOW + 4.5 * 86400)   # 2.5 days left: today counts as one
        self.assertEqual(p["until"], reset - 2 * 86400)
        self.assertAlmostEqual(p["allowed"], 0.30 + 0.60 / 3)
        self.assertAlmostEqual(pacing.day_pace(0.30, reset, reset - 10)["allowed"], 0.90)   # the last day: all of it
        self.assertAlmostEqual(pacing.day_pace(0.95, reset, NOW)["allowed"], 0.95)   # nothing left

    def test_over_todays_pace_waits_for_the_next_day(self):
        week_reset = 1795233600   # 463600 s after NOW: 6 days left
        limits = lambda week: sessions.parse_stream(lines(rate(week=week)))["limits"]
        pace = pacing.day_pace(0.34, week_reset, NOW)
        self.assertAlmostEqual(pace["allowed"], 0.34 + 0.56 / 6)
        self.assertEqual(pacing.limit_action(limits(0.43), NOW, pace), ("go", None))
        action, (until, reason) = pacing.limit_action(limits(0.44), NOW, pace)
        self.assertEqual(action, "pace")
        self.assertEqual(until, week_reset - 5 * 86400 + 60)
        self.assertEqual(reason, "today's share of the week is used (week at 44%, today's pace 43%)")
        self.assertEqual(pacing.limit_action(limits(0.44), pace["until"] + 1, pace), ("go", None))   # the next day
        self.assertEqual(pacing.limit_action(limits(0.44), NOW, None), ("go", None))   # no pace yet
        other_week = dict(pace, resetsAt=week_reset + 7 * 86400)
        self.assertEqual(pacing.limit_action(limits(0.44), NOW, other_week), ("go", None))

    def test_limit_wait_waits_out_the_week_instead_of_stopping(self):
        week = {"seven_day": {"utilization": 0.95, "resetsAt": NOW + 86400}}
        until, why = pacing.limit_wait(week, NOW)
        self.assertEqual(until, NOW + 86400 + 60)
        self.assertTrue(why.startswith("weekly limit at 95%"))
        paced = {"seven_day": {"utilization": 0.65, "resetsAt": NOW + 3 * 86400}}
        until, why = pacing.limit_wait(paced, NOW, pacing.day_pace(0.50, NOW + 3 * 86400, NOW))
        self.assertEqual(until, NOW + 86400 + 60)
        self.assertTrue(why.startswith("today's share of the week is used"))
        five = {"five_hour": {"utilization": 0.95, "resetsAt": NOW + 600}}
        self.assertEqual(pacing.limit_wait(five, NOW), (NOW + 660, ""))
        self.assertIsNone(pacing.limit_wait({"five_hour": {"utilization": 0.2}}, NOW))

    def test_choose_the_first_picked_repo_with_work(self):
        work, done = ((H1, None, None), 0, (0, [])), ((None, None, None), 0, (0, []))
        keys = {"/a": done, "/b": work, "/c": work}
        self.assertEqual(schedule.choose(["/a", "/b", "/c"], keys, {}),
                         ("/b", {"/a": "done: nothing left", "/c": "queued"}))
        # /b stopped and nothing changed since: /c is next; /b keeps its last result.
        self.assertEqual(schedule.choose(["/a", "/b", "/c"], keys, {"/b": work}),
                         ("/c", {"/a": "done: nothing left", "/b": None}))
        # Its handoff changed: /b is taken again, first in pick order.
        moved = {**keys, "/b": ((H2, None, None), 0, (0, []))}
        self.assertEqual(schedule.choose(["/a", "/b", "/c"], moved, {"/b": work})[0], "/b")
        self.assertEqual(schedule.choose([], {}, {}), (None, {}))

    def test_choose_takes_turns_like_a_merge_queue(self):
        new = ((H1, None, None), 0, (0, []))
        ready = ((H1, None, "- PR #3 (x)\n"), 1, (1, []))
        checks = ((H1, None, "- PR #4 (y)\n"), 0, (0, ["2026-11-26-001-local-ci-ab12cd3"]))
        picked = ["/a", "/b", "/c"]
        # Round-robin: the repo whose last turn is oldest goes first, then pick order.
        keys = {p: new for p in picked}
        self.assertEqual(schedule.choose(picked, keys, {}, {"/a": 1})[0], "/b")
        self.assertEqual(schedule.choose(picked, keys, {}, {"/a": 1, "/b": 2})[0], "/c")
        self.assertEqual(schedule.choose(picked, keys, {}, {"/a": 4, "/b": 2, "/c": 3})[0], "/b")
        # A night task to resume (a PR to merge or fix) goes before a new task, whoever went last.
        keys = {"/a": new, "/b": new, "/c": ready}
        self.assertEqual(schedule.choose(picked, keys, {}, {"/c": 9}), ("/c", {"/a": "queued", "/b": "queued"}))
        # A session cut off by the plan limit goes before both.
        self.assertEqual(schedule.choose(picked, keys, {}, {"/a": 1}, {"/b"})[0], "/b")
        # One open PR per repo: while its checks are pending, the repo takes no new task.
        keys = {"/a": checks, "/b": new, "/c": new}
        self.assertEqual(schedule.choose(picked, keys, {}, {"/b": 1, "/c": 2}),
                         ("/b", {"/a": "waiting: its PR's checks (2026-11-26-001-local-ci-ab12cd3)", "/c": "queued"}))
        self.assertEqual(schedule.choose(["/a"], {"/a": checks}, {}),
                         (None, {"/a": "waiting: its PR's checks (2026-11-26-001-local-ci-ab12cd3)"}))

    def test_a_prs_checks_run_before_other_jobs(self):
        names = [Path(n) for n in ("2026-11-26-001-bench", "2026-11-26-002-local-ci-ab12cd3", "2026-11-26-003-vm",
                                   "2026-11-26-004-local-ci-ef34ab5")]
        self.assertEqual([p.name for p in schedule.job_order(names)],
                         ["2026-11-26-002-local-ci-ab12cd3", "2026-11-26-004-local-ci-ef34ab5",
                          "2026-11-26-001-bench", "2026-11-26-003-vm"])

    def test_the_unit_runs_at_boot_and_restarts_after_a_crash(self):
        text = service.unit_text("/usr/bin/python3", "/t/bin/autopilot", "/usr/bin:/bin", "/c/background.log",
                            [("AUTOPILOT_MODEL", "opus")])
        for line in ('ExecStart="/usr/bin/python3" "/t/bin/autopilot" run', 'Environment="PATH=/usr/bin:/bin"',
                     'Environment="AUTOPILOT_MODEL=opus"', "Restart=on-failure",
                     "NoNewPrivileges=yes", "StandardOutput=append:/c/background.log", "WantedBy=default.target"):
            self.assertIn(line + "\n", text)
        self.assertIn("getent hosts api.anthropic.com", text)

    def test_a_refused_session_is_cut_off_and_waits(self):
        refused = sessions.parse_stream(lines(INIT, rate(five=1.0, status="rejected"),
                                        {**RESULT, "is_error": True, "subtype": "error_during_execution"}))
        self.assertTrue(sessions.cut_off(refused))
        self.assertEqual(sessions.outcome(("h", None), ("h", None), refused), "resume")
        self.assertEqual(pacing.limit_action(refused["limits"], NOW), ("wait", 1794783600 + 60))
        # Killed by the limit before any result line.
        self.assertTrue(sessions.cut_off(sessions.parse_stream(lines(INIT, rate(status="rejected")))))

    def test_a_session_pauses_once_the_5_hour_window_reaches_the_threshold(self):
        at = lambda five, **kw: sessions.parse_stream(lines(INIT, rate(five=five, **kw)))["limits"]
        self.assertFalse(pacing.pause_now(at(0.89), NOW))
        self.assertTrue(pacing.pause_now(at(0.90), NOW))
        self.assertFalse(pacing.pause_now(at(0.95, five_reset=NOW - 1), NOW))   # already reset
        self.assertFalse(pacing.pause_now(at(0.5, week=0.95), NOW))   # the week lets it finish
        paused = {**sessions.parse_stream(lines(INIT, rate(five=0.91))), "paused": True}
        self.assertEqual(sessions.outcome(("h", None, None), ("h", None, None), paused, moved=False), "resume")

    def test_a_finished_session_is_never_cut_off(self):
        self.assertFalse(sessions.cut_off(sessions.parse_stream(lines(INIT, rate(five=0.99), RESULT))))
        self.assertFalse(sessions.cut_off(sessions.parse_stream(lines(INIT))))  # crashed, but not the limit

    def test_outcome_of_a_finished_session(self):
        done = sessions.parse_stream(lines(INIT, RATE, RESULT))
        self.assertEqual(sessions.outcome(("a", None), (None, None), done), "done: nothing left")
        self.assertEqual(sessions.outcome(("a", "- t\n"), (None, "- t\nnote\n"), done), "next")  # a later task left
        self.assertEqual(sessions.outcome(("a", None), ("b\nBlocked: which size?\n", None), done), "blocked: which size?")
        self.assertEqual(sessions.outcome(("a", "- t\n"), ("a", "- t\n"), done, moved=False),
                         "stopped: the session changed neither the handoff, the later tasks nor the night tasks")
        self.assertEqual(sessions.outcome(("a", "- t\n- u\n"), ("a", "- t\n"), done), "next")
        self.assertEqual(sessions.outcome(("a", None), ("b", None), done), "next")

    def test_a_session_with_nothing_to_do_says_why(self):
        # A real session 3: nothing doable, its reply ended with a Blocked line.
        said = sessions.parse_stream(lines(INIT, RATE, {**RESULT, "result":
            "Nothing is ready.\n\n- **Night queue:** jobs pending\n\n"
            "**Blocked:** nothing is ready until nightq runs jobs 006-009.\n\nI saved no handoff."}))
        same = (None, "- t\n", "- x\n")
        self.assertEqual(sessions.reply_blocked(said), "nothing is ready until nightq runs jobs 006-009.")
        self.assertEqual(sessions.outcome(same, same, said, moved=False),
                         "stopped, nothing it could do: nothing is ready until nightq runs jobs 006-009.")
        self.assertEqual(sessions.outcome(("a", None), ("b", None), said, moved=False, still=2),
                         "stopped: 3 session(s) in a row without a commit (no git ref moved): "
                         "nothing is ready until nightq runs jobs 006-009.")
        # A Blocked line in the reply never stops a session that made progress.
        self.assertEqual(sessions.outcome(same, same, said, moved=True), "next")
        self.assertEqual(sessions.reply_blocked(sessions.parse_stream(lines(INIT, RESULT))), "")

    def test_each_line_kind_has_one_strict_parser(self):
        h = common.handoff
        # Blocked lines: the form, and drift that still blocks but is flagged.
        self.assertEqual(h.blocked_line("Blocked: which size?"), ("which size?", ""))
        for line in ("**Blocked:** which size?", "- blocked: which size?", "Blocked (2026-11-28): which size?",
                     "**Blocked**: which size?", "BLOCKED: which size?"):
            with self.subTest(line=line):
                q, problem = h.blocked_line(line)
                self.assertEqual(q, "which size?")
                self.assertIn("write it 'Blocked: which size?…' at the start of the line", problem)
        self.assertEqual(h.blocked_line("Blocked:"), ("(no question given)",
                                                     "an empty Blocked line: write the question for the owner"))
        for line in ("State: was blocked: no more", "I was blocked: no", "Blocked on nothing", ""):
            self.assertEqual(h.blocked_line(line), (None, ""), line)
        self.assertEqual(h.blocked("Goal: g\n**Blocked:** which size?\n"), "which size?")
        # Later lines.
        self.assertEqual(h.later_line("- terrain"), (True, "", ""))
        self.assertEqual(h.later_line("- [needs the app running] shots"), (True, "the app running", ""))
        self.assertEqual(h.later_line("- [NEEDS: owner] delete"), (True, "owner", ""))
        self.assertEqual(h.later_line("- [needs] x"), (True, "?", "an empty [needs] tag: say what it needs"))
        for line in ("- [need owner] x", "- (needs owner) x", "- delete the builds [needs owner]"):
            self.assertEqual(h.later_line(line), (True, "owner", "a needs tag is written '- [needs <what>] task', "
                                                                 "first thing on the line"), line)
        for line in ("* terrain", "1. terrain", "  - terrain", "-terrain"):
            self.assertEqual(h.later_line(line), (False, "", "not a '- ' line, so no reader sees it"), line)
        self.assertEqual(h.later_line("# heading"), (False, "", ""))
        self.assertEqual(h.open_later("- a\n- [need owner] b\n* c\n"), ["- a"])
        self.assertEqual(h.count_later("- a\n- [need owner] b\n* c\n\n"), 2)
        # Night lines.
        ok = "- PR #12 (feat/x): job 2026-11-26-003-local-ci-ab12cd3; passed → merge"
        self.assertEqual(h.night_line(ok), (True, ["2026-11-26-003-local-ci-ab12cd3"], ""))
        self.assertEqual(h.night_line("- read it (2026-11-16-001-bench, 2026-11-16-002-x)."),
                         (True, ["2026-11-16-001-bench", "2026-11-16-002-x"], ""))
        self.assertEqual(h.night_line("- PR #12: merge once its checks pass"),
                         (True, [], "names no job ID (YYYY-MM-DD-NNN-name), so it can never be ready"))
        self.assertEqual(h.night_line("- read job 2026-11-26-3-bench"),
                         (True, [], "'2026-11-26-3-bench' isn't a job ID (YYYY-MM-DD-NNN-name, as `autopilot add` prints it)"))
        self.assertEqual(h.night_line("* read 2026-11-26-003-bench"), (False, [], "not a '- ' line, so no reader sees it"))
        self.assertEqual(h.night_line(""), (False, [], ""))

    def test_malformed_lines_are_flagged_and_never_ready(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        path = home / "r.md"
        with mock.patch.object(common.handoff, "ROOT", home):
            path.with_name("r.night.md").write_text("- PR #3: merge once checks pass\n")
            path.with_name("r.later.md").write_text("- one\n* two\n")
            self.assertEqual(common.handoff.night_tasks(path), [
                ("- PR #3: merge once checks pass", "malformed: names no job ID (YYYY-MM-DD-NNN-name), so it can never be ready")])
            self.assertEqual(schedule.night_ready(path), 0)
            self.assertEqual(common.handoff.file_problems(path), [
                "later file line 2: not a '- ' line, so no reader sees it: * two",
                "night file line 1: names no job ID (YYYY-MM-DD-NNN-name), so it can never be ready: "
                "- PR #3: merge once checks pass"])

    def test_night_tasks_and_commits_count_as_progress(self):
        done = sessions.parse_stream(lines(INIT, RATE, RESULT))
        # A real session: it merged a night task's PR and removed its line, leaving
        # the handoff (none) and the 42 later tasks as they were. That is progress, not a stop.
        before, after = (None, "- t\n", "- #76\n- #79\n"), (None, "- t\n", "- #79\n")
        self.assertEqual(sessions.outcome(before, after, done, moved=True), "next")
        self.assertEqual(sessions.outcome(before, after, done, moved=False), "next")
        # Files untouched but a ref moved (a commit, a tag): progress too.
        self.assertEqual(sessions.outcome(before, before, done, moved=True), "next")
        # A ready night task keeps a repo with nothing else from being done; a waiting one doesn't.
        self.assertIsNone(sessions.standing((None, None, "- x\n"), ready=1))
        self.assertEqual(sessions.standing((None, None, "- x\n"), ready=0), "done: nothing left")
        self.assertEqual(sessions.outcome((None, None, "- x\n- y\n"), (None, None, "- y\n"), done, ready=1), "next")

    def test_tagged_later_tasks_are_not_work_and_untagged_ones_check_a_stop(self):
        tagged, mixed = "- [needs the app running] shots\n- [NEEDS owner] delete\n", "- [needs owner] x\n- RE: terrain\n"
        self.assertEqual(sessions.standing((None, tagged, None)), "waiting on you: 2 later tasks, each tagged [needs …]")
        self.assertIsNone(sessions.standing((None, tagged, None), ready=1))
        self.assertIsNone(sessions.standing((None, mixed, None)))
        self.assertIsNone(sessions.standing(("h", tagged, None)))   # a handoff is always work
        # A session that did nothing with no handoff, while untagged tasks remain, is checked.
        same = (None, mixed, None)
        self.assertEqual(sessions.challenge(same, same, moved=False), ["- RE: terrain"])
        self.assertEqual(sessions.challenge(same, same, moved=True), [])
        self.assertEqual(sessions.challenge(same, (None, tagged, None), moved=False), [])   # it tagged them
        self.assertEqual(sessions.challenge(("h", mixed, None), ("h", mixed, None), moved=False), [])
        self.assertEqual(sessions.challenge((None, tagged, None), (None, tagged, None), moved=False), [])
        prompt = sessions.challenge_prompt(["- RE: terrain"])
        self.assertTrue(prompt.startswith("continue\n\nThe previous autopilot session"))
        self.assertIn("unattended:\n- RE: terrain\nTake the first one", prompt)

    def test_sessions_that_move_no_git_ref_stop_the_repo(self):
        done = sessions.parse_stream(lines(INIT, RATE, RESULT))
        self.assertEqual(sessions.outcome(("a", None), ("b", None), done, moved=False, still=1), "next")
        self.assertEqual(sessions.outcome(("a", None), ("b", None), done, moved=False, still=2),
                         "stopped: 3 session(s) in a row without a commit (no git ref moved)")
        self.assertEqual(sessions.outcome(("a", None), ("b", None), done, moved=True, still=2), "next")
        # Finishing or blocking still wins: a last session needn't commit.
        self.assertEqual(sessions.outcome(("a", None), (None, None), done, moved=False, still=5), "done: nothing left")


def assistant(*calls):
    return {"type": "assistant", "session_id": "s", "message": {"content": [
        {"type": "thinking", "thinking": "..."}, *({"type": "tool_use", "name": n, "input": i} for n, i in calls)]}}


class NotifyTest(unittest.TestCase):
    def test_settings_skip_comments_and_quotes(self):
        self.assertEqual(notify.notify_settings("# how to reach me\nTELEGRAM_CHAT_ID=42\n\nEMAIL_TO='me+autopilot@gmail.com'\nnot a line\n"),
                         {"TELEGRAM_CHAT_ID": "42", "EMAIL_TO": "me+autopilot@gmail.com"})
        self.assertEqual(notify.notify_settings(None), {})

    def test_digest_is_the_sessions_in_all_what_changed_a_summary_and_the_logs(self):
        rec = {"key": "o/r", "next": "step two", "said": "Done; asked about the size.\nBlocked: which size?",
               "sessions": [{"n": 1, "started": NOW, "ended": NOW + 90, "cost": 0.5, "result": "next", "merged": ["5"]},
                            {"n": 2, "started": NOW + 90, "ended": NOW + 150, "cost": None, "result": "blocked: which size?"}]}
        fields = notify.digest(rec, "blocked: which size?", "blocked", NOW + 200, "Added the box; it waits on its size.",
                               "A box was added.", "/runs/x")
        line, subject, body = notify.message({}, "digest", fields)
        self.assertEqual(line, "o/r: blocked")
        self.assertEqual(subject, "o/r: blocked: which size?")
        self.assertEqual(body, "2 sessions, 2m30s, $0.50\n\nWhat changed: A box was added.\n\n"
                               "In short: Added the box; it waits on its size.\n\nLogs: /runs/x\n")
        # No logs: the Logs line is left out.
        self.assertEqual(notify.message({}, "digest", {**fields, "logs": ""})[2],
                         "2 sessions, 2m30s, $0.50\n\nWhat changed: A box was added.\n\n"
                         "In short: Added the box; it waits on its size.\n")

    def test_notify_env_sets_the_wording(self):
        fields = notify.digest({"key": "o/r", "sessions": []}, "done", "done", NOW, "Made it.", "A box.", None)
        cfg = notify.notify_settings("EMAIL_SUBJECT=[autopilot] {repo} is {status}\n"
                                     "EMAIL_BODY='{summary}\\n\\nChanged: {changed}\\nLogs: {logs}\\n{typo}'\n"
                                     "TELEGRAM_TEXT=✅ {repo}\n")
        self.assertEqual(notify.message(cfg, "digest", fields),
                         ("✅ o/r", "[autopilot] o/r is done", "Made it.\n\nChanged: A box.\n{typo}\n"))
        alert = notify.alert("run stopped", "run stopped: low disk", ["a", "b"], "/runs/x")
        self.assertEqual(notify.message({}, "alert", alert),
                         ("run stopped", "run stopped: low disk", "run stopped: low disk\n\na\nb\n\nLogs: /runs/x\n"))
        self.assertEqual(notify.message({"ALERT_TELEGRAM": "🛑 {what}", "ALERT_SUBJECT": "{what}\\nsecond"}, "alert", alert)[:2],
                         ("🛑 run stopped: low disk", "run stopped: low disk second"))
        self.assertEqual(notify.render(notify.template({}, "TELEGRAM_EMAILED"), {"text": "x"}), "x\n\ndigest in email")

    def test_without_the_summary_call_the_digest_says_it_from_git_and_the_reply(self):
        ch = {"commits": ["feat: a box (#5)", "fix: its lid (#6)"], "files": ["A\tbox.py", "M\tREADME.md", "D\told.py"],
              "stat": "3 files changed"}
        self.assertEqual(notify.plain_changes(ch), "2 commit(s): feat: a box (#5); fix: its lid (#6). "
                                               "1 file(s) added, 1 file(s) deleted, 1 file(s) changed.")
        self.assertEqual(notify.plain_changes({"commits": [], "files": [], "stat": ""}), "Nothing reached the default branch.")
        with mock.patch.dict(os.environ, {"AUTOPILOT_SUMMARY_CLAUDE": "false"}):
            self.assertEqual(notify.summarize("o/r", "done", ch, "Made the box. Then the lid."),
                             ("Made the box.", notify.plain_changes(ch)))
            self.assertEqual(notify.summarize("o/r", "done", ch, ""), ("done", notify.plain_changes(ch)))

    def test_the_summary_call_writes_both_lines_from_the_changes(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        fake = d / "claude"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/args"\n'
                        'echo \'{"result": "SUMMARY: Made a box.\\nCHANGED: A box was added and the old one removed."}\'\n')
        fake.chmod(0o755)
        ch = {"commits": ["feat: a box (#5)"], "files": ["A\tbox.py", "D\told.py"], "stat": ""}
        # STATE, the call's folder, is missing on a machine that never ran autopilot.
        with mock.patch.dict(os.environ, {"AUTOPILOT_SUMMARY_CLAUDE": str(fake)}), mock.patch.object(notify, "STATE", d):
            self.assertEqual(notify.summarize("o/r", "done", ch, "Made a box."),
                             ("Made a box.", "A box was added and the old one removed."))
        args = (d / "args").read_text()
        self.assertIn("feat: a box (#5)\n", args)
        self.assertIn("A\tbox.py\n", args)
        self.assertIn("--no-session-persistence\n", args)


class ViewTest(unittest.TestCase):
    def test_doing_is_the_last_tool_call_in_a_few_words(self):
        self.assertEqual(sessions.doing(lines(INIT, assistant(("Bash", {"command": "local-ci", "description": "Run local CI"})))),
                         "Run local CI")
        self.assertEqual(sessions.doing(lines(assistant(("Read", {"file_path": "/a/b/view.rs"}),
                                                  ("Edit", {"file_path": "/a/b/main.rs"})))), "Edit main.rs")
        self.assertEqual(sessions.doing(lines(assistant(("Grep", {"pattern": "sky"})))), "Grep sky")
        self.assertEqual(sessions.doing(lines(assistant(("TodoWrite", {"todos": []})))), "TodoWrite")
        self.assertIsNone(sessions.doing(lines(INIT, RATE, RESULT)))

    def test_duration(self):
        self.assertEqual([common.duration(x) for x in (0, 45, 125, 4320, 36000)], ["0s", "45s", "2m05s", "1h12m", "10h00m"])

    def status(self, **kw):
        t0 = NOW - 4320
        st = {"pid": 1, "started": t0, "ended": None, "waiting_until": None, "stopping": None, "stopped": None,
              "limits": {"five_hour": {"utilization": 0.29}, "seven_day": {"utilization": 0.47}},
              "repos": [
                  {"key": "acme/done", "result": "done: nothing left", "next": None, "sessions": [
                      {"n": 1, "started": t0, "ended": t0 + 600, "cost": 1.5, "result": "next", "doing": None},
                      {"n": 2, "started": t0 + 600, "ended": t0 + 900, "cost": 0.5, "result": "done: nothing left",
                       "doing": None}]},
                  {"key": "acme/decoder", "result": None, "next": None, "sessions": [
                      {"n": 1, "started": t0 + 900, "ended": t0 + 3177, "cost": 2.96, "result": "next", "doing": None},
                      {"n": 2, "started": NOW - 1264, "ended": None, "cost": None, "result": None,
                       "doing": "Run local CI on the PR head"}]},
                  {"key": "acme/later", "result": None, "next": None, "sessions": []}]}
        st.update(kw)
        return st

    def test_the_heartbeat_shows_alive_or_stale(self):
        self.assertEqual(screen.render(self.status(), NOW, beat=NOW - 20)[0], "autopilot  running 1h12m  alive  $4.96")
        self.assertIn("  stale: no heartbeat for 5m00s  ", screen.render(self.status(), NOW, beat=NOW - 300)[0])
        self.assertNotIn("alive", screen.render(self.status(), NOW)[0])   # an older run writes none
        self.assertIsNone(recovery.beat_state(None, NOW))

    def test_a_run_without_an_end_crashed(self):
        self.assertIsNone(recovery.crashed(None))
        self.assertIsNone(recovery.crashed({"started": NOW, "ended": NOW + 5}))
        self.assertEqual(recovery.crashed({"started": NOW, "ended": None, "beat": NOW + 600}),
                         f"the run started {common.clock(NOW)} ended without stopping (last heartbeat {common.clock(NOW + 600)})")
        out = screen.render(self.status(recovered=["the run started x ended without stopping", "acme/x: git fsck ok"]), NOW)
        self.assertIn("recovered: acme/x: git fsck ok", out)

    def test_leftover_worktrees_are_all_but_the_main_one(self):
        porcelain = ("worktree /r\nHEAD abc\nbranch refs/heads/main\n\n"
                     "worktree /w/feat\nHEAD def\nbranch refs/heads/feat/x\n\n"
                     "worktree /w/gone\nHEAD 123\ndetached\nprunable gitdir file points to non-existent location\n\n"
                     "worktree /w/held\nHEAD 456\ndetached\nlocked\n")
        self.assertEqual(recovery.leftover_worktrees(porcelain), [("/w/feat", ""), ("/w/gone", "prunable"), ("/w/held", "locked")])
        self.assertEqual(recovery.leftover_worktrees("worktree /r\nHEAD abc\nbranch refs/heads/main\n"), [])
        self.assertIn("- /w/gone (prunable)\n", recovery.recovery_prompt([("/w/feat", ""), ("/w/gone", "prunable")]))

    def test_the_view_shows_todays_pace(self):
        out = screen.render(self.status(pace={"resetsAt": NOW + 86400, "until": NOW + 86400, "base": 0.40, "allowed": 0.52}), NOW)
        self.assertEqual(out[1], "plan  5h 29%  week 47%, pace 52%")

    def test_running_view_across_repos(self):
        self.assertEqual(screen.render(self.status(), NOW), [
            "autopilot  running 1h12m  $4.96",
            "plan  5h 29%  week 47%",
            "",
            "acme/done  2 sessions  15m00s  $2.00  done: nothing left",
            "acme/decoder",
            "   1  37m57s  $2.96  next",
            "   2  21m04s         Run local CI on the PR head",
            "acme/later  queued",
            "",
            "a pick  q leave"])

    def test_stopping_waiting_and_narrow(self):
        out = screen.render(self.status(stopping="wait until Sat 12:00: weekly limit at 91%"), NOW)
        self.assertEqual(out[2], "after this session: wait until Sat 12:00: weekly limit at 91%")
        self.assertEqual(screen.render(self.status(), NOW, stop_asked=True)[2], "after this session: stop (autopilot stop)")
        self.assertTrue(screen.render(self.status(waiting_until=NOW + 60), NOW)[2].startswith("waiting for the plan limit until "))
        out = screen.render(self.status(waiting_until=NOW + 60, waiting_why="weekly limit at 95%"), NOW)
        self.assertTrue(out[2].endswith(": weekly limit at 95%"))
        self.assertEqual(screen.render(self.status(idle=True), NOW)[2],
                         "waiting for work: a picked repo's handoff or tasks, or a job")
        self.assertTrue(all(len(l) <= 29 for l in screen.render(self.status(), NOW, width=30)))

    def test_the_running_job_and_the_queue(self):
        out = screen.render(self.status(job={"id": "2026-11-26-001-bench", "key": "acme/decoder", "started": NOW - 75},
                                    jobs_pending=2), NOW)
        self.assertEqual(out[2], "job 2026-11-26-001-bench  acme/decoder  1m15s")
        self.assertEqual(out[-4:-2], ["", "2 jobs pending"])
        out = screen.render(self.status(jobs_pending=1, waiting_build="cargo"), NOW)
        self.assertEqual(out[2], "waiting for a build to end (cargo): the next job is a timing job")
        self.assertIn("1 job pending", out)
        self.assertEqual(screen.idle_lines([], pending=3), [
            "autopilot  not running", "", "no repos picked (a to pick)", "", "3 jobs pending", "",
            "a pick  s start  q quit"])

    def test_unpicked_repo_and_last_stop(self):
        st = self.status()
        st["repos"][0]["picked"] = False
        self.assertEqual(screen.render(st, NOW)[3], "acme/done  2 sessions  15m00s  $2.00  done: nothing left  (unpicked)")
        self.assertEqual(screen.idle_lines([], stopped="machine-guard: low disk")[:2],
                         ["autopilot  not running", "stopped: machine-guard: low disk"])

    def test_idle_screen(self):
        self.assertEqual(screen.idle_lines([("acme/decoder", "ready"), ("acme/x", "blocked: which size?")]), [
            "autopilot  not running", "", "acme/decoder  ready", "acme/x  blocked: which size?", "",
            "a pick  s start  q quit"])
        self.assertEqual(screen.idle_lines([]), [
            "autopilot  not running", "", "no repos picked (a to pick)", "", "a pick  q quit"])

    def test_pick_list(self):
        cands = [("a/one", "/o/a/one", "ready"), ("a/two", "/o/a/two", "3 later tasks"), ("b/three", "/o/b/three", "ready")]
        picked, cursor = [], 0
        for key in (b"j", b"j", b" ", b"\x1b[A", b"\x1b[A", b" "):   # pick three, then one
            picked, cursor, done = screen.pick_key(key, cands, picked, cursor)
            self.assertFalse(done)
        self.assertEqual((picked, cursor), (["/o/b/three", "/o/a/one"], 0))
        self.assertEqual(screen.picker_lines(cands, picked, cursor), [
            "pick repos for the run  2 picked", "",
            ">  [2] a/one  ready", "   [ ] a/two  3 later tasks", "   [1] b/three  ready",
            "", "up/down or j/k move  space pick  enter done"])
        picked, cursor, _ = screen.pick_key(b"\x1b[A", cands, picked, cursor)   # wraps to the last
        picked, cursor, _ = screen.pick_key(b" ", cands, picked, cursor)         # unpicks it
        self.assertEqual((picked, cursor), (["/o/a/one"], 2))
        self.assertTrue(screen.pick_key(b"\r", cands, picked, cursor)[2])
        self.assertEqual(screen.picker_lines([], [], 0)[2], "no repo has a handoff or later tasks")

    def test_long_pick_list_scrolls_to_the_cursor(self):
        cands = [(f"o/r{i}", f"/r{i}", "ready") for i in range(40)]
        out = screen.picker_lines(cands, [], 30, height=12)
        self.assertLessEqual(len(out), 12)
        self.assertTrue(any(l.startswith(">") and "o/r30" in l for l in out))

    def test_many_sessions_share_a_line(self):
        st = self.status()
        st["repos"][1]["sessions"] = [{"n": i, "started": NOW - 60 * (10 - i), "ended": NOW - 60 * (9 - i),
                                       "cost": 1.0, "result": "next", "doing": None} for i in range(1, 10)]
        out = screen.render(st, NOW)
        i = out.index("acme/decoder")
        self.assertEqual(out[i + 1], "  +3 earlier  3m00s  $3.00")
        self.assertEqual(out[i + 2][:4], "   4")
        self.assertEqual(out[i + 8], "acme/later  queued")

    def test_plan_resets_show_their_time(self):
        st = self.status(limits={"five_hour": {"utilization": 0.29, "resetsAt": NOW + 3600},
                                 "seven_day": {"utilization": 0.47, "resetsAt": NOW + 3 * 86400}})
        five, week = time.strftime("%H:%M", time.localtime(NOW + 3600)), common.clock(NOW + 3 * 86400)
        self.assertEqual(screen.render(st, NOW)[1], f"plan  5h 29% (resets {five})  week 47% (resets {week})")
        st["limits"]["five_hour"]["resetsAt"] = NOW - 10   # past: no time to show
        self.assertEqual(screen.render(st, NOW)[1], f"plan  5h 29%  week 47% (resets {week})")

    def test_today_totals_count_only_today(self):
        day = screen.midnight(NOW)
        history = [{"ended": day - 60, "cost": 9.0, "merged": ["1"]},
                   {"ended": day + 60, "cost": 1.25, "merged": ["7", "8"]}, {"ended": day + 120, "cost": None}]
        t = screen.today_totals(history, [("done", day + 5), ("failed", day + 6), ("done", day - 5)], NOW)
        self.assertEqual(t, {"sessions": 2, "cost": 1.25, "merged": 2, "jobs": 2, "failed": 1})
        self.assertEqual(screen.today_line(t), "today  2 sessions  $1.25  2 PRs merged  2 jobs (1 failed)")
        self.assertEqual(screen.today_line(screen.today_totals([], [], NOW)), "today  0 sessions")

    def test_machine_health_line(self):
        m = {"disk_free": 120 * 2**30, "mem_used": 6.1 * 2**30, "mem_total": 15.3 * 2**30, "load": 1.2, "cpus": 8,
             "temp": 54.4}
        self.assertEqual(screen.machine_line(m), "machine  disk 120G free  mem 6.1G/15.3G  load 1.20/8  cpu 54°C")
        self.assertEqual(screen.machine_line({"load": 0.5}), "machine  load 0.50")
        self.assertIsNone(screen.machine_line({}))
        self.assertIn("disk_free", screen.machine_health())   # this machine: / is always there

    def test_merged_prs_on_the_default_branch(self):
        self.assertEqual(notify.merged_prs(["feat: x; release 1.5.0 (#33)", "wip (#2) later", "fix: y (#7)"]), ["33", "7"])
        refs = "refs/heads/main aaa\nrefs/remotes/origin/main bbb\nrefs/tags/v1 ccc"
        self.assertEqual(notify.default_tip(refs), "bbb")
        self.assertEqual(notify.default_tip(refs + "\nrefs/remotes/origin/HEAD ddd"), "ddd")
        self.assertIsNone(notify.default_tip("refs/heads/main aaa"))

    def test_the_full_screen(self):
        extra = {"tasks": {"acme/decoder": {"goal": "Faster decoder", "later": 2, "pr": "#12", "branch": "feat/x"},
                           "acme/later": {"goal": "Docs", "later": 0, "pr": None, "branch": "fix/y"},
                           "acme/done": {"goal": None, "later": 0, "pr": None, "branch": "main"}},
                 "pending": [("2026-11-26-004-bench", "acme/decoder")],
                 "finished": [("2026-11-26-003-local-ci-ab12cd3", "acme/later", "done", "exit 0, 40 s")],
                 "today": {"sessions": 3, "cost": 6.1, "merged": 1, "jobs": 1, "failed": 0},
                 "machine": {"load": 0.5}}
        st = self.status(jobs_pending=1, events=[[NOW - 120, "acme/done: done: nothing left"],
                                                 [NOW - 60, "acme/decoder: merged PR #11"]])
        hm = lambda t: time.strftime("%H:%M", time.localtime(t))
        self.assertEqual(screen.render(st, NOW, extra=extra), [
            "autopilot  running 1h12m  $4.96",
            "plan  5h 29%  week 47%",
            "today  3 sessions  $6.10  1 PR merged  1 job",
            "machine  load 0.50",
            "",
            "acme/done  2 sessions  15m00s  $2.00  done: nothing left",
            "acme/decoder",
            "  task: Faster decoder  ·  +2 later  ·  PR #12",
            "   1  37m57s  $2.96  next",
            "   2  21m04s         Run local CI on the PR head",
            "acme/later  queued",
            "  task: Docs  ·  on fix/y",
            "",
            "1 job pending",
            "  2026-11-26-004-bench  acme/decoder",
            "jobs finished",
            "  2026-11-26-003-local-ci-ab12cd3  acme/later  done, exit 0, 40 s",
            "",
            "recent",
            f"  {hm(NOW - 60)}  acme/decoder: merged PR #11",
            f"  {hm(NOW - 120)}  acme/done: done: nothing left",
            "",
            "a pick  q leave"])
        short = screen.render(st, NOW, extra=extra, height=16)   # the job list and events give way
        self.assertEqual(len(short), 16)
        self.assertEqual(short[-4:], ["", "1 job pending", "", "a pick  q leave"])
        idle = screen.idle_lines([("acme/decoder", "ready")], pending=1, extra=extra)
        self.assertEqual(idle[:6], ["autopilot  not running", "today  3 sessions  $6.10  1 PR merged  1 job",
                                    "machine  load 0.50", "", "acme/decoder  ready",
                                    "  task: Faster decoder  ·  +2 later  ·  PR #12"])
        self.assertIn("  2026-11-26-004-bench  acme/decoder", idle)

    def test_repo_task_reads_the_handoff_files(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        repo = root / "r"
        subprocess.run(["git", "init", "-q", "-b", "feat/z", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:acme/r.git"], check=True)
        (root / "h" / "acme").mkdir(parents=True)
        (root / "h" / "acme" / "r.md").write_text("Project: r\nGoal: Ship the thing\n")
        (root / "h" / "acme" / "r.later.md").write_text("- one\n- [needs owner] two\n- three\n")
        (root / "h" / "acme" / "r.night.md").write_text("- PR #12 (feat/z): job 2026-11-26-001-local-ci-abc; passed → merge\n")
        saved, common.handoff.ROOT = common.handoff.ROOT, root / "h"
        self.addCleanup(setattr, common.handoff, "ROOT", saved)
        self.assertEqual(schedule.repo_task(str(repo)),
                         ("acme/r", {"goal": "Ship the thing", "later": 2, "pr": "#12", "branch": "feat/z"}))
        long = {"goal": "A richer autopilot screen: it is the only screen open on this machine", "branch": "feat/z"}
        self.assertEqual(screen.task_line(long), "  task: A richer autopilot screen: it is the only screen…  ·  on feat/z")

    def test_finished_view_and_summary(self):
        st = self.status(ended=NOW, stopped="stopped (autopilot stop)")
        st["repos"][1].update(result="interrupted", next="step two")
        st["repos"][1]["sessions"][1].update(ended=NOW, result="next", cost=0.04)
        out = screen.render(st, NOW)
        self.assertEqual(out[:3], ["autopilot  finished after 1h12m  $5.00", "plan  5h 29%  week 47%",
                                   "stopped: stopped (autopilot stop)"])
        self.assertNotIn("ctrl-c leave", out)
        self.assertEqual(out[-1], "q quit")
        text = notify.summary_text(st, NOW)
        self.assertIn("- acme/decoder: 2 session(s), 59m01s, $3.00, interrupted. Next: step two\n", text)
        self.assertNotIn("acme/later", text)
        self.assertIn("Run stopped: stopped (autopilot stop)", text)
        self.assertNotIn("Logs", text)


FAKE_CLAUDE = r'''#!/usr/bin/env python3
# Plays one scripted step per call: prints its stream lines, then sets the handoff.
import json, os, sys
from pathlib import Path
d = Path(os.environ["FAKE_DIR"])
calls = d / "calls.jsonl"
with open(d / "cwds.txt", "a") as f:
    f.write(Path.cwd().name + "\n")
n = sum(1 for _ in open(calls)) if calls.exists() else 0
with open(calls, "a") as f:
    f.write(json.dumps({"args": sys.argv[1:], "autopilot": os.environ.get("CLAUDE_AUTOPILOT")}) + "\n")
steps = json.loads((d / "steps.json").read_text())
step = steps[n] if n < len(steps) else {"stream": [], "handoff": "keep"}
import time
for e in step["stream"]:
    print(json.dumps(e), flush=True)
time.sleep(step.get("sleep", 0))
if step.get("touch"):
    Path(step["touch"]).touch()
if "night" in step:
    Path(os.environ["FAKE_HANDOFF"]).with_name(Path.cwd().name + ".night.md").write_text(step["night"])
if step.get("add"):   # queues a job, as a session does with `autopilot add`
    import subprocess
    subprocess.run([sys.executable, os.environ["FAKE_AUTOPILOT"], "add", "--name", step.get("add_name", "j"), "-"],
                   input=step["add"], text=True, check=True, capture_output=True)
if step.get("commit"):
    import subprocess
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", f"step {n}"], check=True)
if step.get("merge"):   # a PR merged on GitHub, then pulled: origin's default branch moves
    import subprocess
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", step["merge"]], check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
h = Path(os.environ["FAKE_HANDOFF"]).with_name(Path.cwd().name + ".md")
if step["handoff"] is None:
    h.unlink(missing_ok=True)
elif step["handoff"] != "keep":
    h.write_text(step["handoff"])
'''

H1 = "Project: toy\nGoal: step one\nState: new\nDone when: a.txt\n"
H2 = "Project: toy\nGoal: step two\nState: a done\nDone when: b.txt\n"
OK = [INIT, RATE, RESULT]


class RunTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.repo = self.home / "toy"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.handoff = self.home / ".claude" / "handoffs" / "local" / "toy.md"
        self.handoff.parent.mkdir(parents=True)
        fake = self.home / "claude"
        fake.write_text(FAKE_CLAUDE)
        fake.chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.home), "AUTOPILOT_DIR": str(self.home / "ap"),
                    "AUTOPILOT_CLAUDE": str(fake), "FAKE_DIR": str(self.home),
                    "FAKE_HANDOFF": str(self.handoff), "AUTOPILOT_INHIBITED": "1",  # no real inhibitor
                    "FAKE_AUTOPILOT": str(AUTOPILOT), "MACHINE_GUARD_DIR": str(self.home / "guard"),
                    "MACHINE_GUARD_MIN_GB": "0", "MACHINE_GUARD_STOP_GB": "0", "MACHINE_GUARD_CLEAN_GB": "0",
                    "AUTOPILOT_SUMMARY_CLAUDE": "false",   # no summary call: the digest's git version
                    "AUTOPILOT_LIMIT_PROBE": "0",   # no plan probes: each would take a scripted step
                    "PATH": "/usr/bin:/bin"}  # no machine-guard: its real state isn't the test's

    def tearDown(self):
        shutil.rmtree(self.home)

    def autopilot(self, *args, steps=()):
        (self.home / "steps.json").write_text(json.dumps(list(steps)))
        return subprocess.run([sys.executable, AUTOPILOT, *args], cwd=self.repo, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def calls(self):
        p = self.home / "calls.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def test_two_step_handoff_runs_to_the_end(self):
        self.handoff.write_text(H1)
        r = self.autopilot("run", "--once", ".", steps=[{"stream": OK, "handoff": H2}, {"stream": OK, "handoff": None}])
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], {"autopilot": "1", "args": [
            "-p", "continue", "--permission-mode", "auto", "--output-format", "stream-json", "--verbose",
            "--model", "sonnet"]})
        summary = self.autopilot("summary").stdout
        self.assertIn("- local/toy: 2 session(s), 0s, $0.21, done: nothing left\n", summary)
        self.assertNotIn("Run stopped", summary)

    def test_a_merge_is_an_event_and_todays_history(self):
        git = lambda *a: subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                        check=True, capture_output=True)
        git("commit", "-q", "--allow-empty", "-m", "start")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.handoff.write_text(H1)
        r = self.autopilot("run", "--once", ".", steps=[{"stream": OK, "handoff": None, "merge": "feat: x (#5)"}])
        self.assertEqual(r.returncode, 0, r.stderr)
        st = json.loads((self.home / "ap" / "status.json").read_text())
        self.assertEqual([e[1] for e in st["events"]], ["local/toy: merged PR #5", "local/toy: done: nothing left"])
        history = [json.loads(l) for l in (self.home / "ap" / "history.jsonl").read_text().splitlines()]
        self.assertEqual([(h["key"], h["merged"], h["cost"]) for h in history], [("local/toy", ["5"], 0.1074)])

    def test_stops_on_a_blocked_line_and_on_no_progress(self):
        self.handoff.write_text(H1)
        self.autopilot("run", "--once", ".", steps=[{"stream": OK, "handoff": H2 + "Blocked: which size?\n"}])
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("1 session(s), 0s, $0.11, blocked: which size?. Next: step two", self.autopilot("summary").stdout)
        # Still blocked: a new run starts no session at all.
        self.autopilot("run", "--once", ".")
        self.assertEqual(len(self.calls()), 1)
        self.handoff.write_text(H1)
        self.autopilot("run", "--once", ".", steps=[{"stream": OK, "handoff": "keep"}])
        self.assertIn("1 session(s), 0s, stopped: the session changed neither the handoff, the later tasks nor the night tasks",
                      self.autopilot("summary").stdout)
        said = [INIT, RATE, {**RESULT, "result": "Nothing I can do.\nBlocked: waiting on nightq job 7"}]
        self.autopilot("run", "--once", ".", steps=[{}, {}, {"stream": said, "handoff": "keep"}])  # the 3rd call
        self.assertIn("1 session(s), 0s, $0.11, stopped, nothing it could do: waiting on nightq job 7",
                      self.autopilot("summary").stdout)

    def test_a_failed_session_stops_the_repo_with_its_error(self):
        self.handoff.write_text(H1)
        broke = [INIT, {**RESULT, "is_error": True, "total_cost_usd": 0, "result": "API Error: 500 overloaded"}]
        self.autopilot("run", "--once", ".", steps=[{"stream": broke, "handoff": "keep"}])
        self.assertIn("stopped: the session failed: API Error: 500 overloaded", self.autopilot("summary").stdout)

    def test_a_refused_login_alerts_once_and_the_task_goes_on_after_it(self):
        got, mail = self.notifier()
        self.handoff.write_text(H1)
        self.env.update(AUTOPILOT_LOGIN_PROBE="0.3", AUTOPILOT_POLL="0.1", AUTOPILOT_IDLE_POLL="0.1")
        stop = str(self.home / "ap" / "stop")
        (self.home / "steps.json").write_text(json.dumps([
            {"stream": SIGNED_OUT, "handoff": "keep"}, {"stream": SIGNED_OUT, "handoff": "keep"},   # session, probe
            {"stream": OK, "handoff": "keep"}, {"stream": OK, "handoff": None, "touch": stop}]))     # probe, session
        p = subprocess.Popen([sys.executable, AUTOPILOT, "run", str(self.repo)], cwd=self.repo, env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            p.wait(timeout=40)
        finally:
            p.kill()
        self.assertEqual([c["args"][1] for c in self.calls()],
                         ["continue", "Reply with OK.", "Reply with OK.", "continue"])
        self.assertEqual([m[2] for m in got], ["can't sign in to Claude\n\ndigest in email", "local/toy: done\n\ndigest in email"])
        bodies = [message_from_bytes(f.read_bytes(), policy=policy.default).get_content() for f in mail.iterdir()]
        self.assertTrue(any("Failed to authenticate: this login reached its time limit" in b for b in bodies), bodies)
        st = json.loads((self.home / "ap" / "status.json").read_text())
        self.assertIn("signed in to Claude again; going on", [e[1] for e in st["events"]])

    def test_a_refused_login_stops_a_once_run(self):
        self.handoff.write_text(H1)
        self.autopilot("run", "--once", ".", steps=[{"stream": SIGNED_OUT, "handoff": "keep"}])
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("Run stopped: can't sign in to Claude: Failed to authenticate", self.autopilot("summary").stdout)

    def test_a_session_cut_off_by_the_limit_is_resumed(self):
        self.handoff.write_text(H1)
        cut = [INIT, rate(five=1.0, status="rejected", five_reset=1000)]  # reset already passed
        r = self.autopilot("run", "--once", str(self.repo), steps=[{"stream": cut, "handoff": "keep"},
                                                         {"stream": OK, "handoff": None}])
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(calls[1]["args"][-4:], ["--model", "sonnet", "--resume", "11111111-2222-4333-8444-555555555555"])
        self.assertIn("2 session(s), 0s, $0.11, done: nothing left", self.autopilot("summary").stdout)

    def test_a_running_session_is_paused_at_the_threshold_and_waits_for_the_reset(self):
        self.handoff.write_text(H1)
        finished = self.home / "finished"   # the fake touches it only if it isn't stopped first
        hot = [INIT, rate(five=0.92, five_reset=int(time.time()) + 3600)]
        (self.home / "steps.json").write_text(json.dumps([{"stream": hot, "sleep": 30, "touch": str(finished),
                                                           "handoff": "keep"}]))
        self.env["AUTOPILOT_POLL"] = "0.2"
        p = subprocess.Popen([sys.executable, AUTOPILOT, "run", "--once", str(self.repo)], cwd=self.repo,
                             env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        status = self.home / "ap" / "status.json"
        try:
            deadline = time.time() + 20
            while time.time() < deadline:
                st = json.loads(status.read_text()) if status.exists() else {}
                if st.get("waiting_until"):
                    break
                time.sleep(0.2)
            self.assertTrue(st.get("waiting_until"), "the run never waited for the 5-hour reset")
            self.assertFalse(finished.exists())
            self.assertEqual(st["repos"][0]["sessions"][0]["result"], "resume")
            self.assertIn("local/toy: session 1 paused at the 5-hour threshold", [e[1] for e in st["events"]])
        finally:
            self.autopilot("stop")
            p.wait(timeout=20)
        self.assertEqual(len(self.calls()), 1)

    def test_the_threshold_is_configurable(self):
        self.handoff.write_text(H1)
        self.env.update(AUTOPILOT_THRESHOLD="0.95", AUTOPILOT_POLL="0.2")
        warm = [INIT, rate(five=0.92, five_reset=int(time.time()) + 3600), RESULT]
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": warm, "handoff": None, "sleep": 1}])
        st = json.loads((self.home / "ap" / "status.json").read_text())
        self.assertEqual(st["repos"][0]["sessions"][0]["result"], "done: nothing left")

    def test_weekly_limit_stops_the_run_before_the_next_session(self):
        self.handoff.write_text(H1)
        week = [INIT, rate(week=0.95, week_reset=int(time.time()) + 86400), RESULT]
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": week, "handoff": H2}])
        self.assertEqual(len(self.calls()), 1)
        summary = self.autopilot("summary").stdout
        self.assertIn("1 session(s), 0s, $0.11, interrupted. Next: step two", summary)
        self.assertIn("Run stopped: weekly limit at 95%", summary)

    def test_a_weekly_wait_probes_the_plan_and_goes_on_after_an_early_reset(self):
        self.handoff.write_text(H1)
        self.env.update(AUTOPILOT_LIMIT_PROBE="1", AUTOPILOT_POLL="0.2", AUTOPILOT_IDLE_POLL="0.2")
        later = int(time.time()) + 86400
        full = [INIT, rate(week=0.95, week_reset=later), RESULT]
        reset = [INIT, rate(five=0.01, week=0.0, week_reset=later + 7 * 86400), RESULT]
        stop = str(self.home / "ap" / "stop")
        (self.home / "steps.json").write_text(json.dumps([
            {"stream": OK, "handoff": "keep"},                                       # the probe at the start
            {"stream": full, "handoff": H2}, {"stream": full, "handoff": "keep"},   # session, a probe: still full
            {"stream": reset, "handoff": "keep"},                                    # a probe: the owner reset it
            {"stream": OK, "handoff": None, "touch": stop}]))
        p = subprocess.Popen([sys.executable, AUTOPILOT, "run", str(self.repo)], cwd=self.repo, env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            p.wait(timeout=40)
        finally:
            p.kill()
        calls = self.calls()
        self.assertEqual([c["args"][1] for c in calls],
                         ["Reply with OK.", "continue", "Reply with OK.", "Reply with OK.", "continue"])
        st = json.loads((self.home / "ap" / "status.json").read_text())
        self.assertIn("plan limit lifted early; going on", [e[1] for e in st["events"]])

    def test_a_run_started_at_the_weekly_limit_probes_instead_of_starting_a_session(self):
        self.handoff.write_text(H1)
        self.env["AUTOPILOT_LIMIT_PROBE"] = "3600"
        full = [INIT, rate(week=0.96, week_reset=int(time.time()) + 86400), RESULT]
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": full, "handoff": "keep"}])
        self.assertEqual([c["args"][1] for c in self.calls()], ["Reply with OK."])
        self.assertIn("Run stopped: weekly limit at 96%", self.autopilot("summary").stdout)

    def test_machine_guard_refusal_stops_the_run(self):
        self.handoff.write_text(H1)
        bindir = self.home / "bin"
        bindir.mkdir()
        (bindir / "machine-guard").write_text("#!/bin/sh\necho 'only 4.1 GB free on /mnt/c'; exit 1\n")
        (bindir / "machine-guard").chmod(0o755)
        self.env["PATH"] = f"{bindir}:/usr/bin:/bin"
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": OK, "handoff": H2}])
        self.assertEqual(self.calls(), [])
        self.assertIn("Run stopped: machine-guard: only 4.1 GB free on /mnt/c", self.autopilot("summary").stdout)

    def crash(self, **status):
        """Leave the state a run killed mid-session leaves: its status without an end, its picks."""
        ap_dir = self.home / "ap"
        ap_dir.mkdir(exist_ok=True)
        (ap_dir / "status.json").write_text(json.dumps({"pid": 99999999, "started": time.time() - 600, "ended": None,
                                                        "repos": [{"path": str(self.repo), "picked": True}], **status}))
        (ap_dir / "picked.json").write_text(json.dumps([str(self.repo)]))

    def git(self, *args):
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def test_after_a_crash_the_run_fscks_and_tells_the_first_session_about_leftover_worktrees(self):
        self.handoff.write_text(H1)
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        self.git("worktree", "add", "-q", "-b", "feat/x", str(self.home / "wt-feat"))
        self.crash()
        r = self.autopilot("run", "--once", steps=[{"stream": OK, "handoff": None}, {"stream": OK, "handoff": None}])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("recovering: the run started ", r.stdout)
        self.assertIn("recovering: local/toy: git fsck ok; 1 leftover worktree(s): wt-feat", r.stdout)
        self.assertLess(r.stdout.index("git fsck ok"), r.stdout.index("local/toy: session 1"))
        prompt = self.calls()[0]["args"][1]
        self.assertTrue(prompt.startswith("continue\n\nAutopilot restarted after a crash"), prompt)
        self.assertIn(f"- {self.home / 'wt-feat'}\n", prompt)
        st = json.loads((self.home / "ap" / "status.json").read_text())
        self.assertEqual(st["recovered"][1:], ["local/toy: git fsck ok; 1 leftover worktree(s): wt-feat"])
        r = self.autopilot("run", "--once", str(self.repo))   # a run that ended is no crash
        self.assertNotIn("recovering", r.stdout)

    def test_a_repo_whose_fsck_fails_after_a_crash_gets_no_session(self):
        self.handoff.write_text(H1)
        (self.repo / "a.txt").write_text("a")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "c")
        tree = subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD^{tree}"], capture_output=True,
                              text=True).stdout.strip()
        obj = self.repo / ".git" / "objects" / tree[:2] / tree[2:]
        obj.chmod(0o644)
        obj.write_bytes(b"")   # what a crash mid-write leaves
        self.crash()
        r = self.autopilot("run", "--once", steps=[{"stream": OK, "handoff": None}])
        self.assertEqual(self.calls(), [])
        self.assertIn("recovering: local/toy: git fsck failed: ", r.stdout)
        self.assertIn("local/toy: 0 session(s), stopped: git fsck failed after the crash (", self.autopilot("summary").stdout)

    def notifier(self, telegram_ok=True):
        """A fake Telegram API (records each message) and a fake msmtp (records each email), with
        notify.env pointing at both. Returns (telegram messages, mail folder)."""
        got = []
        class Bot(BaseHTTPRequestHandler):
            def do_POST(self):
                form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                got.append((self.path, form["chat_id"][0], form["text"][0]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"ok": telegram_ok}).encode())
            def log_message(self, *a):
                pass
        server = HTTPServer(("127.0.0.1", 0), Bot)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        mail = self.home / "mail"
        mail.mkdir()
        msmtp = self.home / "msmtp"
        msmtp.write_text(f'#!/bin/sh\n[ "$1" = -t ] || exit 2\ncat > "{mail}/$(date +%s%N).eml"\n')
        msmtp.chmod(0o755)
        conf = self.home / ".config" / "autopilot" / "notify.env"
        conf.parent.mkdir(parents=True)
        conf.write_text(f"TELEGRAM_BOT_TOKEN=T0K\nTELEGRAM_CHAT_ID=42\nEMAIL_TO=me+autopilot@gmail.com\n"
                        f"TELEGRAM_API=http://127.0.0.1:{server.server_port}\nMSMTP={msmtp}\n")
        return got, mail

    def test_a_repo_leaving_the_run_sends_a_digest_and_a_telegram_line(self):
        got, mail = self.notifier()
        self.handoff.write_text(H1)
        said = [INIT, RATE, {**RESULT, "result": "Made a.txt.\nBlocked: which size?"}]
        r = self.autopilot("run", "--once", ".", steps=[{"stream": said, "handoff": H2 + "Blocked: which size?\n", "commit": True}])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(got, [("/botT0K/sendMessage", "42", "local/toy: blocked\n\ndigest in email")])
        [eml] = [p.read_text() for p in mail.iterdir()]
        self.assertIn("To: me+autopilot@gmail.com\n", eml)
        self.assertIn("Subject: local/toy: blocked: which size?\n", eml)
        self.assertIn("\n\n1 session, 0s, $0.11\n\nWhat changed: 1 commit(s): step 0.\n\n"
                      "In short: Made a.txt.\n\nLogs: ", eml)
        self.assertIn("notified (email, telegram): local/toy: blocked / digest in email", r.stdout)
        # Still blocked: the next run takes no turn there, so nothing new is sent.
        self.autopilot("run", "--once", ".")
        self.assertEqual(len(got), 1)

    def test_the_wording_in_notify_env_is_read_at_each_send(self):
        got, mail = self.notifier()
        conf = self.home / ".config" / "autopilot" / "notify.env"
        conf.write_text(conf.read_text() + "TELEGRAM_TEXT={repo} -> {status}\nTELEGRAM_EMAILED={text} (see mail)\n"
                        "EMAIL_SUBJECT=autopilot: {repo}\nEMAIL_BODY={summary}\n")
        self.handoff.write_text(H1)
        r = self.autopilot("run", "--once", ".", steps=[{"stream": OK, "handoff": None}])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([m[2] for m in got], ["local/toy -> done (see mail)"])
        [eml] = [p.read_text() for p in mail.iterdir()]
        self.assertIn("Subject: autopilot: local/toy\n", eml)

    def test_the_telegram_status_leaves_the_why_to_the_digest(self):
        for result, word in [("done", "done"), ("blocked: which size?", "blocked"),
                             ("waiting on you: 2 later tasks, each tagged [needs …]", "waiting on you"),
                             ("stopped, nothing it could do: no key", "stopped"),
                             ("stopped: 3 session(s) in a row without a commit", "stopped"),
                             ("stopped after 20 sessions (AUTOPILOT_MAX_SESSIONS)", "stopped")]:
            self.assertEqual(sessions.status_word(result), word)

    def test_a_failed_channel_is_logged_and_the_line_says_no_digest(self):
        got, mail = self.notifier(telegram_ok=False)
        (self.home / "msmtp").write_text("#!/bin/sh\necho 'msmtp: authentication failed' >&2; exit 77\n")
        self.handoff.write_text(H1)
        r = self.autopilot("run", "--once", ".", steps=[{"stream": OK, "handoff": None}])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([m[2] for m in got], ["local/toy: done"])
        self.assertIn("notify: email failed: msmtp: authentication failed", r.stdout)
        self.assertIn("notify: telegram failed: Telegram didn't answer ok", r.stdout)

    def test_machine_guard_and_a_crash_send_an_email_and_a_short_line(self):
        got, mail = self.notifier()
        self.handoff.write_text(H1)
        bindir = self.home / "bin"
        bindir.mkdir()
        (bindir / "machine-guard").write_text("#!/bin/sh\necho 'only 4.1 GB free on /mnt/c'; exit 1\n")
        (bindir / "machine-guard").chmod(0o755)
        self.env["PATH"] = f"{bindir}:/usr/bin:/bin"
        self.autopilot("run", "--once", str(self.repo))
        self.assertEqual([m[2] for m in got], ["run stopped\n\ndigest in email"])
        [eml] = [p.read_text() for p in mail.iterdir()]
        self.assertIn("Subject: run stopped: machine-guard: only 4.1 GB free on /mnt/c\n", eml)
        for p in mail.iterdir():
            p.unlink()
        self.env["PATH"] = "/usr/bin:/bin"
        got.clear()
        self.crash()
        self.autopilot("run", "--once", steps=[{"stream": OK, "handoff": None}])
        self.assertEqual(len(got), 2, got)
        self.assertEqual([m[2] for m in got], ["restarted after a crash\n\ndigest in email",
                                               "local/toy: done\n\ndigest in email"])
        emls = sorted(p.read_text() for p in mail.iterdir())
        self.assertTrue(any("Subject: restarted after a crash (the run started " in e
                            and "git fsck ok" in e for e in emls), emls)
        self.assertTrue(any("Subject: local/toy: done\n" in e for e in emls), emls)

    def test_a_run_killed_mid_session_is_recovered_by_the_next(self):
        self.handoff.write_text(H1)
        self.env["AUTOPILOT_HEARTBEAT"] = "0.2"
        (self.home / "steps.json").write_text(json.dumps([{"stream": [INIT, RATE], "handoff": "keep", "sleep": 30}]))
        p = subprocess.Popen([sys.executable, AUTOPILOT, "run", str(self.repo)], cwd=self.repo, env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if self.calls():
                    break
                time.sleep(0.1)
            time.sleep(0.5)
            beat = json.loads((self.home / "ap" / "heartbeat.json").read_text())
            self.assertEqual(beat["pid"], p.pid)
            self.assertLess(time.time() - beat["beat"], 2)
            p.kill()   # SIGKILL: no finally runs, as in an OOM kill or a power cut
            p.wait(timeout=10)
        finally:
            if p.poll() is None:
                p.kill()
            subprocess.run(["pkill", "-f", str(self.home / "claude")])
        self.assertIn("run: not running (crashed: ", self.autopilot("list").stdout)
        r = self.autopilot("run", "--once", steps=[{"stream": OK, "handoff": None}])
        self.assertIn("recovering: local/toy: git fsck ok\n", r.stdout)   # picks kept through the crash
        self.assertIn("(last heartbeat ", r.stdout)

    def test_a_crash_noticed_on_the_screen_and_by_list(self):
        self.crash()
        self.assertIn("crashed: the run started ", self.autopilot().stdout)
        self.assertIn("run: not running (crashed: the run started ", self.autopilot("list").stdout)

    def test_goes_on_through_the_later_tasks_until_nothing_is_left(self):
        self.handoff.write_text(H1)
        later = self.handoff.with_name("toy.later.md")
        later.write_text("- step two\n")
        steps = [{"stream": OK, "handoff": None}]      # deletes the handoff, a later task is left
        steps += [{"stream": OK, "handoff": H2}]        # takes it
        r = self.autopilot("run", "--once", str(self.repo), steps=steps)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 3)          # the third changes nothing: no progress
        self.assertIn("3 session(s)", self.autopilot("summary").stdout)
        later.write_text("")
        self.handoff.unlink()
        self.autopilot("run", "--once", str(self.repo))
        self.assertEqual(len(self.calls()), 3)
        self.assertIn("0 session(s), done: nothing left", self.autopilot("summary").stdout)

    def test_a_session_that_only_takes_a_night_task_goes_on_to_the_later_file(self):
        later = self.handoff.with_name("toy.later.md")
        later.write_text("- step two\n")
        night = self.handoff.with_name("toy.night.md")
        night.write_text("- merge the PR (2026-11-16-001-bench)\n")
        job = self.home / "ap/jobs/done/2026-11-16-001-bench"
        job.mkdir(parents=True)
        (job / "job.json").write_text("{}")
        steps = [{"stream": OK, "handoff": "keep", "night": "", "commit": True},   # the night task only
                 {"stream": OK, "handoff": H2}]                                   # then a later task
        r = self.autopilot("run", "--once", str(self.repo), steps=steps)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 3)   # the third changes nothing: no progress
        self.assertNotIn("session 1 ended after 0s: stopped", (self.home / "ap").joinpath(
            "runs", sorted(os.listdir(self.home / "ap" / "runs"))[-1], "run.log").read_text())

    def test_a_stop_with_untagged_later_tasks_is_checked_on_a_stronger_model(self):
        # A real stop, replayed: no handoff, doable later tasks, and a session
        # that did nothing and blamed nightq. Autopilot sends the tasks to opus instead of stopping.
        later = self.handoff.with_name("toy.later.md")
        later.write_text("- [needs the app running] screenshots\n- Parser: the nested case\n")
        said = [INIT, RATE, {**RESULT, "result": "Nothing.\nBlocked: nothing is ready until nightq runs"}]
        steps = [{"stream": said, "handoff": "keep"},                    # does nothing
                 {"stream": OK, "handoff": H2, "commit": True},          # the check takes the task
                 {"stream": OK, "handoff": None, "commit": True}]        # and finishes it
        r = self.autopilot("run", "--once", str(self.repo), steps=steps)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual([c["args"][c["args"].index("--model") + 1] for c in calls[:3]], ["sonnet", "opus", "sonnet"])
        self.assertEqual(calls[0]["args"][1], "continue")
        self.assertIn("unattended:\n- Parser: the nested case\nTake", calls[1]["args"][1])
        self.assertNotIn("screenshots", calls[1]["args"][1])
        self.assertEqual(calls[2]["args"][1], "continue")
        run_log = (self.home / "ap" / "runs" / sorted(os.listdir(self.home / "ap" / "runs"))[-1] / "run.log").read_text()
        self.assertIn("session 1 did nothing (stopped, nothing it could do: nothing is ready until nightq runs), "
                      "but 1 later task(s) carry no [needs …] tag; sending them to opus", run_log)

    def test_two_sessions_that_do_nothing_stop_with_the_untagged_tasks_named(self):
        later = self.handoff.with_name("toy.later.md")
        later.write_text("- Parser: the nested case\n")
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": OK, "handoff": "keep"}] * 2)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("2 session(s), 0s, $0.21, stopped: two sessions did nothing, though 1 later task(s) "
                      "carry no [needs …] tag (first: Parser: the nested case)", self.autopilot("summary").stdout)
        # Tagging the last one leaves the repo waiting on the owner: no session starts.
        later.write_text("- [needs owner] Parser: the nested case\n")
        self.autopilot("run", "--once", str(self.repo))
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("0 session(s), waiting on you: 1 later task, each tagged [needs …]",
                      self.autopilot("summary").stdout)

    def test_no_session_limit_unless_set(self):
        self.handoff.write_text(H1)
        steps = [{"stream": OK, "handoff": f"Project: toy\nGoal: step {i}\nState: s\nDone when: d\n", "commit": True}
                 for i in range(25)]
        self.autopilot("run", "--once", str(self.repo), steps=steps + [{"stream": OK, "handoff": None}])
        self.assertEqual(len(self.calls()), 26)
        self.assertIn("26 session(s)", self.autopilot("summary").stdout)

    def test_sessions_without_a_commit_stop_the_repo(self):
        self.handoff.write_text(H1)
        state = lambda i: f"Project: toy\nGoal: step one\nState: try {i}, still failing\nDone when: a.txt\n"
        steps = [{"stream": OK, "handoff": state(1)}, {"stream": OK, "handoff": state(2), "commit": True}]
        steps += [{"stream": OK, "handoff": state(i)} for i in range(3, 9)]
        r = self.autopilot("run", "--once", str(self.repo), steps=steps)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 5)   # the commit in session 2 restarts the count
        self.assertRegex(self.autopilot("summary").stdout,   # five sessions can take over a second on a busy machine
                         r"5 session\(s\), \d+s, \$0\.54, stopped: 3 session\(s\) in a row without a commit")

    def test_todays_pace_stops_a_once_run_after_its_session(self):
        self.handoff.write_text(H1)
        reset = int(time.time()) + 2 * 86400 + 3600   # 3 days left: today may go from 30% to 50%
        steps = [{"stream": [INIT, rate(week=0.30, week_reset=reset), RESULT], "handoff": H2, "commit": True},
                 {"stream": [INIT, rate(week=0.51, week_reset=reset), RESULT], "handoff": H1, "commit": True},
                 {"stream": OK, "handoff": None}]
        self.autopilot("run", "--once", str(self.repo), steps=steps)
        self.assertEqual(len(self.calls()), 2)
        st = json.loads((self.home / "ap" / "status.json").read_text())
        self.assertEqual(st["pace"]["base"], 0.30)
        self.assertAlmostEqual(st["pace"]["allowed"], 0.50)
        self.assertEqual(json.loads((self.home / "ap" / "week.json").read_text()), st["pace"])
        self.assertIn("Run stopped: today's share of the week is used (week at 51%, today's pace 50%)",
                      self.autopilot("summary").stdout)

    def test_a_restart_keeps_todays_pace_and_a_new_day_takes_a_new_base(self):
        self.handoff.write_text(H1)
        reset = int(time.time()) + 2 * 86400 + 3600
        stream = [INIT, rate(week=0.45, week_reset=reset), RESULT]
        (self.home / "ap").mkdir(exist_ok=True)
        week = self.home / "ap" / "week.json"
        week.write_text(json.dumps(pacing.day_pace(0.30, reset, time.time())))   # today, from an earlier run
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": stream, "handoff": None}])
        self.assertEqual(json.loads(week.read_text())["base"], 0.30)
        self.handoff.write_text(H1)
        week.write_text(json.dumps(dict(pacing.day_pace(0.30, reset, time.time()), until=time.time() - 1)))   # yesterday
        step = {"stream": stream, "handoff": None}
        self.autopilot("run", "--once", str(self.repo), steps=[step, step])   # the fake counts calls
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(json.loads(week.read_text())["base"], 0.45)

    def job_id(self):
        return f"{time.strftime('%Y-%m-%d')}-001-j"

    def test_a_job_a_session_queues_runs_before_the_next_session_which_takes_its_task(self):
        self.handoff.write_text(H1)
        night = f"- read the bench ({self.job_id()})\n"
        steps = [{"stream": OK, "handoff": None, "add": "touch measured\n", "night": night, "commit": True},
                 {"stream": OK, "handoff": None, "night": "", "commit": True}]
        r = self.autopilot("run", "--once", str(self.repo), steps=steps)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 2, r.stdout)          # the second took the ready night task
        self.assertTrue((self.repo / "measured").exists())
        self.assertTrue((self.home / "ap/jobs/done" / self.job_id()).is_dir())
        log = r.stdout
        self.assertLess(log.index("session 1 ended"), log.index(f"job {self.job_id()}: start"))
        self.assertLess(log.index(f"job {self.job_id()}: done"), log.index("session 2 on"))
        summary = self.autopilot("summary").stdout
        self.assertIn("- local/toy: 2 session(s), 0s, $0.21, done: nothing left\n", summary)
        self.assertIn(f"Jobs ({self.home / 'ap/jobs'}):\n- {self.repo}: {self.job_id()}: done, exit 0, ", summary)

    def test_a_failed_job_is_work_too_so_its_fix_session_follows(self):
        # A PR's local-ci job that failed: the task parked on it needs a fix, so the repo goes on.
        self.handoff.write_text(H1)
        night = f"- PR #3: merge if {self.job_id()} passed, else fix\n"
        steps = [{"stream": OK, "handoff": None, "add": "exit 1\n", "night": night, "commit": True},
                 {"stream": OK, "handoff": None, "night": "", "commit": True}]
        r = self.autopilot("run", "--once", str(self.repo), steps=steps)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.home / "ap/jobs/failed" / self.job_id()).is_dir())
        self.assertEqual(len(self.calls()), 2, r.stdout)
        self.assertLess(r.stdout.index(f"job {self.job_id()}: failed"), r.stdout.index("session 2 on"))

    def other_repo(self, name="other"):
        repo = self.home / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", repo], check=True)
        return repo, self.handoff.with_name(f"{name}.md")

    def cwds(self):
        return (self.home / "cwds.txt").read_text().split()

    def test_picked_repos_take_turns(self):
        other, other_handoff = self.other_repo()
        self.handoff.write_text(H1)
        other_handoff.write_text(H1)
        step = lambda h: {"stream": OK, "handoff": h, "commit": True}
        r = self.autopilot("run", "--once", str(self.repo), str(other),
                           steps=[step(H2), step(H2), step(None), step(None)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cwds(), ["toy", "other", "toy", "other"])
        summary = self.autopilot("summary").stdout
        self.assertIn("- local/toy: 2 session(s), 0s, $0.21, done: nothing left\n", summary)
        self.assertIn("- local/other: 2 session(s), 0s, $0.21, done: nothing left\n", summary)

    def test_a_pr_whose_checks_finished_goes_before_new_tasks(self):
        # toy opens a PR and parks it on its local-ci job; the job runs before the next turn, and
        # toy's merge goes ahead of other's first task, though other has had no turn yet.
        other, other_handoff = self.other_repo()
        self.handoff.write_text(H1)
        other_handoff.write_text(H1)
        job = f"{time.strftime('%Y-%m-%d')}-001-local-ci-ab12cd3"
        pr = {"stream": OK, "handoff": None, "commit": True, "night": f"- PR #1: merge if {job} passed\n",
              "add": "true\n", "add_name": "local-ci-ab12cd3"}
        steps = [pr, {"stream": OK, "handoff": None, "commit": True, "night": ""},   # toy merges
                 {"stream": OK, "handoff": H2, "commit": True}, {"stream": OK, "handoff": None, "commit": True}]
        r = self.autopilot("run", "--once", str(self.repo), str(other), steps=steps)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cwds(), ["toy", "toy", "other", "other"])
        self.assertLess(r.stdout.index(f"job {job}: done"), r.stdout.index("local/toy: session 2"))

    def test_a_run_with_no_repos_runs_the_pending_jobs(self):
        r = self.autopilot("run", "--once")   # nothing to do at all
        self.assertEqual(r.returncode, 0, r.stderr)
        subprocess.run([sys.executable, AUTOPILOT, "add", "--name", "j", "-"], input="touch ran\n", text=True,
                       cwd=self.repo, env=self.env, check=True, capture_output=True)
        r = self.autopilot("run", "--once")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.repo / "ran").exists())
        self.assertEqual(self.calls(), [])
        self.assertIn("autopilot: no pending jobs", self.autopilot("jobs").stdout)

    def test_jobs_still_run_after_a_plan_limit_stop_but_not_after_the_owners(self):
        self.handoff.write_text(H1)
        week = [INIT, rate(week=0.95, week_reset=int(time.time()) + 86400), RESULT]
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": week, "handoff": H2, "add": "touch ran\n"}])
        self.assertTrue((self.repo / "ran").exists())     # jobs cost no plan usage
        self.assertIn("Run stopped: weekly limit at 95%", self.autopilot("summary").stdout)
        stop = str(self.home / "ap" / "stop")
        self.calls_file = self.home / "calls.jsonl"
        self.calls_file.unlink()
        (self.repo / "ran").unlink()
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": OK, "handoff": H2, "add": "touch ran\n",
                                                      "touch": stop}])
        self.assertFalse((self.repo / "ran").exists())    # the owner stopped it: the job waits
        self.assertEqual(len(list((self.home / "ap/jobs/pending").iterdir())), 1)

    def test_the_handoff_or_the_environment_picks_the_model(self):
        self.handoff.write_text(H1 + "Model: opus\n")
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": OK, "handoff": H2}, {"stream": OK, "handoff": None}])
        self.assertEqual([c["args"][-2:] for c in self.calls()], [["--model", "opus"], ["--model", "sonnet"]])
        self.handoff.write_text(H1)
        self.env["AUTOPILOT_MODEL"] = ""
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": OK, "handoff": None}])
        self.assertNotIn("--model", self.calls()[-1]["args"])

    def test_stop_waits_for_the_running_session(self):
        self.handoff.write_text(H1)
        stop = str(self.home / "ap" / "stop")
        self.autopilot("run", "--once", str(self.repo), steps=[{"stream": OK, "handoff": H2, "touch": stop},
                                                     {"stream": OK, "handoff": None}])
        self.assertEqual(len(self.calls()), 1)  # finished, then no second session
        summary = self.autopilot("summary").stdout
        self.assertIn("1 session(s), 0s, $0.11, interrupted. Next: step two", summary)
        self.assertIn("Run stopped: stopped (autopilot stop)", summary)
        st = json.loads((self.home / "ap" / "status.json").read_text())
        self.assertTrue(st["ended"])
        self.assertEqual(st["repos"][0]["sessions"][0]["result"], "next")
        self.assertFalse((self.home / "ap" / "stop").exists())

    def test_live_view_and_graceful_stop_of_a_running_run(self):
        self.handoff.write_text(H1)
        self.env["AUTOPILOT_POLL"] = "0.2"
        (self.home / "steps.json").write_text(json.dumps([
            {"stream": [INIT, RATE, assistant(("Bash", {"command": "x", "description": "Run tests"}))],
             "handoff": H2, "sleep": 3}, {"stream": OK, "handoff": None}]))
        p = subprocess.Popen([sys.executable, AUTOPILOT, "run", str(self.repo)], cwd=self.repo, env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            frame = ""
            for _ in range(50):
                frame = subprocess.run([sys.executable, AUTOPILOT], cwd=self.repo, env=self.env,
                                       capture_output=True, text=True, timeout=10).stdout
                if "Run tests" in frame:
                    break
                time.sleep(0.1)
            self.assertIn("  alive", frame)
            self.assertIn("plan  5h 55%", frame)
            self.assertIn("week 34%", frame)
            self.assertIn("   1  ", frame)
            self.assertIn("Run tests", frame)
            self.assertNotIn(".jsonl", frame)
            out = subprocess.run([sys.executable, AUTOPILOT, "stop"], cwd=self.repo, env=self.env,
                                 capture_output=True, text=True, timeout=10).stdout
            self.assertIn("after the current session", out)
            self.assertEqual(p.wait(timeout=30), 0)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("Run stopped: stopped (autopilot stop)", self.autopilot("summary").stdout)
        idle = self.autopilot()
        self.assertIn("autopilot: not running", idle.stdout)
        self.assertIn("# Autopilot run", idle.stdout)
        self.assertIn("not running", self.autopilot("stop").stdout)

    def test_a_run_keeps_the_pc_awake(self):
        bin_ = self.home / "bin"
        bin_.mkdir()
        fake = bin_ / "systemd-inhibit"   # records its arguments, then runs the command after them
        fake.write_text('#!/bin/sh\necho "$@" > "$FAKE_DIR/inhibit"\n'
                        'while [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"\n')
        fake.chmod(0o755)
        self.env.pop("AUTOPILOT_INHIBITED")
        self.env["PATH"] = f"{bin_}:/usr/bin:/bin"
        self.handoff.write_text("Goal: g\n")
        self.autopilot("run", "--once", ".", steps=[{"stream": OK, "handoff": None}])
        args = (self.home / "inhibit").read_text()
        self.assertTrue(args.startswith("--what=sleep:idle:handle-lid-switch --who=autopilot "
                                        "--why=autopilot run going env AUTOPILOT_INHIBITED=1 "), args)
        self.assertIn("done: nothing left", (self.home / "ap" / "summary.md").read_text())

    def test_picked_repos_persist_and_can_be_unpicked_from_the_list(self):
        self.assertIn("picked local/toy", self.autopilot("pick", ".").stdout)
        self.autopilot("pick", str(self.repo))   # once only
        self.assertEqual(json.loads((self.home / "ap" / "picked.json").read_text()), [str(self.repo)])
        self.env["AUTOPILOT_ORGS"] = str(self.home / "none")
        self.assertIn(f"local/toy  nothing left  picked  ({self.repo})", self.autopilot("list").stdout)
        self.autopilot("unpick", ".")
        self.assertEqual(json.loads((self.home / "ap" / "picked.json").read_text()), [])
        self.assertNotIn("local/toy", self.autopilot("list").stdout)

    def wait_for(self, what, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if what():
                return True
            time.sleep(0.1)
        return False

    def test_the_service_takes_picks_and_jobs_while_it_runs(self):
        # Started with nothing picked, it waits for work instead of ending.
        self.env.update(AUTOPILOT_POLL="0.2", AUTOPILOT_IDLE_POLL="0.2")
        self.handoff.write_text(H1)
        (self.home / "steps.json").write_text(json.dumps([
            {"stream": OK, "handoff": H2, "commit": True, "sleep": 2},
            {"stream": OK, "handoff": None, "commit": True}]))
        p = subprocess.Popen([sys.executable, AUTOPILOT, "run"], cwd=self.repo, env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cli = lambda *a: subprocess.run([sys.executable, AUTOPILOT, *a], cwd=self.repo, env=self.env,
                                        capture_output=True, text=True, timeout=30)   # keeps steps.json
        status = lambda: json.loads((self.home / "ap" / "status.json").read_text())
        try:
            self.assertTrue(self.wait_for(lambda: (self.home / "ap" / "status.json").exists() and status()["idle"]))
            # A job queued with nothing picked runs within a poll.
            subprocess.run([sys.executable, AUTOPILOT, "add", "--name", "j", "-"], input="touch ran\n", text=True,
                           cwd=self.repo, env=self.env, check=True, capture_output=True)
            self.assertTrue(self.wait_for(lambda: (self.repo / "ran").exists()))
            # Picking a repo starts its sessions; unpicking it stops it after the one going.
            cli("pick", ".")
            self.assertTrue(self.wait_for(lambda: len(self.calls()) == 1))
            cli("unpick", ".")
            self.assertTrue(self.wait_for(lambda: status()["idle"]))
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(status()["repos"][0]["result"], "unpicked")
            self.assertFalse(status()["repos"][0]["picked"])
            # Picking it again goes on with its next task.
            cli("pick", ".")
            self.assertTrue(self.wait_for(lambda: status()["repos"][0]["result"] == "done: nothing left"))
            self.assertEqual(len(self.calls()), 2)
            self.assertIsNone(p.poll())   # nothing left: it waits, it doesn't end
            cli("stop")
            self.assertEqual(p.wait(timeout=30), 0)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertIn("Run stopped: stopped (autopilot stop)", self.autopilot("summary").stdout)
        self.assertEqual(json.loads((self.home / "ap" / "picked.json").read_text()), [])   # pick again next time

    def test_enable_installs_the_unit_and_start_uses_it(self):
        bin_ = self.home / "bin"
        bin_.mkdir()
        for tool in ("systemctl", "loginctl"):
            (bin_ / tool).write_text(f'#!/bin/sh\necho {tool} "$@" >> "$FAKE_DIR/systemd"\n')
            (bin_ / tool).chmod(0o755)
        self.env["PATH"] = f"{bin_}:/usr/bin:/bin"
        r = self.autopilot("enable")
        self.assertEqual(r.returncode, 0, r.stderr)
        unit = self.home / ".config" / "systemd" / "user" / "autopilot.service"
        self.assertIn(f'"{AUTOPILOT}" run\n', unit.read_text())
        self.assertIn(f'Environment="PATH={bin_}:/usr/bin:/bin"', unit.read_text())
        self.assertEqual((self.home / "systemd").read_text().splitlines(), [
            "systemctl --user daemon-reload", "systemctl --user enable autopilot.service", "loginctl enable-linger",
            "systemctl --user start --no-block autopilot.service"])
        self.autopilot("disable")
        self.assertFalse(unit.exists())
        self.assertIn("systemctl --user disable autopilot.service", (self.home / "systemd").read_text())

    def test_list_has_every_repo_with_a_handoff_or_later_tasks(self):
        orgs = self.home / "organizations"
        def repo(rel, key):
            d = orgs / rel
            d.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", d], check=True)
            subprocess.run(["git", "-C", d, "remote", "add", "origin", f"git@github.com:{key}.git"], check=True)
        repo("acme/ready", "acme/ready")
        repo("acme/later", "acme/later")
        repo("acme/empty", "acme/empty")
        repo("toolkit", "acme/toolkit")   # a repo at the top of organizations
        repo("acme/none", "acme/none")
        h = self.home / ".claude" / "handoffs" / "acme"
        h.mkdir(parents=True)
        (h / "ready.md").write_text(H1 + "Blocked: which size?\n")
        (h / "later.later.md").write_text("- one\n- [needs owner] two\n* drifted\n")
        repo("acme/tagged", "acme/tagged")
        (h / "tagged.later.md").write_text("- [needs the app running] shots\n")   # all tagged: not listed
        (h / "empty.later.md").write_text("")           # no tasks: not listed
        (h / "toolkit.md").write_text(H1)
        (h / "gone.md").write_text(H1)                   # no such repo: not listed
        (h / "none.night.md").write_text("- waits\n")   # waiting night tasks alone: not listed
        repo("acme/night", "acme/night")
        (h / "night.night.md").write_text("- read it (2026-11-16-001-bench)\n- later (2026-11-16-002-x)\n")
        (self.home / "ap/jobs/done/2026-11-16-001-bench").mkdir(parents=True)
        (self.home / "ap/jobs/done/2026-11-16-001-bench/job.json").write_text("{}")
        self.env["AUTOPILOT_ORGS"] = str(orgs)
        out = self.autopilot("list").stdout.splitlines()
        self.assertEqual(out, [
            f"acme/later  2 later tasks, 1 needs you, 1 malformed line (handoff check)  ({orgs}/acme/later)",
            f"acme/night  1 night task ready  ({orgs}/acme/night)",
            f"acme/ready  blocked: which size?  ({orgs}/acme/ready)",
            f"acme/toolkit  ready  ({orgs}/toolkit)",
            "run: not running"])


if __name__ == "__main__":
    unittest.main()
