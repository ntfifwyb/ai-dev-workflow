"""Tests for bin/jobs.py, autopilot's job queue: adding, listing, running one job, results.
Whole runs with jobs are in test_autopilot.py. Run: python3 -m unittest discover -s tests"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parent.parent / "bin"
AUTOPILOT = BIN / "autopilot"
_loader = SourceFileLoader("jobs", str(BIN / "jobs.py"))
jq = importlib.util.module_from_spec(importlib.util.spec_from_loader("jobs", _loader))
_loader.exec_module(jq)

# machine-guard with its own state and no disk floor: its real state isn't the test's.
GUARD_ENV = {"MACHINE_GUARD_POLL": "0.5", "MACHINE_GUARD_MIN_GB": "0", "MACHINE_GUARD_STOP_GB": "0",
             "MACHINE_GUARD_CLEAN_GB": "0"}


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.ap, self.repo = t / "ap", t / "owner" / "repo"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.env = {**os.environ, "AUTOPILOT_DIR": str(self.ap), "MACHINE_GUARD_DIR": str(t / "guard"),
                    **GUARD_ENV}
        self.patch = mock.patch.object(jq, "STATE", self.ap / "jobs")
        self.patch.start()
        self.patch_poll = mock.patch.object(jq, "POLL", 0.1)
        self.patch_poll.start()

    def tearDown(self):
        self.patch.stop()
        self.patch_poll.stop()
        self.tmp.cleanup()

    def autopilot(self, *args, stdin=None):
        return subprocess.run([sys.executable, str(AUTOPILOT), *args], cwd=self.repo, env=self.env,
                              input=stdin, capture_output=True, text=True, timeout=60)

    def add(self, name, script, *opts):
        r = self.autopilot("add", "--name", name, *opts, "-", stdin=script)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.split()[-1]

    def job(self, state, job_id):
        d = self.ap / "jobs" / state / job_id
        return json.loads((d / "job.json").read_text()), d

    def run_one(self, job_id):
        with mock.patch.dict(os.environ, self.env):
            return jq.run(self.ap / "jobs" / "pending" / job_id, lambda _: None)

    def test_add_list_and_rm(self):
        day = time.strftime("%Y-%m-%d")
        a = self.add("First one", "echo 1\n", "--timing")
        script = self.repo / "bench.sh"
        script.write_text("echo 2\n")
        r = self.autopilot("add", str(script))
        self.assertEqual((a, r.stdout.split()[-1]), (f"{day}-001-first-one", f"{day}-002-bench"))
        m, d = self.job("pending", a)
        self.assertEqual((m["repo"], m["timing"], m["tries"]), (str(self.repo), True, 0))
        self.assertEqual((d / "job.sh").read_text(), "echo 1\n")
        out = self.autopilot("jobs").stdout
        self.assertIn(f"{day}\n  {self.repo}\n    {a}  (timing)\n    {day}-002-bench\n", out)
        self.assertEqual(self.autopilot("rm", a).returncode, 0)
        self.assertNotIn(a, self.autopilot("jobs").stdout)
        self.assertIn("no pending job", self.autopilot("rm", a).stderr)
        self.assertIn("the script is empty", self.autopilot("add", "-", stdin="\n").stderr)

    def test_a_jobs_note_joins_its_result(self):
        a = self.add("ci", 'echo "flaky: the first run failed (exit 1)" > "$AUTOPILOT_OUT/note"\n')
        state, line = self.run_one(a)
        self.assertEqual(state, "done")
        self.assertRegex(line, rf"^{a}: done, exit 0, \d+ s, flaky: the first run failed \(exit 1\)$")
        self.assertIn("flaky: the first run failed", self.job("done", a)[0]["result"])

    def test_a_job_runs_in_its_repo_and_ends_done_or_failed(self):
        a = self.add("ok", 'pwd; echo "$AUTOPILOT_JOB" > "$AUTOPILOT_OUT/result"\n')
        b = self.add("fails", "exit 3\n")
        state, line = self.run_one(a)
        self.assertEqual(state, "done")
        self.assertTrue(line.startswith(f"{a}: done, exit 0, "), line)
        m, d = self.job("done", a)
        self.assertEqual(m["result"][:6], "exit 0")
        self.assertIn(str(self.repo), (d / "run-1.log").read_text())
        self.assertEqual((d / "result").read_text(), a + "\n")
        self.assertEqual(self.run_one(b)[0], "failed")
        self.assertEqual(self.job("failed", b)[0]["result"][:6], "exit 3")

    def test_machine_guard_refusing_a_job_raises_refused(self):
        a = self.add("x", "echo hi\n")
        self.env["MACHINE_GUARD_MIN_GB"] = "1e9"
        with self.assertRaises(jq.Refused):
            self.run_one(a)
        self.assertEqual(self.job("pending", a)[0]["tries"], 0)

    def test_a_stopped_run_leaves_the_job_pending(self):
        a = self.add("long", "sleep 30\n")
        real, calls = time.sleep, []

        def interrupt_once(seconds):   # the run stops at once (Ctrl-C, SIGTERM), then sleeps normally
            calls.append(seconds)
            if len(calls) == 1:
                raise KeyboardInterrupt
            real(seconds)
        with mock.patch.object(jq.time, "sleep", side_effect=interrupt_once), \
                self.assertRaises(KeyboardInterrupt):
            self.run_one(a)
        m, d = self.job("pending", a)
        self.assertEqual(m["tries"], 0)
        self.assertTrue((d / "run-1.stopped.log").exists())

    def test_a_build_during_a_timing_job_redoes_it_and_the_third_fails_it(self):
        a = self.add("bench", "sleep 30\n", "--timing")
        with mock.patch.object(jq, "busy", return_value="cargo"):
            self.assertEqual(self.run_one(a), ("pending", f"{a}: disturbed (a build ran during it (cargo)), back to pending"))
            self.assertEqual(self.run_one(a)[0], "pending")
            self.assertEqual(self.run_one(a)[0], "failed")
        m, d = self.job("failed", a)
        self.assertEqual((m["tries"], m["result"]), (3, "disturbed 3 times"))
        self.assertTrue((d / "run-3.disturbed.log").exists())

    def test_finished_jobs_reach_their_repo(self):
        a = self.add("ok", "echo hi\n")
        before = time.time() - 1
        self.run_one(a)
        m, d = self.job("done", a)
        self.assertEqual(m["finished"][:10], time.strftime("%Y-%m-%d"))
        b = self.add("later", "echo 2\n")
        out = self.autopilot("results", "--repo", str(self.repo)).stdout
        self.assertIn(f"{self.repo}: {a} (done, exit 0", out)
        self.assertIn(f"results in {d}, log run-1.log", out)
        self.assertEqual(self.autopilot("results", "--since", str(time.time() + 5)).stdout,
                         "autopilot: no finished jobs\n")
        note = jq.repo_note(self.repo, before)
        self.assertIn(f"- {a} (done, exit 0", note)
        self.assertIn(f"1 autopilot job(s) for this repo still pending (they run before autopilot's "
                      f"next session): {b}.", note)
        self.assertNotIn(a, jq.repo_note(self.repo, time.time() + 5))   # finished before the handoff
        self.assertEqual(jq.repo_note(Path(self.tmp.name), before), "")  # another repo


class BusyTest(unittest.TestCase):
    def test_a_build_inside_the_job_is_its_own(self):
        with tempfile.TemporaryDirectory() as d:
            cargo = Path(d) / "cargo"
            cargo.write_text("#!/bin/sh\nsleep \"$1\"\n")   # pgrep matches a script's name
            cargo.chmod(0o755)
            job = subprocess.Popen(["bash", "-c", f"{cargo} 30 & wait"], start_new_session=True)
            other = None
            try:
                time.sleep(0.3)
                own = jq.descendants(job.pid)
                self.assertEqual(len(own), 2)   # cargo and its sleep
                other = subprocess.Popen([str(cargo), "30"])
                time.sleep(0.2)
                self.assertNotIn(other.pid, own)
                self.assertTrue(jq.busy(job.pid))   # the outside one counts
            finally:
                os.killpg(job.pid, 9)
                job.wait()
                if other:
                    other.kill()
                    other.wait()


if __name__ == "__main__":
    unittest.main()
