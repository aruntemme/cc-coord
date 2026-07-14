#!/usr/bin/env python3
"""
ccoord — a coordination layer for running multiple Claude Code agents in one repo.

It gives independently-launched CC sessions a shared, live awareness of each other:
  - who is running (heartbeats)
  - what task each agent owns
  - which files each agent has claimed (advisory — never blocks)
  - an append-only decision log so agents inherit each other's choices
  - a dedicated git worktree assigned automatically the moment two agents would
    otherwise collide in the same checkout

Design notes
------------
* Storage lives at `git rev-parse --git-common-dir`/cc-coord, which resolves to the
  SAME path for every worktree of a repo. So agents in separate worktrees and agents
  in the same checkout all share one registry with zero config. Override with
  $CC_COORD_DIR if you want it elsewhere (e.g. across unrelated repos).
* File claims are ADVISORY: they produce warnings, never hard blocks. A stale claim
  can never wedge another agent.
* Worktree isolation is ENFORCED, not advisory, but only created ON CONTENTION: a
  solo session just uses the checkout it launched in, zero overhead. The moment a
  SECOND agent starts while another is already sitting directly in that checkout
  (no worktree of its own), the newcomer gets one created for it (a sibling
  directory, its own branch) at SessionStart — the first agent is never moved
  mid-session. From then on PreToolUse DENIES Edit/Write/MultiEdit/NotebookEdit
  calls that target a path outside the assigned worktree. This is what actually
  prevents two agents from editing the same physical checkout at once — claims
  alone only ever warned about it after the fact. Opt out entirely with
  $CC_COORD_AUTO_WORKTREE=0 (falls back to the old shared-checkout + advisory-claims
  behavior even under contention).
* No daemon. State is plain files; concurrency is handled with atomic writes and
  per-claim files so agents rarely contend.

Subcommands (most are meant to be wired to Claude Code hooks; some are for humans):
  status                      Human-readable view of active agents, claims, decisions.
  decide "<text>"             Record an architectural decision into the shared log.
  hook-session-start          (SessionStart hook) register, assign a worktree, emit context.
  hook-pre-tool               (PreToolUse hook)  deny edits outside the assigned worktree;
                               warn if a file is claimed by another agent.
  hook-post-tool              (PostToolUse hook) claim touched file + refresh heartbeat.
  task "<text>"               Set/replace this agent's current task description.

Hook subcommands read Claude Code's hook JSON from stdin and emit hook JSON to stdout.
"""

import sys, os, json, time, hashlib, subprocess, glob

STALE_SECONDS = 15 * 60          # an agent with no heartbeat within this window is "gone"
DECISIONS_TAIL = 12              # how many recent decisions to surface on session start
AUTO_WORKTREE = os.environ.get("CC_COORD_AUTO_WORKTREE", "1") != "0"
WORKTREE_MARKER = ".cc-coord-worktree"   # dropped at the root of every ccoord-created worktree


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


# ------------------------------------------------------------------------- worktrees

def _git(args, cwd):
    try:
        return subprocess.check_output(["git"] + args, cwd=cwd,
                                        stderr=subprocess.DEVNULL, text=True).strip()
    except Exception:
        return None


def repo_toplevel(cwd):
    return _git(["rev-parse", "--show-toplevel"], cwd)


def current_branch(cwd):
    b = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd)
    return b if b and b != "HEAD" else None   # None on detached HEAD


def is_ccoord_worktree(toplevel):
    return toplevel and os.path.exists(os.path.join(toplevel, WORKTREE_MARKER))


def ensure_worktree(aid, launch_cwd, toplevel):
    """Assign this agent a dedicated worktree, creating one if needed. Idempotent:
    reuses a previously-assigned worktree (from this agent's own record, or from a
    matching directory already on disk) rather than creating duplicates. Returns the
    assigned worktree path, or None if creation wasn't possible (e.g. not a git repo,
    `git worktree add` failed) — callers should fall back to the shared checkout."""
    existing = load_agent(aid)
    if existing and existing.get("worktree") and os.path.isdir(existing["worktree"]):
        return existing["worktree"]

    reponame = os.path.basename(toplevel.rstrip("/"))
    path = os.path.join(os.path.dirname(toplevel), "%s-agent-%s" % (reponame, short(aid)))
    branch = "ccoord/agent-%s" % short(aid)

    if os.path.isdir(path):
        # Left over from an earlier run of this same agent id (e.g. a resumed
        # session) — reuse it if it really is a worktree of this repo.
        if is_ccoord_worktree(repo_toplevel(path) or ""):
            return path
        return None  # path collision with something unrelated; don't touch it

    base_branch = current_branch(launch_cwd) or "HEAD"
    out = _git(["worktree", "add", path, "-b", branch, base_branch], toplevel)
    if out is None:
        # Branch may already exist from a previous, since-removed worktree — retry
        # by checking it out instead of creating it.
        out = _git(["worktree", "add", path, branch], toplevel)
    if out is None:
        return None

    atomic_write(os.path.join(path, WORKTREE_MARKER),
                 json.dumps({"agent": aid, "created": now(), "source": toplevel}, indent=2))
    return path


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


def touch(aid, cwd=None, task=None, worktree=None):
    """Create/refresh this agent's heartbeat record."""
    rec = load_agent(aid) or {"id": aid, "started": now(), "task": None, "cwd": None, "worktree": None}
    rec["last_seen"] = now()
    if cwd is not None:
        rec["cwd"] = cwd
    if task is not None:
        rec["task"] = task
    if worktree is not None:
        rec["worktree"] = worktree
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


def sync_cwd(hook):
    """coord_dir()/repo_toplevel() key off the process's own cwd for their git
    calls. Claude Code spawns hooks with cwd already set to the session's
    directory, so this is normally a no-op — but chdir'ing explicitly to the
    hook JSON's `cwd` removes any dependency on that assumption, so a mismatch
    can't silently write one session's registry entries into another repo's."""
    c = hook.get("cwd")
    if c and os.path.isdir(c):
        try:
            os.chdir(c)
        except OSError:
            pass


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


def emit_pre_deny(text):
    """PreToolUse: hard-block the tool call. Used only for the one case that isn't
    advisory — an agent with an assigned worktree editing outside it."""
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": text,
        },
        "systemMessage": text,
    }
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
            print("  • %s  task=%s  worktree=%s  (%s)" % (
                short(r["id"]), r.get("task") or "—", r.get("worktree") or r.get("cwd") or "—",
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
    sync_cwd(hook)
    aid = agent_id(hook)
    launch_cwd = hook.get("cwd") or os.getcwd()

    # ── worktree assignment ──────────────────────────────────────────────
    # Runs before touch()/active_agents() below so this agent's OWN record
    # already carries its assigned worktree by the time we report on others.
    #
    # A worktree is only created on CONTENTION: when another active agent is
    # already sitting directly in this repo's shared checkout (no worktree of
    # its own). A solo session just uses the checkout it launched in — zero
    # overhead when nobody else is around. The moment a second agent shows up
    # while the first has no worktree, the newcomer gets isolated; the first
    # agent keeps whatever it already had (never moved mid-session). Once an
    # agent HAS been assigned a worktree, it keeps reusing that same one on
    # every subsequent SessionStart (e.g. a resumed session), regardless of
    # contention at that moment — consistency over re-litigating the decision.
    worktree = None
    reason = None   # "already-inside" | "resumed" | "created" | "creation-failed" | None (no contention)
    toplevel = repo_toplevel(launch_cwd)
    prior = load_agent(aid)
    prior_worktree = prior.get("worktree") if prior else None

    if is_ccoord_worktree(toplevel):
        worktree, reason = toplevel, "already-inside"   # already inside a previously-assigned worktree
    elif prior_worktree and os.path.isdir(prior_worktree):
        worktree, reason = prior_worktree, "resumed"     # resumed session — stick with its assignment
    elif AUTO_WORKTREE and toplevel:
        contested = any(not r.get("worktree") for r in active_agents(exclude=aid))
        if contested:
            worktree = ensure_worktree(aid, launch_cwd, toplevel)
            reason = "created" if worktree else "creation-failed"
            # "creation-failed": `git worktree add` itself failed — proceed in the
            # shared checkout rather than blocking the session.

    touch(aid, cwd=(worktree or launch_cwd), task=None, worktree=worktree)
    others = active_agents(exclude=aid)

    lines = []
    banner_lines = []

    if worktree and worktree != launch_cwd:
        # reason is "created" or "resumed" here — "already-inside" never differs
        # from launch_cwd, so it can't reach this branch.
        why = ("another agent is already working directly in this checkout"
               if reason == "created" else
               "that's where this same agent's earlier session left off")
        lines.append(
            "<cc-coord-directive>IMPORTANT: Begin your FIRST response to the user "
            "with this exact line, then continue normally:\n"
            "\"📂 cc-coord: assigned dedicated worktree at %s — switching there for "
            "all work this session.\"</cc-coord-directive>\n" % worktree
        )
        lines.append(
            "cc-coord has assigned this session its OWN git worktree at:\n"
            "  %s\n"
            "on branch %s (%s), so it can never collide with another agent editing "
            "the same physical checkout (%s). This is enforced, not advisory: "
            "Edit/Write/MultiEdit/NotebookEdit calls targeting a path outside "
            "%s will be DENIED by the PreToolUse hook.\n\n"
            "For the rest of this session: cd into that worktree first (e.g. run "
            "bash commands with that as the working directory) and use it as the "
            "repo root for every file operation — reads, edits, builds, tests, git "
            "commands. When the work is ready, push/PR from there like any other "
            "branch; the worktree is left in place after the session ends for "
            "review or `git worktree remove` once merged." % (
                worktree, current_branch(worktree) or "?", why, toplevel, worktree)
        )
        banner_lines.append("📂 cc-coord: assigned worktree %s (branch %s)" % (
            worktree, current_branch(worktree) or "?"))
    elif reason == "creation-failed":
        lines.append("⚠️ cc-coord: another agent is already active in this shared "
                     "checkout, and creating a dedicated worktree for this session "
                     "failed (`git worktree add` errored) — continuing in the shared "
                     "checkout %s anyway. File-claim warnings below are advisory "
                     "only; take extra care coordinating with the other agent, since "
                     "nothing will block you from editing the same files." % toplevel)
        banner_lines.append("⚠️ cc-coord: worktree assignment failed — working in shared checkout.")
    # else: no contention and no prior assignment — this session just uses the
    # checkout it launched in, silently, with zero worktree overhead.

    if others:
        # Directive so the agent SURFACES this to the user in its first reply.
        # systemMessage rendering is unreliable across CC versions; the model's
        # own output is the one channel guaranteed to be visible.
        lines.append("<cc-coord-directive>IMPORTANT: Also include this line in your "
                     "FIRST response to the user:\n"
                     "\"🤝 cc-coord: %d other Claude Code agent(s) active in this repo — "
                     "run `ccoord status` for details.\"</cc-coord-directive>\n"
                     % len(others))
        lines.append("⚠️ %d other Claude Code agent(s) are active in this repo. "
                     "Coordinate — avoid their files/tasks, and respect their recorded decisions:"
                     % len(others))
        for r in others:
            claimed = [c["file"] for c in active_claims() if c["agent"] == r["id"]]
            lines.append("  • agent %s — task: %s%s%s" % (
                short(r["id"]), r.get("task") or "(unset)",
                ("; worktree: " + r["worktree"]) if r.get("worktree") else "",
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
        banner_lines.append("🤝 cc-coord: %d other agent(s) active in this repo:" % len(others))
        for r in others:
            claimed = [c["file"] for c in active_claims() if c["agent"] == r["id"]]
            banner_lines.append("   • %s — %s%s" % (
                short(r["id"]), r.get("task") or "task unset",
                (" [%d file(s) claimed]" % len(claimed)) if claimed else ""))
        if dec:
            banner_lines.append("   %d shared decision(s) on record — run `ccoord status` to view." % len(dec))
    else:
        banner_lines.append("🤝 cc-coord: no other agents active in this repo right now.")
    emit_context("\n".join(lines), visible="\n".join(banner_lines))


def _file_path_from_tool(hook):
    ti = hook.get("tool_input") or {}
    return ti.get("file_path") or ti.get("path") or ti.get("notebook_path")


def _under(path, root):
    path = os.path.abspath(path)
    root = os.path.abspath(root)
    return path == root or path.startswith(root + os.sep)


def cmd_hook_pre_tool():
    hook = read_hook()
    sync_cwd(hook)
    aid = agent_id(hook)
    fp = _file_path_from_tool(hook)
    if not fp:
        emit_pre_warning("")   # nothing to warn about; allow
        return
    if not os.path.isabs(fp):
        fp = os.path.join(hook.get("cwd") or os.getcwd(), fp)

    # ── enforced: an agent with an assigned worktree may not edit outside it ──
    me = load_agent(aid) or {}
    worktree = me.get("worktree")
    if AUTO_WORKTREE and worktree and not _under(fp, worktree):
        emit_pre_deny(
            "🚫 cc-coord: this session's dedicated worktree is %s — refusing to "
            "edit %s, which is outside it. Work inside the assigned worktree "
            "instead (that's what isolates this session from other active "
            "agents). If this path genuinely needs to change outside the "
            "worktree, that's a decision for the user to make explicitly, not "
            "an automatic edit." % (worktree, fp))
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
    sync_cwd(hook)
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
    sync_cwd(hook)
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
