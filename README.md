# cc-coord

A small coordination layer for running more than one Claude Code session in the same repo.

## What it is

When you open Claude Code in two or more terminals (or in separate git worktrees) on the same repo, the sessions normally have no idea the others exist. They can pick the same file, redo each other's work, or make conflicting decisions.

cc-coord fixes that. Every session:

- Gets its own dedicated git worktree the moment it would otherwise collide with another active session. A solo session just uses the checkout it launched in, no overhead; the moment a second agent shows up while the first has no worktree, the newcomer is isolated automatically. This is enforced, not advisory — once assigned, that session is physically unable to edit files outside its worktree.
- Registers itself when it starts, so the others can see it.
- Sees who else is active, what task they are on, which worktree they're in, and which files they have claimed.
- Inherits a shared list of decisions, so all sessions follow the same choices.
- Gets a warning before editing a file another live session is also working on (in its own worktree) — a heads-up that the same lines may be touched, not something the worktree isolation catches. This warning is advisory only; it never blocks you.

There is no server and no background process. The state is just plain files kept inside the repo's git folder.

## Why use it

Tools that manage many Claude Code sessions (worktree managers and similar) keep the sessions apart on separate branches and merge later, but usually require you to launch each session already inside its own worktree — and they give the sessions no live awareness of each other once running. cc-coord does the worktree separation *for* you automatically at session start, and adds the live-awareness layer on top: who's active, what they're doing, which files they've touched, and a shared decision log.

## How it works

The shared state lives at `git rev-parse --git-common-dir`/cc-coord. That path is the same for every worktree of a repo, so all sessions read and write one shared registry with no extra setup.

```
<git folder>/cc-coord/
  agents/<id>.json     who is active: id, task, worktree, working dir, last seen
  claims/<hash>.json   which file is claimed by which session
  decisions.log        shared list of decisions, one per line
```

A session is treated as gone once it stops sending heartbeats (15 minutes by default), or right away when it ends. Ending a session deregisters the agent and releases its claims, but its worktree is left on disk — inspect it, open a PR from it, or `git worktree remove` it once you're done.

### Per-agent worktrees, created on contention

At `SessionStart`, cc-coord decides whether this session needs its own worktree:

1. Already inside a worktree it previously assigned (a `.cc-coord-worktree` marker file at the worktree root)? Keep using it.
2. This same agent id was assigned a worktree in an earlier (e.g. resumed) session, and it still exists on disk? Keep using it — consistency over re-litigating the decision.
3. Otherwise: is another active agent currently sitting directly in this checkout (no worktree of its own)? Only then does cc-coord create one — a sibling directory (`<repo>-agent-<id>`) on a new branch (`ccoord/agent-<id>`) off whatever branch this session launched from.
4. No contention and no prior assignment: this session just uses the checkout it launched in, silently, with zero worktree overhead.

The first agent into a repo therefore always stays in the main checkout — worktrees only appear for whichever agent shows up *while* another is already there. Once that first agent's session ends, the next agent to start is "first" again and also skips worktree creation, unless a third agent is concurrently active by then.

From then on, `PreToolUse` **denies** any `Edit`/`Write`/`MultiEdit`/`NotebookEdit` call targeting a path outside an assigned worktree — this is the one place cc-coord actually blocks instead of just warning, because it's the one failure mode (two agents editing the same physical checkout) that a warning arrives too late to prevent. The agent is told about its assigned worktree in its first reply and instructed to treat it as the repo root for the rest of the session.

Note the enforcement only covers the four hooked tools — a file written via a raw shell command (`Bash`) targeting a path outside the worktree isn't intercepted.

Opt out with `CC_COORD_AUTO_WORKTREE=0` to disable worktree creation entirely, even under contention (falls back to the old shared-checkout + advisory-only-claims behavior). This does not un-assign a worktree a session already has — it only stops new ones from being created.

## Install

```bash
./install.sh /path/to/your/repo
```

Run it with no argument to install into the current folder. It does two things:

1. Drops a `ccoord` launcher at `<repo>/.claude/bin/ccoord`.
2. Adds the needed hooks to `<repo>/.claude/settings.json`.

Running it again is safe. It will not add duplicate hooks.

If you want to run the commands by hand, add the launcher to your PATH:

```bash
export PATH="<repo>/.claude/bin:$PATH"
```

## Use

Once installed, just open Claude Code in the repo as usual. Each session registers on its own. When other sessions are active, the agent tells you at the start of its first reply.

Commands you can run yourself (from inside the repo):

```bash
ccoord status                 # see who is active, what is claimed, recent decisions
ccoord task "what I am doing"  # set a short description of your current work
ccoord decide "use bcrypt"     # record a decision the other sessions should follow
```

Setting a task is worth doing early. It turns a blank "agent active" line into something the other sessions can actually read.

## Settings you can change

Near the top of `ccoord.py`, or via environment variable where noted:

- `STALE_SECONDS` (default 900): how long with no activity before a session is treated as gone.
- `DECISIONS_TAIL` (default 12): how many recent decisions to show on startup.
- `CC_COORD_AUTO_WORKTREE` (env, default on — set to `0` to disable): whether a worktree can be created at all when contention is detected. Solo sessions never create one regardless of this setting.

## Requirements

- Claude Code
- Python 3
- git
