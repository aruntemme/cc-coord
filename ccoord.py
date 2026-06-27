#!/usr/bin/env python3
"""
ccoord — a coordination layer for running multiple Claude Code agents in one repo.

It gives independently-launched CC sessions a shared, live awareness of each other:
  - who is running (heartbeats)
  - what task each agent owns
  - which files each agent has claimed (advisory — never blocks)
  - an append-only decision log so agents inherit each other's choices

Design notes
------------
* Storage lives at `git rev-parse --git-common-dir`/cc-coord, which resolves to the
  SAME path for every worktree of a repo. So agents in separate worktrees and agents
  in the same checkout all share one registry with zero config. Override with
  $CC_COORD_DIR if you want it elsewhere (e.g. across unrelated repos).
* Enforcement is ADVISORY: claims produce warnings, never hard blocks. A stale claim
  can never wedge another agent.
* No daemon. State is plain files; concurrency is handled with atomic writes and
  per-claim files so agents rarely contend.

Subcommands (most are meant to be wired to Claude Code hooks; some are for humans):
  status                      Human-readable view of active agents, claims, decisions.
  decide "<text>"             Record an architectural decision into the shared log.
  hook-session-start          (SessionStart hook) register + emit context to the agent.
  hook-pre-tool               (PreToolUse hook)  warn if a file is claimed by another.
  hook-post-tool              (PostToolUse hook) claim touched file + refresh heartbeat.
  task "<text>"               Set/replace this agent's current task description.

Hook subcommands read Claude Code's hook JSON from stdin and emit hook JSON to stdout.
"""

import sys, os, json, time, hashlib, subprocess, glob

STALE_SECONDS = 15 * 60          # an agent with no heartbeat within this window is "gone"
DECISIONS_TAIL = 12              # how many recent decisions to surface on session start


# ----------------------------------------------------------------------------- paths

def coord_dir():
    env = os.environ.get("CC_COORD_DIR")
    if env:
        base = env
    else:
        try:
            common = subprocess.check_output(
                ["git", "rev-parse", "--git-common-dir"],
                stderr=subprocess.DEVNULL, text=True,
            ).strip()
        except Exception:
            # Not a git repo — fall back to a per-cwd dir so the tool still works.
            common = os.path.join(os.getcwd(), ".git-less")
        if not os.path.isabs(common):
            common = os.path.abspath(common)
        base = os.path.join(common, "cc-coord")
    for sub in ("agents", "claims"):
        os.makedirs(os.path.join(base, sub), exist_ok=True)
    return base


def agents_dir():   return os.path.join(coord_dir(), "agents")
def claims_dir():   return os.path.join(coord_dir(), "claims")
def decisions_log(): return os.path.join(coord_dir(), "decisions.log")


# ------------------------------------------------------------------------- identity

def agent_id(hook=None):
    """Stable id for this agent. Prefer CC's session_id, then env, then pid."""
    if hook and hook.get("session_id"):
        return str(hook["session_id"])[:16]
    if os.environ.get("CC_AGENT_ID"):
        return os.environ["CC_AGENT_ID"][:16]
    return "pid-%d" % os.getppid()


def short(aid):
    return aid[:8]


# ----------------------------------------------------------------------------- io

def atomic_write(path, data):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def now():
    return time.time()


# --------------------------------------------------------------------- agent state

def load_agent(aid):
    return read_json(os.path.join(agents_dir(), aid + ".json"), default=None)


def save_agent(rec):
    atomic_write(os.path.join(agents_dir(), rec["id"] + ".json"),
                 json.dumps(rec, indent=2))


def touch(aid, cwd=None, task=None):
    """Create/refresh this agent's heartbeat record."""
    rec = load_agent(aid) or {"id": aid, "started": now(), "task": None, "cwd": None}
    rec["last_seen"] = now()
    if cwd is not None:
        rec["cwd"] = cwd
    if task is not None:
        rec["task"] = task
    save_agent(rec)
    return rec


def active_agents(exclude=None):
    out = []
    for p in glob.glob(os.path.join(agents_dir(), "*.json")):
        rec = read_json(p)
        if not rec:
            continue
        if now() - rec.get("last_seen", 0) > STALE_SECONDS:
            continue
        if exclude and rec["id"] == exclude:
            continue
        out.append(rec)
    return sorted(out, key=lambda r: r.get("started", 0))


# --------------------------------------------------------------------------- claims

def claim_path(file_path):
    h = hashlib.sha1(os.path.abspath(file_path).encode()).hexdigest()[:16]
    return os.path.join(claims_dir(), h + ".json")


def claim_file(aid, file_path):
    atomic_write(claim_path(file_path),
                 json.dumps({"file": os.path.abspath(file_path),
                             "agent": aid, "ts": now()}, indent=2))


def claim_owner(file_path):
    """Return the live owning record for a file, or None. Ignores self/stale."""
    rec = read_json(claim_path(file_path))
    if not rec:
        return None
    owner = load_agent(rec["agent"])
    if not owner or now() - owner.get("last_seen", 0) > STALE_SECONDS:
        return None
    return rec


def active_claims():
    out = []
    for p in glob.glob(os.path.join(claims_dir(), "*.json")):
        rec = read_json(p)
        if not rec:
            continue
        owner = load_agent(rec.get("agent", ""))
        if not owner or now() - owner.get("last_seen", 0) > STALE_SECONDS:
            continue
        out.append(rec)
    return out


# ------------------------------------------------------------------------ decisions

def add_decision(aid, text):
    line = json.dumps({"ts": now(), "agent": aid, "text": text})
    with open(decisions_log(), "a") as f:
        f.write(line + "\n")


def recent_decisions(n):
    try:
        with open(decisions_log()) as f:
            lines = f.readlines()
    except Exception:
        return []
    out = []
    for ln in lines[-n:]:
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


def ago(ts):
    s = int(now() - ts)
    if s < 60:   return "%ds ago" % s
    if s < 3600: return "%dm ago" % (s // 60)
    return "%dh ago" % (s // 3600)


# ----------------------------------------------------------------- hook plumbing

def read_hook():
    try:
        return json.load(sys.stdin)
    except Exception:
        return {}


def emit_context(text, visible=None):
    """SessionStart: inject `text` into the agent's context (silent to the user),
    and optionally print `visible` to the user's terminal via systemMessage."""
    out = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }
    }
    if visible:
        out["systemMessage"] = visible
    print(json.dumps(out))


def emit_pre_warning(text):
    """PreToolUse: surface a warning to the agent without blocking the tool."""
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",          # advisory — never block
            "permissionDecisionReason": text,
        },
    }
    if text:
        # surface to the model (newer CC) AND to the user transcript
        out["hookSpecificOutput"]["additionalContext"] = text
        out["systemMessage"] = text
    print(json.dumps(out))


# ------------------------------------------------------------------- subcommands

def cmd_status():
    base = coord_dir()
    ags = active_agents()
    print("cc-coord registry: %s\n" % base)
    if not ags:
        print("No active agents.")
    else:
        print("Active agents (%d):" % len(ags))
        for r in ags:
            print("  • %s  task=%s  cwd=%s  (%s)" % (
                short(r["id"]), r.get("task") or "—", r.get("cwd") or "—",
                ago(r.get("last_seen", 0))))
    cl = active_claims()
    if cl:
        print("\nFile claims (%d):" % len(cl))
        for c in sorted(cl, key=lambda c: c["file"]):
            print("  • %s  ← %s (%s)" % (c["file"], short(c["agent"]), ago(c["ts"])))
    dec = recent_decisions(DECISIONS_TAIL)
    if dec:
        print("\nRecent decisions:")
        for d in dec:
            print("  • [%s %s] %s" % (short(d["agent"]), ago(d["ts"]), d["text"]))


def cmd_decide(text):
    aid = agent_id()
    add_decision(aid, text)
    touch(aid)
    print("recorded: %s" % text)


def cmd_task(text):
    aid = agent_id()
    touch(aid, cwd=os.getcwd(), task=text)
    print("task set for %s: %s" % (short(aid), text))


def cmd_hook_session_start():
    hook = read_hook()
    aid = agent_id(hook)
    touch(aid, cwd=hook.get("cwd") or os.getcwd())
    others = active_agents(exclude=aid)
    lines = []
    if others:
        # Directive so the agent SURFACES this to the user in its first reply.
        # systemMessage rendering is unreliable across CC versions; the model's
        # own output is the one channel guaranteed to be visible.
        lines.append("<cc-coord-directive>IMPORTANT: Begin your FIRST response to the "
                     "user with this exact line, then continue normally:\n"
                     "\"🤝 cc-coord: %d other Claude Code agent(s) active in this repo — "
                     "run `ccoord status` for details.\"</cc-coord-directive>\n"
                     % len(others))
        lines.append("⚠️ %d other Claude Code agent(s) are active in this repo. "
                     "Coordinate — avoid their files/tasks, and respect their recorded decisions:"
                     % len(others))
        for r in others:
            claimed = [c["file"] for c in active_claims() if c["agent"] == r["id"]]
            lines.append("  • agent %s — task: %s%s" % (
                short(r["id"]), r.get("task") or "(unset)",
                ("; editing: " + ", ".join(os.path.relpath(f) for f in claimed[:8])) if claimed else ""))
    else:
        lines.append("No other Claude Code agents currently active in this repo.")
    dec = recent_decisions(DECISIONS_TAIL)
    if dec:
        lines.append("\nRecent shared decisions (honor these):")
        for d in dec:
            lines.append("  • [%s] %s" % (short(d["agent"]), d["text"]))
    lines.append("\nThis repo uses cc-coord. When you make an architectural choice that "
                 "other agents should follow, run: ccoord decide \"<the decision>\". "
                 "Set your task with: ccoord task \"<what you're doing>\".")

    # Concise banner printed to the user's terminal (additionalContext is silent).
    if others:
        banner = "🤝 cc-coord: %d other agent(s) active in this repo:" % len(others)
        for r in others:
            claimed = [c["file"] for c in active_claims() if c["agent"] == r["id"]]
            banner += "\n   • %s — %s%s" % (
                short(r["id"]), r.get("task") or "task unset",
                (" [%d file(s) claimed]" % len(claimed)) if claimed else "")
        if dec:
            banner += "\n   %d shared decision(s) on record — run `ccoord status` to view." % len(dec)
    else:
        banner = "🤝 cc-coord: no other agents active in this repo right now."
    emit_context("\n".join(lines), visible=banner)


def _file_path_from_tool(hook):
    ti = hook.get("tool_input") or {}
    return ti.get("file_path") or ti.get("path") or ti.get("notebook_path")


def cmd_hook_pre_tool():
    hook = read_hook()
    aid = agent_id(hook)
    fp = _file_path_from_tool(hook)
    if not fp:
        emit_pre_warning("")   # nothing to warn about; allow
        return
    owner = claim_owner(fp)
    if owner and owner["agent"] != aid:
        oa = load_agent(owner["agent"]) or {}
        emit_pre_warning(
            "⚠️ cc-coord: %s is also working in %s (task: %s, claimed %s). "
            "Proceeding is allowed, but consider coordinating or picking different "
            "work to avoid a merge conflict." % (
                short(owner["agent"]), os.path.relpath(fp),
                oa.get("task") or "unset", ago(owner["ts"])))
    else:
        emit_pre_warning("")


def cmd_hook_session_end():
    """SessionEnd: deregister this agent and release its file claims immediately."""
    hook = read_hook()
    aid = agent_id(hook)
    try:
        os.remove(os.path.join(agents_dir(), aid + ".json"))
    except OSError:
        pass
    for p in glob.glob(os.path.join(claims_dir(), "*.json")):
        rec = read_json(p)
        if rec and rec.get("agent") == aid:
            try:
                os.remove(p)
            except OSError:
                pass


def cmd_hook_post_tool():
    hook = read_hook()
    aid = agent_id(hook)
    touch(aid, cwd=hook.get("cwd") or os.getcwd())
    fp = _file_path_from_tool(hook)
    if fp:
        claim_file(aid, fp)
    # PostToolUse needs no output; stay silent.


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd = sys.argv[1]
    arg = sys.argv[2] if len(sys.argv) > 2 else ""
    {
        "status": cmd_status,
        "decide": lambda: cmd_decide(arg),
        "task": lambda: cmd_task(arg),
        "hook-session-start": cmd_hook_session_start,
        "hook-session-end": cmd_hook_session_end,
        "hook-pre-tool": cmd_hook_pre_tool,
        "hook-post-tool": cmd_hook_post_tool,
    }.get(cmd, lambda: print("unknown subcommand: %s\n%s" % (cmd, __doc__)))()


if __name__ == "__main__":
    main()
