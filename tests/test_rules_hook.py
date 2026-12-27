"""Tests for bin/rules-hook. Run: python3 -m unittest discover -s tests"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLKIT = Path(__file__).resolve().parent.parent
HOOK = TOOLKIT / "bin" / "rules-hook"
NOREPLY = "12345+you@users.noreply.github.com"


class Base(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.env = {**os.environ, "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1",
                    "RULES_HOOK_DIR": str(self.home / "state")}
        self.env.pop("RULES_HOOK_EMAIL", None)
        self.env.pop("RULES_HOOK_TOKENS", None)

    def tearDown(self):
        shutil.rmtree(self.home)

    def hook(self, kind, payload):
        r = subprocess.run([sys.executable, HOOK, kind], input=json.dumps(payload) if not
                           isinstance(payload, str) else payload, text=True, capture_output=True,
                           env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None


class BashHookTest(Base):
    def denied(self, command, cwd=None):
        out = self.hook("bash", {"tool_name": "Bash", "tool_input": {"command": command},
                                 "cwd": str(cwd or self.home)})
        if out is None:
            return None
        h = out["hookSpecificOutput"]
        self.assertEqual((h["hookEventName"], h["permissionDecision"]), ("PreToolUse", "deny"))
        return h["permissionDecisionReason"]

    def git(self, repo, *args):
        subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, env=self.env)

    def repo(self, email):
        repo = self.home / "repo"
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True, env=self.env)
        self.git(repo, "config", "user.email", email)
        self.git(repo, "config", "user.name", "t")
        return repo

    def test_heavy_jobs_outside_machine_guard_are_denied_with_the_fix(self):
        reason = self.denied("cd app && RUST_LOG=1 timeout 600 cargo +nightly build --release 2>&1 | tail -5")
        self.assertIn("`cargo +nightly build --release` is a heavy job", reason)
        self.assertIn("machine-guard run --label '<what>' -- cargo +nightly build --release`", reason)
        for command in ["make -j8", "npm run build", "pnpm test", "npm test", "yarn run test:unit",
                        "cmake --build build", "go test ./...", "docker build .", "makepkg -si",
                        "x=$(cargo test)", "bash -c 'cargo clippy --all-targets'", "ls; ninja"]:
            with self.subTest(command=command):
                self.assertIsNotNone(self.denied(command))

    def test_light_guarded_and_quoted_commands_pass(self):
        for command in ["machine-guard run --label build -- cargo build",
                        "machine-guard run -- bash -c 'make && make test'",
                        "local-ci --dry-run", "npm run lint", "npm install", "cargo fmt --check",
                        "cargo --version", "make --version", "cargo build --help", "echo 'cargo build; make'", "git log --grep make",
                        "python3 -m unittest discover -s tests",
                        "cat > notes.md <<'EOF'\ncargo build\nmake\nEOF",
                        "autopilot add --name bench - <<EOF\ncargo bench\nEOF", "echo 'unbalanced"]:
            with self.subTest(command=command):
                self.assertIsNone(self.denied(command))

    def test_long_jobs_go_to_autopilot_even_under_machine_guard(self):
        for command in ["cargo bench", "machine-guard run -- hyperfine 'tool x'"]:
            with self.subTest(command=command):
                self.assertIn("is a long job", self.denied(command))
                self.assertIn("autopilot add", self.denied(command))

    def test_commit_needs_the_noreply_email(self):
        repo = self.repo("someone@gmail.com")
        reason = self.denied(f"git -C {repo} commit -m x")
        self.assertIn("user.email is someone@gmail.com", reason)
        self.assertIn(f"git config --global user.email '<id>+<name>@users.noreply.github.com'", reason)
        self.assertIsNotNone(self.denied("git commit -m x", cwd=repo))
        self.git(repo, "config", "user.email", NOREPLY)
        self.assertIsNone(self.denied(f"cd {repo} && git add -A && git commit -m x"))
        self.assertIn("me@x.com", self.denied(f"git -C {repo} -c user.email=me@x.com commit -m x"))
        self.assertIn("--author uses a@b.c", self.denied(f"git -C {repo} commit --author='A <a@b.c>' -m x"))
        self.assertIsNone(self.denied(f"git -C {self.home} commit -m x"), "not a repo: git says so")

    def test_a_set_address_is_the_only_one_allowed(self):
        repo = self.repo(NOREPLY)
        self.env["RULES_HOOK_EMAIL"] = "work@example.com"
        self.assertIn("authored as work@example.com", self.denied(f"git -C {repo} commit -m x"))
        self.git(repo, "config", "user.email", "work@example.com")
        self.assertIsNone(self.denied(f"git -C {repo} commit -m x"))

    def test_push_checks_every_commit_not_yet_on_a_remote(self):
        repo = self.repo("someone@gmail.com")
        remote = self.home / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True, env=self.env)
        self.git(repo, "remote", "add", "origin", str(remote))
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "old")
        self.git(repo, "push", "-q", "origin", "main")
        self.git(repo, "config", "user.email", NOREPLY)
        self.assertIsNone(self.denied("git push", cwd=repo), "the old commit is already pushed")
        self.git(repo, "-c", "user.email=someone@gmail.com", "commit", "-q", "--allow-empty", "-m", "new")
        reason = self.denied("local-ci push -u origin main", cwd=repo)
        self.assertIn("someone@gmail.com", reason)
        self.assertIn("--reset-author", reason)
        self.assertIsNotNone(self.denied(f"git -C {repo} push"))
        self.git(repo, "commit", "-q", "--amend", "--allow-empty", "--no-edit", "--reset-author")
        self.assertIsNone(self.denied("git push origin main", cwd=repo))

    def test_other_tools_and_bad_input_pass(self):
        self.assertIsNone(self.hook("bash", {"tool_name": "Read", "tool_input": {"file_path": "/x"}}))
        self.assertIsNone(self.hook("bash", "not json"))


class StopHookTest(Base):
    def transcript(self, *turns):
        """turns: context tokens of each main-thread turn, or 'handoff' for a handoff call."""
        path = self.home / "t.jsonl"
        lines = [{"type": "user", "message": {"content": "hi"}}]
        for t in turns:
            if isinstance(t, str) and t.startswith("bash:"):
                lines.append({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": t[5:]}}]}})
            elif t == "handoff":
                lines.append({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Skill", "input": {"skill": "handoff"}}]}})
            elif t == "sidechain":
                lines.append({"type": "assistant", "isSidechain": True,
                              "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": 10}}})
            else:
                lines.append({"type": "assistant", "message": {"usage": {
                    "input_tokens": 2, "cache_read_input_tokens": t - 1002,
                    "cache_creation_input_tokens": 1000, "output_tokens": 900}, "content": []}})
        path.write_text("".join(json.dumps(x) + "\n" for x in lines))
        return path

    def stop(self, path, session="s1", **extra):
        return self.hook("stop", {"session_id": session, "transcript_path": str(path), **extra})

    def test_blocks_once_past_150k_and_tells_claude_to_hand_off(self):
        path = self.transcript(80_000, 151_000, "sidechain")
        out = self.stop(path)
        self.assertEqual(out["decision"], "block")
        self.assertIn("151k tokens, past the 150k handoff point", out["reason"])
        self.assertIn("handoff skill", out["reason"])
        self.assertIsNone(self.stop(path), "not again at the same size")
        self.assertEqual(self.stop(path, session="s2")["decision"], "block")

    def test_under_the_line_or_already_handed_off_passes(self):
        self.assertIsNone(self.stop(self.transcript(149_999)))
        self.assertIsNone(self.stop(self.transcript(151_000, "handoff", 152_000)))
        self.assertIsNone(self.stop(self.transcript(151_000), stop_hook_active=True))
        self.assertIsNone(self.stop(self.home / "missing.jsonl"))
        self.assertIsNone(self.hook("stop", "not json"))

    def test_only_running_handoff_save_counts_not_mentioning_it(self):
        self.assertIsNone(self.stop(self.transcript(151_000, "bash:cd x && handoff save <<'EOF'\nGoal: y\nEOF")))
        out = self.stop(self.transcript(151_000, "bash:echo 'run handoff save later'"))
        self.assertEqual(out["decision"], "block")

    def test_a_handoff_before_the_context_passed_the_line_does_not_count(self):
        out = self.stop(self.transcript(40_000, "handoff", 60_000, 155_000))
        self.assertEqual(out["decision"], "block")

    def test_repeats_each_50k_after_the_last_reminder_or_handoff(self):
        self.assertIsNotNone(self.stop(self.transcript(151_000)))
        self.assertIsNone(self.stop(self.transcript(151_000, 200_999)))
        self.assertIn("201k tokens", self.stop(self.transcript(151_000, 201_000))["reason"])
        self.assertIsNone(self.stop(self.transcript(201_000, 210_000, "handoff", 259_000)))
        self.assertIsNotNone(self.stop(self.transcript(201_000, 210_000, "handoff", 260_000)))

    def test_a_compacted_session_is_reminded_when_it_passes_the_line_again(self):
        self.assertIsNotNone(self.stop(self.transcript(300_000)))
        self.assertIsNone(self.stop(self.transcript(300_000, 40_000)))
        self.assertIsNotNone(self.stop(self.transcript(300_000, 40_000, 155_000)))

    def batch(self, path, **extra):
        out = self.hook("batch", {"session_id": "s1", "transcript_path": str(path), **extra})
        if out is None:
            return None
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolBatch")
        return out["hookSpecificOutput"]["additionalContext"]

    def test_a_long_turn_is_reminded_between_tool_calls_and_the_stop_still_blocks(self):
        self.assertIsNone(self.batch(self.transcript(149_999)))
        path = self.transcript(151_000)
        self.assertIsNone(self.batch(path, agent_id="a1"), "a subagent has its own context")
        self.assertIn("151k tokens, past the 150k handoff point", self.batch(path))
        self.assertIsNone(self.batch(path))
        self.assertIsNotNone(self.stop(path))
        self.assertIsNotNone(self.batch(self.transcript(151_000, 201_000)))

    def test_a_last_call_larger_than_the_tail_is_still_found(self):
        path = self.transcript(151_000)
        with path.open("a") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "x" * (2 << 20)}}) + "\n")
        self.assertIsNotNone(self.batch(path))


if __name__ == "__main__":
    unittest.main()
