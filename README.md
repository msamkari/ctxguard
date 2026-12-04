# ctxguard

A tiny Claude Code hook that keeps long sessions from silently draining your usage limits. Every turn re-reads the whole context, so a 300k-token session costs far more per message than a fresh one. ctxguard measures the current context size and the session age from the transcript and nudges Claude (and you) to wrap up and hand over to a new session.

- Stdlib-only Python, no model, no network, no dependencies.
- Never fails your session: any error prints nothing and exits 0.
- Works on Windows, Linux and macOS (Python 3.8+; older Pythons exit silently).

## Install

Install from the marketplace (to try it without installing: `claude --plugin-dir /path/to/ctxguard`).

```
/plugin marketplace add msamkari/samkari-plugins
/plugin install ctxguard@samkari-plugins
```

The plugin registers three hooks (`UserPromptSubmit`, `PostToolUse`, `Stop`) that run `scripts/ctxguard.py`. It needs `python3` or `python` on PATH (tried in that order, UTF-8 mode on). It pre-approves no tools and asks for no permissions.

## Behaviour

| Level | Trigger (defaults) | What happens |
|---|---|---|
| soft | context >= 150k tokens or age >= 6 h | A reminder is added to the context: finish the step, keep it short, save notes, propose a fresh session. |
| strong | context >= 250k tokens or age >= 9 h (age alone needs context >= 30k) | Stronger instruction: no new agents or workflows, finish the step, hand over. |
| block (opt-in) | context >= 500k tokens and blocking is enabled by you (see Configuration) | The prompt is blocked with a message, unless the override file exists. |

On `UserPromptSubmit` the reminder is added to every prompt. On `PostToolUse` it is repeated only after the context grew by 25k tokens or 30 minutes passed. The context block happens only on `UserPromptSubmit` and is OFF by default; the separate handover limit (below, also off by default) blocks at `Stop`.

## Handover limit (opt-in, new in 0.2.0)

Reminders can be ignored. With a handover limit, Claude is **ordered** to hand over, and a `Stop` hook blocks the end of the reply once if no fresh continuation really started.

Both sides must switch it on:

1. You, in `~/.claude/ctxguard.json`: `{"handover_enabled": true}`
2. The project, in `.claude/ctxguard.json`: `{"handover": 450000}` (tokens, minimum 100000)

(`CONTEXT_GUARD_HANDOFF=450000` does both; `CONTEXT_GUARD_HANDOFF=0` or `off` disables it. A project key without your opt-in only shows you (not the model) a one-line note.)

What counts as a continuation, only when it happened from 80% of the limit and was not followed by a compaction:

- a successful `start_session` result (not a fork, not an unanswered proposal card);
- a message delivered to another session that **starts with** `handover:` (or the Arabic word `تسليم:`);
- a clean-context subagent whose prompt starts with the same marker (not a fork or a read-only agent type).

With a fresh override the reminders also stop ordering; after a handover is recorded they say so instead, and unattended sessions are never ordered.

It never blocks when the hook already blocked this turn, when a fresh `.claude/ctxguard.override` exists, in scheduled-task sessions, or with `CTXGUARD_UNATTENDED=1`. An unreadable transcript passes with a warning.

Limits: the block repeats once per turn until you hand over or override. Headless `claude -p` runs are not recognised as unattended. A subagent launch counts even though the guard cannot know what the subagent will do. If another Stop hook blocked first, this one stays quiet. The result texts are those of the current Claude Code desktop app; an unknown wording does not count.

## Configuration

Two optional files, same keys (all optional): the user file `~/.claude/ctxguard.json` and the project file `<project>/.claude/ctxguard.json`. Precedence: defaults, then user file, then project file, then environment variables.

```json
{
  "soft": 150000,
  "strong": 250000,
  "block": 500000,
  "age_soft_h": 6,
  "age_strong_h": 9,
  "block_enabled": false
}
```

- Values must be positive numbers (booleans and strings are rejected). Floors: soft and strong >= 20000, block >= 100000, ages >= 0.5 h. Order must be strictly soft < strong < block and age_soft_h < age_strong_h. A single bad field (wrong type, non-positive) is skipped on its own and the rest of the file still applies; a file whose merged thresholds break the order/floors is ignored whole. Whenever something is ignored, the first reminder of the session says `ctxguard config invalid: <reason>; using defaults for the rest.` (a missing file is silent). Python older than 3.6 exits silently, so the guard does nothing there.
- **Blocking is opt-in and only the user can enable it**: set the environment variable `CTXGUARD_BLOCK=1`, or `"block_enabled": true` in the USER file `~/.claude/ctxguard.json`. `block_enabled` in a project file is ignored (and reported in that first reminder), so a cloned repo can never lock your sessions.
- The project directory is `CLAUDE_PROJECT_DIR` when set, otherwise the hook's current directory.
- To continue in a blocked session anyway, create an empty file `.claude/ctxguard.override` in the project. It is honoured for 12 hours (by modification time), then ignored.
- Age limits: the session age is measured from the first line of the transcript, so a resumed or compacted session keeps its original age. To limit the damage, age alone never triggers the strong level while the context is under 30k tokens.

The hook command uses a POSIX shell (on Windows: Git Bash, which Claude Code normally uses); in a pure PowerShell or cmd hook shell the guard does nothing.

To go back to 0.1.1: install tag `v0.1.1`, or just remove the `handover` key.

## Environment overrides (for tests)

`CONTEXT_GUARD_SOFT`, `CONTEXT_GUARD_STRONG`, `CONTEXT_GUARD_BLOCK` (tokens), `CONTEXT_GUARD_AGE_SOFT`, `CONTEXT_GUARD_AGE_STRONG` (hours). They beat the files and follow the same floors; invalid values are ignored.

## Privacy and limits

- Reads only the transcript path Claude Code gives the hook (last ~400 KB plus the first line, or the whole file on `Stop` above the handover limit; if no usage record is there it reads backwards up to 8 MB) and the optional config files above.
- Writes only a tiny counter file in the system temp directory (`ctxguard_<session>.txt`).
- Context size is taken from the last `usage` record (input + cache read + cache creation tokens); it is an estimate, not billing data.

## Tests

```
python -m unittest discover -s tests -v
```

## License

MIT
