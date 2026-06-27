# cc-coord

A small coordination layer for running more than one Claude Code session in the same repo.

## What it is

When you open Claude Code in two or more terminals (or in separate git worktrees) on the same repo, the sessions normally have no idea the others exist. They can pick the same file, redo each other's work, or make conflicting decisions.

cc-coord fixes that. Every session:

- Registers itself when it starts, so the others can see it.
- Sees who else is active, what task they are on, and which files they have claimed.
- Inherits a shared list of decisions, so all sessions follow the same choices.
- Gets a warning before editing a file another live session is already working on. The warning is advisory only. It never blocks you.

There is no server and no background process. The state is just plain files kept inside the repo's git folder.

## Why use it

Tools that manage many Claude Code sessions (worktree managers and similar) keep the sessions apart on separate branches and merge later. They do not give the sessions any live awareness of each other. cc-coord adds that missing piece, and it works whether you use separate worktrees or a single checkout.

## How it works

The shared state lives at `git rev-parse --git-common-dir`/cc-coord. That path is the same for every worktree of a repo, so all sessions read and write one shared registry with no extra setup.

```
<git folder>/cc-coord/
  agents/<id>.json     who is active: id, task, working dir, last seen
  claims/<hash>.json   which file is claimed by which session
  decisions.log        shared list of decisions, one per line
```

A session is treated as gone once it stops sending heartbeats (15 minutes by default), or right away when it ends.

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

Both are near the top of `ccoord.py`:

- `STALE_SECONDS` (default 900): how long with no activity before a session is treated as gone.
- `DECISIONS_TAIL` (default 12): how many recent decisions to show on startup.

## Requirements

- Claude Code
- Python 3
- git
