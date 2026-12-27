"""Tests for bin/recall. Run: python3 -m unittest discover -s tests"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RECALL = Path(__file__).resolve().parent.parent / "bin" / "recall"
GIT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


class RecallTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.env = {**os.environ, **GIT, "HOME": str(self.home)}
        (self.home / ".claude" / "handoffs" / ".git").mkdir(parents=True)   # sync set up
        self.repo = self.home / "organizations" / "acme" / "widget"
        self.repo.mkdir(parents=True)
        g = ["git", "-C", self.repo]
        subprocess.run([*g, "init", "-q"], check=True)
        subprocess.run([*g, "remote", "add", "origin", "https://github.com/acme/widget"], check=True)
        subprocess.run([*g, "commit", "-q", "--allow-empty", "-m", "Switch the cache to sqlite"],
                       check=True, env=self.env)
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "DECISIONS.md").write_text(
            "# Decisions\n\n## 2026-11-20: storage\n\n- **sqlite over redis:** one file, no server.\n")

    def tearDown(self):
        shutil.rmtree(self.home)

    def recall(self, *args):
        return subprocess.run([sys.executable, RECALL, *args], capture_output=True, text=True, env=self.env)

    def transcript(self, cwd, lines, sid="abcdef12-0000-0000-0000-000000000000"):
        folder = self.home / ".claude" / "projects" / "x"
        folder.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "mode", "sessionId": sid}]
        for i, (kind, content) in enumerate(lines):
            rows.append({"type": kind, "cwd": str(cwd), "gitBranch": "feat/cache",
                         "timestamp": f"2026-11-2{i % 3 + 1}T10:00:00Z", "message": {"content": content}})
        path = folder / f"{sid}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return path

    def digests(self):
        return sorted((self.home / ".claude" / "handoffs" / "sessions").rglob("*.md"))

    def test_a_digest_keeps_what_was_said_and_done_and_drops_secrets(self):
        self.transcript(self.repo, [
            ("user", "Why is the cache slow? my token=ghp_abcdefghijklmnopqrstuvwxyz0123 btw"),
            ("assistant", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/w/cache.py"}}]),
            ("user", [{"type": "tool_result", "content": "Opened https://github.com/acme/widget/pull/7"}]),
            ("user", "<bash-stdout>noise</bash-stdout>"),
            ("assistant", [{"type": "text", "text": "Moved it to sqlite."}]),
        ])
        self.recall("index")
        [d] = self.digests()
        self.assertEqual(d.relative_to(d.parents[2]).as_posix(), "acme/widget/2026-11-21-abcdef12-0000-0000-0000-000000000000.md")
        text = d.read_text()
        self.assertIn("> Why is the cache slow? my token=[redacted] btw", text)
        self.assertNotIn("ghp_", text)
        self.assertNotIn("noise", text)
        self.assertIn("= Moved it to sqlite.", text)
        self.assertIn("edited /w/cache.py", text)
        self.assertIn("pr https://github.com/acme/widget/pull/7", text)
        self.assertIn("branch feat/cache", text)

    def test_index_skips_unchanged_transcripts_and_sessions_outside_home(self):
        self.transcript("/tmp", [("user", "scratch")])
        self.assertIn("0 digest(s)", self.recall("index").stdout)
        self.transcript(self.repo, [("user", "hello")], sid="22222222-0000")
        self.assertIn("1 digest(s)", self.recall("index").stdout)
        self.assertIn("0 digest(s)", self.recall("index").stdout)

    def test_nothing_is_indexed_until_sync_is_set_up(self):
        shutil.rmtree(self.home / ".claude" / "handoffs" / ".git")
        self.transcript(self.repo, [("user", "hello")])
        self.recall("index")
        self.assertEqual(self.digests(), [])

    def test_search_finds_sessions_commits_and_decisions_newest_first(self):
        self.transcript(self.repo, [("user", "let's try SQLite for the cache")])
        self.recall("index")
        out = self.recall("search", "sqlite").stdout
        kinds = [l.split()[0] for l in out.splitlines() if not l.startswith(" ")]
        self.assertEqual(sorted(kinds), ["commit", "decision", "session"])
        self.assertIn("> let's try SQLite for the cache", out)
        self.assertIn("Switch the cache to sqlite", out)
        self.assertIn("sqlite over redis", out)
        self.assertEqual(kinds[-1], "decision")   # 2026-11-20, the oldest
        self.assertIn("nothing found", self.recall("search", "sqlite", "--repo", "acme/other").stdout)
        self.assertNotIn("decision", self.recall("search", "sqlite", "--since", "2026-11-21").stdout)

    def test_show_prints_a_digest_by_its_id(self):
        self.transcript(self.repo, [("user", "hello")])
        self.recall("index")
        out = self.recall("show", "abcdef").stdout
        self.assertIn("> hello", out)
        self.assertIn("raw transcript on this machine", out)

    def test_a_pasted_block_is_kept_only_as_its_line_count(self):
        self.transcript(self.repo, [("user", "ufw works:\n\n<pasted_content id=\"a2b2\">\n$ sudo ufw allow 22\n"
                                             "[sudo] password for t: hunter2\nRule added\n</pasted_content>\n\nnext?")])
        self.recall("index")
        [d] = self.digests()
        self.assertIn("> ufw works: [pasted 3 lines] next?", d.read_text())
        self.assertNotIn("hunter2", d.read_text())

    def reply(self, mid, model, ts, entry="cli", **usage):
        return {"type": "assistant", "cwd": str(self.repo), "timestamp": ts, "entrypoint": entry,
                "message": {"id": mid, "model": model, "usage": usage,
                            "content": [{"type": "text", "text": "ok"}]}}

    def write_session(self, sid, ts, replies, subagent=()):
        folder = self.home / ".claude" / "projects" / "x"
        (folder / sid / "subagents").mkdir(parents=True, exist_ok=True)
        rows = [{"type": "user", "cwd": str(self.repo), "timestamp": ts, "message": {"content": "go"}},
                {"type": "user", "cwd": str(self.repo), "timestamp": ts, "message": {"content": "more"}}, *replies]
        (folder / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (folder / sid / "subagents" / "agent-1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in subagent))

    def test_the_digest_records_tokens_turns_and_api_price_cost(self):
        t = "2026-11-23T10:00:00Z"
        call = dict(input_tokens=1000, cache_read_input_tokens=1_000_000, output_tokens=10_000,
                    cache_creation_input_tokens=100_000, cache_creation={"ephemeral_1h_input_tokens": 100_000})
        self.write_session("aaaaaaaa-1", t, [
            self.reply("m1", "claude-opus-5-5", t, **call),
            self.reply("m1", "claude-opus-5-5", t, **call),   # a streamed reply repeats its usage
            self.reply("m2", "claude-opus-5-5", t, input_tokens=0, output_tokens=1000, speed="fast"),
            self.reply("m3", "<synthetic>", t, input_tokens=0, output_tokens=0),
            self.reply("m4", "claude-next-9", t, input_tokens=5, output_tokens=5),
        ], subagent=[self.reply("s1", "claude-haiku-5-5", t, input_tokens=200_000, output_tokens=0)])
        self.recall("index")
        [d] = self.digests()
        # opus 5.5: 1000*4 + 1M*4*0.05 + 100k*4*2 + 10k*20 = 4,000 + 200,000 + 800,000 + 200,000 = $1.204
        # fast: 1000*40 = $0.04; haiku 5.5 over 100k: 200k*0.5 = $0.10; the unknown model unpriced
        self.assertIn("usage turns 2 calls 4 input 201005 cache_read 1000000 cache_write 100000 output 11005 "
                      "peak 1101000 cost 1.344 via cli unpriced claude-next-9", d.read_text())

    def test_a_new_minor_version_is_not_priced_as_its_predecessor(self):
        t = "2026-12-22T10:00:00Z"
        call = dict(input_tokens=0, cache_read_input_tokens=1_000_000, output_tokens=10_000)
        self.write_session("aaaaaaaa-1", t, [
            self.reply("m1", "claude-opus-5-6", t, **call),             # $0.20 + $0.20
            self.reply("m2", "claude-sonnet-5-6-20261221", t, **call),  # $0.10 + $0.10
            self.reply("m3", "claude-opus-5-99", t, **call),
        ])
        self.recall("index")
        [d] = self.digests()
        self.assertIn("cost 0.6 via cli unpriced claude-opus-5-99", d.read_text())

    def test_usage_report_trends_weeks_and_lists_sessions(self):
        cheap = dict(input_tokens=0, output_tokens=100_000)   # sonnet 5.5: $1.00
        self.write_session("aaaaaaaa-1", "2026-11-17T10:00:00Z", [self.reply("a", "claude-sonnet-5-5", "2026-11-17T10:00:00Z", **cheap)])
        self.write_session("bbbbbbbb-2", "2026-11-23T10:00:00Z", [self.reply("b", "claude-sonnet-5-5", "2026-11-23T10:00:00Z", **cheap)])
        self.write_session("cccccccc-3", "2026-11-24T10:00:00Z", [
            self.reply("c", "claude-sonnet-5-5", "2026-11-24T10:00:00Z", entry="sdk-cli", input_tokens=0, output_tokens=300_000)])
        self.recall("index")
        old = self.home / ".claude" / "handoffs" / "sessions" / "acme" / "widget" / "2026-11-01-dddddddd.md"
        old.write_text("session dddddddd\n> before usage was recorded\n")
        self.assertEqual(self.recall("usage").stdout,
                         "week        sessions  headless  turns  tokens   cost  median: tokens  peak   cost\n"
                         "2026-11-16         1         0      2    100k  $1.00            100k     0  $1.00\n"
                         "2026-11-23         2         1      4    400k  $4.00            200k     0  $2.00\n"
                         "total              3         1      6    500k  $5.00            100k     0  $1.00\n"
                         "\n(1 digest(s) from before recall recorded usage left out)\n"
                         "(cost at API prices; tokens count cache reads, so cost is the number to compare)\n")
        out = self.recall("usage", "--sessions", "--since", "2026-11-24").stdout
        self.assertIn("2026-11-24  cccccccc  acme/widget  headless      2      1    300k     0  $3.00", out)
        self.assertNotIn("bbbbbbbb", out)
        self.assertTrue(self.recall("usage", "--by", "month").stdout.startswith("month"))
        self.assertNotEqual(self.recall("usage", "--by", "year").returncode, 0)
        self.assertIn("nothing found", self.recall("search", "headless").stdout)   # usage lines aren't searched


class RedactTest(unittest.TestCase):
    """Unlabelled secrets go; hashes, IDs, names and paths stay."""
    from importlib.machinery import SourceFileLoader
    recall = SourceFileLoader("recall", str(RECALL)).load_module()

    def test_random_looking_tokens_are_redacted_wherever_they_are(self):
        for token in ["kX9vQ2mZ7rT4wB8nL3pY6s",                       # 22, base62
                      "3eawUZomkIR4Zy3e/GFvFDX9Yp7aoBm7",               # base64
                      "Zx81kq_Pw0vN-4mRtY2hJ9cB5dLs6aQe"]:              # base64url
            for text in [token, f"use {token} here", f"({token}).", f"key: '{token}'"]:
                self.assertNotIn(token, self.recall.redact(text), text)

    def test_hashes_ids_names_and_paths_are_kept(self):
        for text in ["017ab91c0d4e5f60718293a4b5c6d7e8f9a0b1c2",       # commit SHA
                     "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",   # sha256
                     "12345678-1c81-4bb5-a36a-0123456789ab",           # session / job UUID
                     "job-20261128-0412-autopilot",
                     "toolu_01Rva5C7mJa2WMRc7EctzRkH", "https://claude.ai/code/session_01Ab3Cd5Ef7Gh9Jk2Mn4Pq6R",
                     "ThisIsAVeryLongClassNameForTesting2", "MachineGuardRefusedLowDisk42",
                     "Linux-7.3.6-arch1-1-x86_64Release", "x86_64-unknown-linux-gnu2Build",
                     "bin/autopilotlib/Notify2Templates.py", "claude-opus-5-5-20261001",
                     "test_a_digest_keeps_what_was_said_and_done"]:
            self.assertEqual(self.recall.redact(text), text)
