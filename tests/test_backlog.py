"""Tests for bin/backlog. Run: python3 -m unittest discover -s tests"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLKIT = Path(__file__).resolve().parent.parent
BACKLOG = TOOLKIT / "bin" / "backlog"
EXAMPLE = TOOLKIT / "templates" / "project-backlog" / "_template" / "EXAMPLE.md"


class BacklogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "backlog"
        self.env = {
            **os.environ,
            "BACKLOG_DIR": str(self.root),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        env = {k: v for k, v in self.env.items() if k != "BACKLOG_DIR"}
        subprocess.run([sys.executable, BACKLOG, "init", self.root], env=env, check=True,
                       capture_output=True)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_cli(self, *args):
        return subprocess.run([sys.executable, BACKLOG, *args], env=self.env, text=True,
                              capture_output=True, cwd=self.tmp)

    def brief(self, name):
        return (self.root / "projects" / name / "brief.md").read_text()

    def add_example(self, name="shared-shopping-list"):
        d = self.root / "projects" / name
        d.mkdir(parents=True)
        shutil.copy(EXAMPLE, d / "brief.md")

    def test_init_creates_a_committed_repo(self):
        self.assertTrue((self.root / "_template" / "brief.md").is_file())
        self.assertTrue(os.access(self.root / ".local-ci", os.X_OK))
        log = subprocess.run(["git", "-C", self.root, "log", "--oneline"], text=True,
                             capture_output=True).stdout
        self.assertEqual(len(log.splitlines()), 1)

    def test_new_fills_the_template(self):
        r = self.run_cli("new", "screen-dimmer", "--title", "Screen dimmer")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.brief("screen-dimmer")
        self.assertIn("title: Screen dimmer", text)
        self.assertIn("status: idea", text)
        self.assertNotIn("{{", text)
        self.assertTrue((self.root / "projects" / "screen-dimmer" / "refs").is_dir())
        self.assertEqual(self.run_cli("check").returncode, 0)

    def test_new_rejects_bad_names_and_duplicates(self):
        self.assertEqual(self.run_cli("new", "Screen_Dimmer").returncode, 1)
        self.run_cli("new", "screen-dimmer")
        r = self.run_cli("new", "screen-dimmer")
        self.assertEqual(r.returncode, 1)
        self.assertIn("already exists", r.stderr)

    def test_an_empty_brief_cannot_become_ready(self):
        self.run_cli("new", "screen-dimmer")
        before = self.brief("screen-dimmer")
        r = self.run_cli("set", "screen-dimmer", "ready")
        self.assertEqual(r.returncode, 1)
        for missing in ("Summary is empty", "Success criteria has no criteria", "Must (MVP)"):
            self.assertIn(missing, r.stderr)
        self.assertEqual(self.brief("screen-dimmer"), before, "a refused change must not be written")

    def test_list_status_without_a_value_is_a_usage_error(self):
        r = self.run_cli("list", "--status")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--status needs one of idea, ready, started, archived", r.stderr)

    def test_unanswered_open_question_blocks_ready(self):
        self.add_example()
        path = self.root / "projects" / "shared-shopping-list" / "brief.md"
        text = path.read_text().replace("status: ready", "status: idea")
        text = text.replace("- [x] Which CRDT library?", "- [ ] Which CRDT library?")
        path.write_text(text)
        r = self.run_cli("set", "shared-shopping-list", "ready")
        self.assertEqual(r.returncode, 1)
        self.assertIn("open question not answered: Which CRDT library?", r.stderr)

    def test_lifecycle_and_index(self):
        self.add_example()
        self.assertEqual(self.run_cli("check").returncode, 0)
        r = self.run_cli("set", "shared-shopping-list", "started")
        self.assertEqual(r.returncode, 1)
        self.assertIn("repo is empty", r.stderr)
        r = self.run_cli("set", "shared-shopping-list", "started", "--repo", "acme/shared-shopping-list")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.brief("shared-shopping-list")
        self.assertIn("repo: acme/shared-shopping-list", text)
        self.assertIn("ready → started, repo acme/shared-shopping-list", text)

        self.assertEqual(self.run_cli("index", "--check").returncode, 1)
        self.assertEqual(self.run_cli("index").returncode, 0)
        self.assertEqual(self.run_cli("index", "--check").returncode, 0)
        readme = (self.root / "README.md").read_text()
        self.assertIn("### Started (1)", readme)
        self.assertIn("[shared-shopping-list](projects/shared-shopping-list/brief.md)", readme)

    def test_start_leaves_a_short_record_and_removes_the_brief(self):
        self.run_cli("new", "screen-dimmer")
        r = self.run_cli("start", "screen-dimmer", "--repo", "acme/screen-dimmer")
        self.assertEqual(r.returncode, 1)
        self.assertIn("only a ready brief can start", r.stderr)

        self.add_example()
        r = self.run_cli("start", "shared-shopping-list", "--repo", "acme/shared-shopping-list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.root / "projects" / "shared-shopping-list").exists())
        record = (self.root / "started" / "shared-shopping-list.md").read_text()
        self.assertIn("repo: acme/shared-shopping-list", record)
        self.assertLess(len(record.splitlines()), 12)

        r = self.run_cli("check")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("1 started", r.stdout)
        self.assertIn("→ acme/shared-shopping-list", self.run_cli("list").stdout)
        self.run_cli("index")
        readme = (self.root / "README.md").read_text()
        self.assertIn("### Started (1)", readme)
        self.assertIn("[shared-shopping-list](started/shared-shopping-list.md)", readme)

        # A record whose brief is still there is a half-finished start.
        self.add_example()
        r = self.run_cli("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("still exists", r.stdout)

    def test_archiving_needs_a_reason_and_illegal_moves_fail(self):
        self.run_cli("new", "screen-dimmer")
        self.assertEqual(self.run_cli("set", "screen-dimmer", "archived").returncode, 1)
        self.assertEqual(self.run_cli("set", "screen-dimmer", "started").returncode, 1)
        r = self.run_cli("set", "screen-dimmer", "archived", "--note", "the OS does it now")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("archived: the OS does it now", self.brief("screen-dimmer"))
        self.assertEqual(self.run_cli("check").returncode, 0)

    def test_check_reports_bad_frontmatter(self):
        self.run_cli("new", "screen-dimmer")
        path = self.root / "projects" / "screen-dimmer" / "brief.md"
        path.write_text(path.read_text().replace("status: idea", "status: someday")
                        .replace("effort:", "effort: huge"))
        r = self.run_cli("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("status 'someday' is not one of", r.stdout)
        self.assertIn("effort 'huge'", r.stdout)

    def test_backlog_ci_script_passes_on_a_clean_backlog(self):
        self.add_example()
        self.run_cli("index")
        env = {**self.env, "PATH": f"{TOOLKIT / 'bin'}{os.pathsep}{self.env['PATH']}"}
        r = subprocess.run(["./.local-ci"], cwd=self.root, env=env, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
