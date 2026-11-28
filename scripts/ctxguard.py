"""ctxguard: context guard hook (stdlib only, no model, no network).

Reads the hook JSON from stdin, measures the CURRENT context size and the
session age from the transcript, and nudges (or, opt-in, blocks) so long
sessions hand over to a fresh one. Events: UserPromptSubmit, PostToolUse and Stop.

Levels:
 1 soft:   context >= SOFT (default 150k tokens) or age >= 6 h
           (UserPromptSubmit: every prompt; PostToolUse: once per +25k tokens
           or every 30 minutes)
 2 strong: context >= STRONG (250k) or age >= 9 h (age alone never gives
           strong while the context is under 30k tokens)
 3 block:  context >= BLOCK (500k) AND blocking enabled by the USER (env
           CTXGUARD_BLOCK=1 or ~/.claude/ctxguard.json block_enabled=true;
           a project file can never enable it). UserPromptSubmit is blocked
           unless a fresh (<12 h) .claude/ctxguard.override exists in the
           project. PostToolUse never blocks.

Config files (all keys optional): ~/.claude/ctxguard.json (user) and
<project>/.claude/ctxguard.json (project, thresholds only). Keys: soft,
strong, block (tokens), age_soft_h, age_strong_h (hours), block_enabled
(user file only). Floors: soft>=20000, strong>=20000, block>=100000, ages
>=0.5 h; strictly soft<strong<block and age_soft_h<age_strong_h. A layer
whose merged thresholds violate the ordering/floors is ignored whole. Precedence: defaults < user file <
project file < env.
Env overrides: CONTEXT_GUARD_SOFT/STRONG/BLOCK (tokens),
CONTEXT_GUARD_AGE_SOFT/AGE_STRONG (hours), same floors; invalid values are
ignored. The project dir is CLAUDE_PROJECT_DIR, else the payload cwd.

Bad config fields are skipped one by one; the first reminder of a session
says "ctxguard config invalid: <reason>; using defaults". Python < 3.6 exits
silently (no guard).

Handover (opt-in, BOTH sides): the USER enables it ("handover_enabled": true in
~/.claude/ctxguard.json, or env CONTEXT_GUARD_HANDOFF=<tokens>) and the PROJECT
file sets "handover" (tokens, floor 100000; independent of the other
thresholds). CONTEXT_GUARD_HANDOFF=0 or off disables it. Above the limit the
reminder is an order (not with a fresh override, unattended, or after a
handover is recorded), and Stop blocks once per turn unless the transcript shows
that a fresh continuation really started. Stop never blocks when
stop_hook_active, with a fresh .claude/ctxguard.override, in scheduled-task
sessions or with CTXGUARD_UNATTENDED=1.

Never fails the session: any error prints nothing and exits 0.
"""
import sys

if sys.version_info < (3, 6):
    sys.exit(0)

import datetime
import json
import os
import re
import tempfile
import time

DEFAULTS = {
    "soft": 150000.0,
    "strong": 250000.0,
    "block": 500000.0,
    "age_soft_h": 6.0,
    "age_strong_h": 9.0,
}
FLOORS = {
    "soft": 20000.0,
    "strong": 20000.0,
    "block": 100000.0,
    "age_soft_h": 0.5,
    "age_strong_h": 0.5,
}
ENV_NAMES = {
    "soft": "CONTEXT_GUARD_SOFT",
    "strong": "CONTEXT_GUARD_STRONG",
    "block": "CONTEXT_GUARD_BLOCK",
    "age_soft_h": "CONTEXT_GUARD_AGE_SOFT",
    "age_strong_h": "CONTEXT_GUARD_AGE_STRONG",
}
CONFIG_REL = os.path.join(".claude", "ctxguard.json")
OVERRIDE_REL = os.path.join(".claude", "ctxguard.override")
TAIL_BYTES = 400000
MAX_SCAN_BYTES = 8000000
OVERRIDE_MAX_AGE_S = 12 * 3600
AGE_STRONG_MIN_CTX = 30000
POST_STEP = 25000
POST_MIN_SECONDS = 1800
HANDOFF_FLOOR = 100000.0
HANDOFF_EARLY = 0.8  # a handover done from 80% of the threshold counts
# a handover message/subagent prompt must START with this marker (the bare word is too common)
HANDOFF_MARK = re.compile("\\s*(handover|handoff|\u062a\u0633\u0644\u064a\u0645)\\s*:", re.I)
# success results, matched as an allowlist
STARTED = re.compile(r'^\s*Started session ".*?session_id: local_', re.S | re.M)
FAILED = re.compile(r"could not|couldn't|failed|nothing was|not started", re.I)
READ_ONLY_AGENTS = ("Explore", "Plan", "claude-code-guide")
# "holding it": a busy target keeps the message and gets it after its turn
DELIVERED = re.compile("delivered to session local_|that session is holding it", re.I)
OPTIN_NOTE = ("ctxguard: this project suggests a handover limit. It is OFF; only you can turn it on "
              "(see the plugin README).")
HANDOFF_STEPS = (
    "Steps, in order: (1) update the project's state files; (2) open a FRESH continuation session (not a fork of this one) and "
    "confirm it STARTED (first check that any earlier one is stopped); a proposal card nobody started "
    "does not count; (3) archive finished sessions; (4) if the continuation is a side session, detach it; "
    "(5) archive this session last (archive, never delete). From a phone: record the open requests, then "
    "launch a clean-context subagent for the handover. Start the message or subagent prompt with "
    "'handover:'. The continuation carries ALL remaining work. If one already started, do not open another.")


def _num(v):
    """Positive finite number (not bool) or None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    if v != v or v in (float("inf"), float("-inf")) or v <= 0:
        return None
    return v


def _ordered(c):
    return (c["soft"] < c["strong"] < c["block"] and c["age_soft_h"] < c["age_strong_h"]
            and all(c[k] >= FLOORS[k] for k in FLOORS))


def _read_layer(path, allow_block, warns):
    """Parse one config file. Return (partial dict, block flag) or None if unusable.

    A bad field is skipped on its own (with a warning); a missing file is silent.
    """
    label = "~/.claude/ctxguard.json" if allow_block else ".claude/ctxguard.json"
    try:
        if not os.path.isfile(path):
            return None
        if os.path.getsize(path) > 65536:
            warns.append("%s too large" % label)
            return None
        with open(path, "rb") as fh:
            raw = json.loads(fh.read().decode("utf-8-sig", "replace"))
    except Exception:
        warns.append("%s is not valid JSON" % label)
        return None
    if not isinstance(raw, dict):
        warns.append("%s is not a JSON object" % label)
        return None
    part = {}
    for key in DEFAULTS:
        if key in raw:
            n = _num(raw[key])
            if n is None:
                warns.append("%s: '%s' must be a positive number (ignored)" % (label, key))
            else:
                part[key] = n
    be = False
    if "block_enabled" in raw:
        if not allow_block:
            warns.append("%s: block_enabled is ignored in a project file "
                         "(set it in ~/.claude/ctxguard.json or CTXGUARD_BLOCK=1)" % label)
        elif not isinstance(raw["block_enabled"], bool):
            warns.append("%s: 'block_enabled' must be true or false (ignored)" % label)
        else:
            be = raw["block_enabled"]
    return part, be


def load_config(project_dir):
    """Return (thresholds, block_enabled, warnings). Bad fields/layers are ignored, never fatal."""
    cfg = dict(DEFAULTS)
    block_enabled = False
    warns = []
    layers = []
    try:
        home = os.path.expanduser("~")
    except Exception:
        home = ""
    if home and os.path.isabs(home):
        layers.append((os.path.join(home, ".claude", "ctxguard.json"), True))
    if project_dir:
        layers.append((os.path.join(project_dir, CONFIG_REL), False))
    for path, allow_block in layers:
        got = _read_layer(path, allow_block, warns)
        if got is None:
            continue
        new = dict(cfg)
        new.update(got[0])
        if _ordered(new):
            cfg = new
            if allow_block:
                block_enabled = got[1]
        else:
            warns.append("%s: thresholds out of range or order "
                         "(need soft<strong<block, age_soft_h<age_strong_h, floors) - layer ignored"
                         % ("~/.claude/ctxguard.json" if allow_block else ".claude/ctxguard.json"))
    new = dict(cfg)
    for key, name in ENV_NAMES.items():
        if name not in os.environ:
            continue
        try:
            n = _num(float(os.environ[name]))
        except Exception:
            n = None
        if n is None:
            warns.append("%s is not a positive number (ignored)" % name)
        else:
            new[key] = n
    if _ordered(new):
        cfg = new
    elif new != cfg:
        warns.append("CONTEXT_GUARD_* values out of range or order - ignored")
    if os.environ.get("CTXGUARD_BLOCK") == "1":
        block_enabled = True
    return cfg, block_enabled, warns


_TS = re.compile(r"^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?$")


def parse_ts(ts):
    """ISO-8601 timestamp to epoch seconds (py3.8 safe) or None."""
    m = _TS.match(str(ts).strip())
    if not m:
        return None
    y, mo, d, h, mi, s = [int(x) for x in m.groups()[:6]]
    tz = m.group(7)
    off = 0
    if tz and tz != "Z":
        sign = -1 if tz[0] == "-" else 1
        digits = tz[1:].replace(":", "")
        off = sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    dt = datetime.datetime(y, mo, d, h, mi, s, tzinfo=datetime.timezone.utc)
    return dt.timestamp() - off


def _usage_from(lines):
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            row = json.loads(line)
            if row.get("isSidechain"):
                continue
            u = (row.get("message") or {}).get("usage") or {}
            if isinstance(u, dict) and isinstance(u.get("iterations"), list):
                # extra model calls in one turn (advisor) are summed at the top level:
                # the context is what the last main-model call read
                own = [i for i in u["iterations"] if isinstance(i, dict) and i.get("type") == "message"]
                if own:
                    u = own[-1]
            if not isinstance(u, dict):
                continue
            total = 0
            for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                v = u.get(k, 0)
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    v = 0
                total += int(v)
        except Exception:
            continue
        if total:
            return total
    return 0


def measure(path):
    """Return (context_tokens, first_timestamp_epoch or None) from a transcript JSONL.

    Reads the last TAIL_BYTES; if no usage line is found there, doubles the
    window backwards until MAX_SCAN_BYTES, then gives up (ctx 0).
    """
    size = os.path.getsize(path)
    ctx = 0
    with open(path, "rb") as fh:
        head = fh.readline(1000000)
        window = TAIL_BYTES
        while True:
            start = max(0, size - window)
            fh.seek(start)
            lines = fh.read(size - start).decode("utf-8", errors="replace").splitlines()
            if start > 0 and lines:
                lines = lines[1:]  # the first line of the window may be cut
            ctx = _usage_from(lines)
            if ctx or start == 0 or window >= MAX_SCAN_BYTES:
                break
            window = min(window * 2, MAX_SCAN_BYTES)
    first = None
    try:
        first = parse_ts(json.loads(head.decode("utf-8", errors="replace")).get("timestamp"))
    except Exception:
        first = None
    return ctx, first


def read_state(state):
    """Return (last_ctx, mtime) or (None, None)."""
    try:
        with open(state) as fh:
            last = int(fh.read().strip() or 0)
        return last, os.path.getmtime(state)
    except Exception:
        return None, None


def override_active(root):
    """Override file exists and its mtime is within the last 12 h (a future mtime = expired)."""
    try:
        p = os.path.join(root, OVERRIDE_REL)
        if not os.path.isfile(p):
            return False
        age = time.time() - os.path.getmtime(p)
        return 0 <= age < OVERRIDE_MAX_AGE_S
    except Exception:
        return False


def _read_json(path):
    try:
        if os.path.isfile(path) and os.path.getsize(path) <= 65536:
            with open(path, "rb") as fh:
                raw = json.loads(fh.read().decode("utf-8-sig", "replace"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def handover_limit(project_dir):
    """Return (tokens or None, warning or None). Needs the user's opt-in."""
    env = os.environ.get("CONTEXT_GUARD_HANDOFF", "").strip().lower()
    if env in ("off", "false", "no", "n", "none", "never", "disable", "disabled"):
        return None, None
    try:
        number = float(env)
    except Exception:
        number = None
    if number is not None and number <= 0:
        return None, None
    n = _num(number)
    if n is not None and n >= HANDOFF_FLOOR:
        return n, None
    raw = _read_json(os.path.join(project_dir, CONFIG_REL))
    if "handover" not in raw:
        return None, None
    value = _num(raw["handover"])
    if value is None or value < HANDOFF_FLOOR:
        return None, "'handover' must be a number >= 100000 (ignored)"
    home = os.path.expanduser("~")
    if not os.path.isabs(home) or _read_json(os.path.join(home, ".claude", "ctxguard.json")).get(
            "handover_enabled") is not True:
        return None, OPTIN_NOTE
    return value, None


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return ""


def _is_candidate(name, inp):
    """Could this tool call start a continuation? Return the kind or None."""
    short = name.split("__")[-1]
    if short == "start_session":
        return None if inp.get("context") == "fork" else "start"
    marked = any(isinstance(inp.get(k), str) and HANDOFF_MARK.match(inp[k])
                 for k in ("message", "content", "prompt"))
    if short in ("send_message", "SendMessage"):
        to = inp.get("session_id") or inp.get("to")
        return "message" if marked and isinstance(to, str) and to.startswith("local_") else None
    kind_of = inp.get("subagent_type")
    if name in ("Agent", "Task") and kind_of != "fork" and kind_of not in READ_ONLY_AGENTS and marked:
        return "agent"
    return None


def _succeeded(kind, text):
    """Allowlist of success results; anything unknown does not count."""
    head = text[:1500]
    if kind == "start":
        return bool(STARTED.search(head))
    if kind == "message":
        return bool(DELIVERED.search(head)) and not re.search(r'"success"\s*:\s*false', head)
    return bool(head.strip()) and not FAILED.search(head[:300])


def scan_handover(path, limit):
    """Return (done, unattended, damaged). Parses only the lines that can matter.

    done is False or the kind that was credited ("start", "message" or "agent").
    """
    pending = {}
    ctx = total = bad = last_bad = 0
    done = unattended = False
    first_user = True
    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            total += 1
            if not (raw.lstrip().startswith(b"{") and raw.rstrip().endswith(b"}")):
                bad += 1
                last_bad = total
                continue
            if not (first_user or b'"usage"' in raw or b"start_session" in raw or b"hand_off" in raw
                    or b"send_message" in raw or b"SendMessage" in raw or b'"Agent"' in raw
                    or b"compact_boundary" in raw
                    or b'"Task"' in raw or (pending and b'"tool_result"' in raw)):
                continue
            try:
                line = raw.decode("utf-8", "replace")
                d = json.loads(line)
                if d.get("isSidechain"):
                    continue
                if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
                    done = False
                    continue
                msg = d.get("message") or {}
                content = msg.get("content")
                if first_user and d.get("type") == "user" and not d.get("isMeta") and _text(content).strip():
                    first_user = False
                    unattended = _text(content).lstrip().startswith("<scheduled-task")
                if msg.get("usage"):
                    ctx = _usage_from([line]) or ctx
                    if ctx < limit * HANDOFF_EARLY:
                        done = False  # compacted or rewound: an old handover no longer counts
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_use" and d.get("type") == "assistant":
                        inp = b.get("input")
                        kind = _is_candidate(str(b.get("name", "")), inp if isinstance(inp, dict) else {})
                        if kind and ctx >= limit * HANDOFF_EARLY:
                            pending[b.get("id")] = kind
                    elif b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                        kind = pending.pop(b.get("tool_use_id"))
                        if not b.get("is_error") and _succeeded(kind, _text(b.get("content"))):
                            if kind != "agent" or not done:
                                done = kind
            except Exception:
                bad += 1
                last_bad = total
    if bad and last_bad == total:
        bad -= 1  # a half-written last line is normal
    return done, unattended, not done and bad >= 2 and bad * 10 >= total


def on_stop(data, path, limit, root):
    if data.get("stop_hook_active") or os.environ.get("CTXGUARD_UNATTENDED") == "1" or override_active(root):
        return 0
    try:
        ctx = measure(path)[0]
        if ctx and ctx < limit:
            return 0  # cheap exit: no full scan under the limit
        done, unattended, damaged = scan_handover(path, limit)
    except Exception:
        ctx, done, unattended, damaged = 0, False, False, True
    if done or unattended:
        return 0
    if damaged:
        print(json.dumps({"systemMessage": "ctxguard: could not read the transcript; handover check skipped."}))
        return 0
    if ctx < limit:
        return 0
    print(json.dumps({"decision": "block", "reason": (
        "ctxguard: this session is about %dk tokens (handover limit %dk) and no started continuation is "
        "recorded. Do the handover now, in this reply: no cards, no suggestions. %s"
        % (int(ctx / 1000), int(limit / 1000), HANDOFF_STEPS))}))
    return 0


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    path = data.get("transcript_path")
    event = data.get("hook_event_name", "")
    if event not in ("UserPromptSubmit", "PostToolUse", "Stop"):
        return 0
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id", "x")))[:40] or "x"
    if not isinstance(path, str) or not path or not os.path.isfile(path):
        return 0
    root = os.environ.get("CLAUDE_PROJECT_DIR")
    if not root:
        root = data.get("cwd")
    if not isinstance(root, str) or not root:
        root = os.getcwd()
    limit, handover_warn = handover_limit(root)
    if event == "Stop":
        return on_stop(data, path, limit, root) if limit else 0
    cfg, block_enabled, warns = load_config(root)
    user_note = handover_warn if handover_warn == OPTIN_NOTE else None
    if handover_warn and not user_note:
        warns.append(handover_warn)
    try:
        ctx, first = measure(path)
    except Exception:
        return 0
    age_h = max(0.0, (time.time() - first) / 3600.0) if first else 0.0
    level = 0
    if ctx >= cfg["soft"] or age_h >= cfg["age_soft_h"]:
        level = 1
    if ctx >= cfg["strong"] or (age_h >= cfg["age_strong_h"] and ctx >= AGE_STRONG_MIN_CTX):
        level = 2
    if block_enabled and ctx >= cfg["block"]:
        level = 3
    over = bool(limit and ctx >= limit)
    if over:
        level = max(level, 2)
        if override_active(root):
            over = False  # the user chose to stay: remind, never order
    if level == 0:
        return 0
    state = os.path.join(tempfile.gettempdir(), "ctxguard_%s.txt" % sid)
    if event == "PostToolUse":
        last, mtime = read_state(state)
        if last is not None and ctx < last + POST_STEP and time.time() - mtime < POST_MIN_SECONDS:
            return 0
    first_in_session = read_state(state)[0] is None
    try:
        with open(state, "w") as fh:
            fh.write(str(int(ctx)))
    except Exception:
        pass
    note = ""
    if warns and first_in_session:
        note = " ctxguard config invalid: %s; using defaults for the rest." % "; ".join(warns[:3])
    k = int(ctx / 1000)
    if level == 3 and event == "UserPromptSubmit" and not override_active(root):
        blocked = {"decision": "block", "reason": (
            "ctxguard: this session is about %dk tokens (limit %dk). Open a NEW session and continue "
            "from a short handoff summary. To continue here anyway, create the file "
            ".claude/ctxguard.override in the project (it expires after 12 hours)."
            % (k, max(1, int(round(cfg["block"] / 1000.0))))
            + note)}
        if user_note and first_in_session:
            blocked["systemMessage"] = user_note
        print(json.dumps(blocked))
        return 0
    base = ("CONTEXT GUARD: this session's context is about %dk tokens and it is %.1f h old. "
            "Every turn re-reads all of it, which is what drains usage limits." % (k, age_h))
    done = False
    if over:
        try:
            done, unattended, _ = scan_handover(path, limit)
        except Exception:
            done, unattended = False, False
        if unattended or os.environ.get("CTXGUARD_UNATTENDED") == "1":
            over = done = False  # nobody there to hand over to: remind, never order
    if done == "agent":  # a launch proves nothing, but a second one would duplicate it
        msg = base + (" A handover subagent was already launched: do not launch a second one. That does not "
                      "prove the work was taken over: check it, tell the user, and finish the current step.")
    elif done:
        msg = base + (" A handover to a continuation session is recorded: do not open another. Finish the "
                      "current step, save any notes and leave the remaining work to it.")
    elif over:
        msg = base + (" Handover limit (%dk) PASSED. This is an order, not a suggestion: no cards, no "
                      "proposals, do the handover in this same reply. %s" % (int(limit / 1000), HANDOFF_STEPS))
    elif level >= 2:
        msg = base + (" STRONG RULE: do not launch new agents or workflows in this session. Finish the current "
                      "step, save any state or notes, tell the user plainly that a fresh session is needed, "
                      "and hand over with a short summary.")
    else:
        msg = base + (" SOFT RULE: finish the current step, keep it short, save any state or notes, "
                      "and propose a fresh session at the next natural break.")
    msg += note
    out = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": msg}}
    if user_note and first_in_session:
        out["systemMessage"] = user_note  # shown to the user, never to the model
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BaseException:
        sys.exit(0)
