import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "quota_guard.py"
SID = "11111111-2222-3333-4444-555555555555"


def limit_entry(reset, ts=None):
    ts = ts or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {"type": "assistant", "timestamp": ts, "apiError": "usage_limit_reached",
            "apiErrorParams": {"rate_limit_info": {"status": "rejected", "resetsAt": reset}}}


class QuotaGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "state"
        self.transcript = self.tmp / "proj" / f"{SID}.jsonl"
        (self.tmp / "proj" / SID / "subagents").mkdir(parents=True)
        self.transcript.write_text("")
        bindir = self.tmp / "bin"
        bindir.mkdir()
        fake = bindir / "claude"  # records how the waiter would resume the session
        fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$PWD" "$@" > "{self.tmp}/claude.args"\n'
                        f'env > "{self.tmp}/claude.env"\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.env = {**os.environ, "QUOTA_GUARD_HOME": str(self.state), "QUOTA_GUARD_GRACE": "0",
                    "QUOTA_GUARD_POLL": "0.1", "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}

    def hook(self, event, env=None, **fields):
        inp = {"session_id": SID, "transcript_path": str(self.transcript), "cwd": str(self.tmp),
               "permission_mode": "acceptEdits", "hook_event_name": event, **fields}
        r = subprocess.run([sys.executable, str(SCRIPT), "hook"], input=json.dumps(inp),
                           capture_output=True, text=True, env=env or self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def agent_file(self, aid, entries, desc):
        base = self.tmp / "proj" / SID / "subagents" / f"agent-{aid}"
        base.with_suffix(".jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))
        base.with_suffix(".meta.json").write_text(json.dumps({"description": desc}))
        return str(base.with_suffix(".jsonl"))

    def dead_pid(self):
        p = subprocess.Popen(["true"])
        p.wait()
        return p.pid

    def wait_for(self, path, seconds=10):
        end = time.time() + seconds
        while time.time() < end and not path.exists():
            time.sleep(0.05)
        return path.exists()

    def test_brief_separates_finished_from_interrupted(self):
        done = self.agent_file("aaa", [{"type": "assistant"}], "map the API")
        self.agent_file("bbb", [limit_entry(1)], "write the tests")
        self.agent_file("ccc", [{"type": "assistant"}], "audit deps")
        for aid in ("aaa", "bbb", "ccc"):
            self.hook("SubagentStart", agent_id=aid, agent_type="general-purpose")
        self.hook("SubagentStop", agent_id="aaa", agent_type="general-purpose",
                  agent_transcript_path=done, last_assistant_message="API has 3 routes")
        # bbb stopped on the limit itself; ccc never stopped
        self.hook("SubagentStop", agent_id="bbb", agent_type="general-purpose",
                  last_assistant_message="You've hit your 5-hour limit")

        self.assertEqual(self.hook("UserPromptSubmit", prompt="hi"), "", "no limit hit: stay silent")

        (self.state / SID / "pending.json").write_text("{}")
        out = self.hook("UserPromptSubmit", prompt="continue")
        finished, interrupted = out.split("INTERRUPTED")
        self.assertIn("aaa", finished)
        self.assertIn("map the API", finished)
        self.assertIn("API has 3 routes", finished)
        self.assertNotIn("bbb", finished)
        self.assertNotIn("ccc", finished)
        self.assertIn("bbb", interrupted)
        self.assertIn("ccc", interrupted)
        self.assertFalse((self.state / SID / "pending.json").exists())
        self.assertEqual(self.hook("UserPromptSubmit", prompt="again"), "", "brief is shown once")

    def test_restarted_agent_counts_as_interrupted(self):
        self.hook("SubagentStart", agent_id="aaa")
        self.hook("SubagentStop", agent_id="aaa", last_assistant_message="partial")
        self.hook("SubagentStart", agent_id="aaa")
        (self.state / SID / "pending.json").write_text("{}")
        out = self.hook("SessionStart", source="resume")
        self.assertNotIn("FINISHED", out)
        self.assertIn("aaa", out.split("INTERRUPTED")[1])

    def test_usage_limit_resumes_dead_session(self):
        self.transcript.write_text(json.dumps(limit_entry(time.time() - 5)) + "\n")
        env = {**self.env, "CLAUDE_PID": str(self.dead_pid()), "CLAUDE_CODE_SESSION_ID": "stale"}
        self.hook("StopFailure", env=env, error="rate_limit")
        self.assertTrue(self.wait_for(self.tmp / "claude.args"), "waiter did not resume the session")
        self.wait_for(self.tmp / "claude.env")
        args = (self.tmp / "claude.args").read_text().splitlines()
        self.assertEqual(os.path.realpath(args[0]), os.path.realpath(self.tmp))
        self.assertEqual(args[1:3], ["--resume", SID])
        self.assertEqual(args[-2:], ["--permission-mode", "acceptEdits"])
        self.assertNotIn("CLAUDE_CODE_SESSION_ID=", (self.tmp / "claude.env").read_text())
        self.assertFalse((self.state / SID / "pending.json").exists())

    def test_live_session_is_left_to_claude_code(self):
        self.transcript.write_text(json.dumps(limit_entry(time.time() - 5)) + "\n")
        self.hook("StopFailure", env={**self.env, "CLAUDE_PID": str(os.getpid())}, error="rate_limit")
        self.assertTrue((self.state / SID / "pending.json").exists())
        time.sleep(1)
        self.assertFalse((self.tmp / "claude.args").exists(), "resumed a session that is still open")
        self.hook("UserPromptSubmit", prompt="continue")  # Claude Code's own auto-continue
        time.sleep(0.5)
        self.assertFalse((self.tmp / "claude.args").exists())

    def test_waits_for_the_reset(self):
        self.transcript.write_text(json.dumps(limit_entry(time.time() + 3600)) + "\n")
        self.hook("StopFailure", env={**self.env, "CLAUDE_PID": str(self.dead_pid())}, error="rate_limit")
        time.sleep(1)
        self.assertFalse((self.tmp / "claude.args").exists(), "resumed before the limit reset")
        (self.state / SID / "pending.json").unlink()  # cancel; the waiter exits

    def test_other_failures_are_ignored(self):
        old = datetime.fromtimestamp(time.time() - 3600, timezone.utc).isoformat().replace("+00:00", "Z")
        self.transcript.write_text(json.dumps(limit_entry(time.time() - 5, ts=old)) + "\n")
        self.hook("StopFailure", error="rate_limit")  # plain 429; the limit entry is an old one
        self.hook("StopFailure", error="server_error")
        self.assertFalse((self.state / SID / "pending.json").exists())

    def test_bad_input_never_fails_the_hook(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "hook"], input="not json",
                           capture_output=True, text=True, env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.hook("SubagentStop", agent_id="x", session_id="../../etc")
        self.assertFalse((self.tmp / "etc").exists())


if __name__ == "__main__":
    unittest.main()
