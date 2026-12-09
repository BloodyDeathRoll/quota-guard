#!/usr/bin/env python3
"""quota-guard: keep Claude Code multi-agent runs intact across usage limits.

Runs as a Claude Code hook (`quota_guard.py hook`, event JSON on stdin) and as
its own detached waiter (`quota_guard.py wait <session_id>`).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

STATE = Path(
    os.environ.get("QUOTA_GUARD_HOME")
    or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "quota-guard"
)
# Claude Code's own auto-continue fires about a minute after the reset.
GRACE = float(os.environ.get("QUOTA_GUARD_GRACE", 90))
POLL = float(os.environ.get("QUOTA_GUARD_POLL", 30))
HEADLESS = os.environ.get("QUOTA_GUARD_HEADLESS", "1") != "0"
HORIZON = 8 * 86400  # weekly limits reset within 7 days
KEEP_DAYS = 30
EXCERPT = 500
PROMPT = (
    "Your usage limit has reset. Continue the task you were working on when the "
    "limit was reached; do not repeat work that is already complete."
)
MODES = {"acceptEdits", "auto", "bypassPermissions", "dontAsk", "plan"}
# Per-session variables of the dead parent session; a resumed run must not inherit them.
STALE_ENV = (
    "CLAUDECODE CLAUDE_PID CLAUDE_CODE_SESSION_ID CLAUDE_CODE_CHILD_SESSION "
    "CLAUDE_CODE_MESSAGING_SOCKET CLAUDE_CODE_MESSAGING_TOKEN CLAUDE_CODE_ENTRYPOINT "
    "CLAUDE_CODE_SESSION_ATTENDED CLAUDE_CODE_EXECPATH"
).split()


def sdir(sid):
    if not re.fullmatch(r"[\w-]+", sid or ""):
        raise ValueError(f"bad session id: {sid!r}")
    d = STATE / sid
    d.mkdir(parents=True, exist_ok=True)
    return d


def load(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def tail(path, nbytes=2_000_000):
    """Parsed JSONL entries from the end of a transcript; partial lines are skipped."""
    try:
        with open(os.path.expanduser(str(path)), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - nbytes))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def quota_reset(transcript, now=None, max_age=300):
    """Epoch seconds when the limit resets, if the transcript just recorded a usage-limit stop."""
    now = now or time.time()
    for e in reversed(tail(transcript)):
        if not isinstance(e, dict) or e.get("apiError") != "usage_limit_reached":
            continue
        try:
            ts = datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).timestamp()
            reset = float(e["apiErrorParams"]["rate_limit_info"]["resetsAt"])
        except (KeyError, TypeError, ValueError):
            return None
        return reset if now - ts <= max_age else None
    return None


def owner_pid():
    """PID of the Claude Code process that ran this hook."""
    if os.environ.get("CLAUDE_PID", "").isdigit():
        return int(os.environ["CLAUDE_PID"])
    pid = os.getppid()
    for _ in range(6):
        out = subprocess.run(
            ["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.split(None, 1)
        if len(out) < 2:
            return None
        if "claude" in out[1].lower():
            return pid
        pid = int(out[0])
    return None


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def agent_transcript(aid, main_transcript):
    base = os.path.expanduser(str(main_transcript))
    return os.path.join(base[: -len(".jsonl")], "subagents", f"agent-{aid.removeprefix('agent-')}.jsonl")


def on_subagent(inp):
    stop = inp["hook_event_name"] == "SubagentStop"
    rec = {"t": time.time(), "ev": "stop" if stop else "start",
           "agent_id": inp["agent_id"], "agent_type": inp.get("agent_type")}
    if stop:
        rec["transcript"] = inp.get("agent_transcript_path")
        rec["result"] = inp.get("last_assistant_message")
    fd = os.open(sdir(inp["session_id"]) / "agents.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(rec) + "\n").encode())  # one write: parallel agents cannot interleave
    finally:
        os.close(fd)


def prune():
    cutoff = time.time() - KEEP_DAYS * 86400
    for d in STATE.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)


def on_stop_failure(inp):
    if inp.get("agent_id") or inp.get("error") != "rate_limit":
        return
    reset = None
    for _ in range(10):  # the transcript is written asynchronously
        reset = quota_reset(inp["transcript_path"])
        if reset:
            break
        time.sleep(0.3)
    if not reset:
        return  # a plain 429, not a usage limit
    d = sdir(inp["session_id"])
    # shortcut: no dead-session resume on Windows (os.kill(pid, 0) kills there); add a tasklist check to support it
    pid = owner_pid() if os.name != "nt" else None
    marker = {"session_id": inp["session_id"], "cwd": inp.get("cwd"),
              "transcript_path": inp["transcript_path"],
              "permission_mode": inp.get("permission_mode"),
              "pid": pid, "resets_at": reset, "created": time.time()}
    tmp = d / f"pending.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(marker))
    os.replace(tmp, d / "pending.json")
    prune()
    if pid and HEADLESS:
        with open(d / "resume.log", "ab") as log:
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "wait", inp["session_id"]],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


def agents(sid, main_transcript):
    recs = {}
    try:
        lines = (STATE / sid / "agents.jsonl").read_text().splitlines()
    except OSError:
        return recs
    for line in lines:
        try:
            r = json.loads(line)
            recs[r["agent_id"]] = r  # last event wins: a resumed agent starts again
        except (ValueError, KeyError, TypeError):
            pass
    for aid, a in recs.items():
        path = a.get("transcript") or (agent_transcript(aid, main_transcript) if main_transcript else None)
        a["transcript"] = path
        last = next((e for e in reversed(tail(path)) if isinstance(e, dict) and e.get("type") == "assistant"), None) if path else None
        a["state"] = "interrupted" if a["ev"] != "stop" or (last or {}).get("apiError") else "done"
        meta = load(os.path.expanduser(path)[: -len(".jsonl")] + ".meta.json") if path else None
        a["desc"] = (meta or {}).get("description") or ""
    return recs


def brief(sid, main_transcript):
    recs = agents(sid, main_transcript)
    if not recs:
        return ""
    out = ["[quota-guard] A usage limit interrupted this session. Subagent state recovered from disk:"]
    for state, head in (
        ("done", "FINISHED - do not run these again; use the saved result:"),
        ("interrupted", "INTERRUPTED - continue each one with SendMessage to its agent id (its transcript "
                        "is intact); do not spawn a replacement:"),
    ):
        rows = [(aid, a) for aid, a in recs.items() if a["state"] == state]
        if not rows:
            continue
        out.append(head)
        for aid, a in rows:
            out.append(f"- {aid} ({a.get('agent_type')}) {a['desc']} | transcript: {a['transcript']}")
            if state == "done" and a.get("result"):
                text = " ".join(str(a["result"]).split())
                out.append(f"  result: {text[:EXCERPT]}{'...' if len(text) > EXCERPT else ''}")
    out.append(f"Full results: {STATE / sid / 'agents.jsonl'} (one JSON line per agent event, field `result`). "
               "A finished agent whose result is a usage-limit message was interrupted: continue it the same way.")
    return "\n".join(out)


def on_prompt(inp):
    d = STATE / inp["session_id"]
    found = False
    for name in ("pending.json", "claimed.json"):
        try:
            (d / name).unlink()
            found = True
        except OSError:
            pass
    if found:
        text = brief(inp["session_id"], inp.get("transcript_path"))
        if text:
            print(text)


def hook():
    inp = json.load(sys.stdin)
    event = inp.get("hook_event_name")
    if event in ("SubagentStart", "SubagentStop"):
        on_subagent(inp)
    elif event == "StopFailure":
        on_stop_failure(inp)
    elif event in ("UserPromptSubmit", "SessionStart"):
        on_prompt(inp)


def wait(sid):
    """Resume the session headless once the limit has reset and its Claude Code process is gone."""
    d = sdir(sid)
    pending = d / "pending.json"
    while True:
        m = load(pending)
        if not m or not m.get("pid"):
            return  # the session continued on its own, or the resume was cancelled
        now = time.time()
        if now > m["resets_at"] + HORIZON:
            return
        if now >= m["resets_at"] + GRACE and not alive(m["pid"]):
            break
        time.sleep(POLL)
    try:
        os.rename(pending, d / "claimed.json")  # atomic: only one waiter resumes
    except OSError:
        return
    cmd = ["claude", "--resume", sid, "-p", PROMPT]
    if m.get("permission_mode") in MODES:
        cmd += ["--permission-mode", m["permission_mode"]]
    env = {k: v for k, v in os.environ.items() if k not in STALE_ENV}
    print(f"[quota-guard {datetime.now().isoformat(timespec='seconds')}] resuming {sid}", flush=True)
    subprocess.run(cmd, cwd=m.get("cwd") or None, env=env, stdin=subprocess.DEVNULL)


def main(argv):
    if argv[1:2] == ["wait"] and len(argv) == 3:
        return wait(argv[2])
    if argv[1:] == ["hook"]:
        try:
            hook()
        except Exception as e:  # a hook must never break the session
            try:
                STATE.mkdir(parents=True, exist_ok=True)
                with open(STATE / "errors.log", "a") as f:
                    f.write(f"{datetime.now().isoformat()} {type(e).__name__}: {e}\n")
            except OSError:
                pass
        return 0
    print("usage: quota_guard.py hook | wait <session_id>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
