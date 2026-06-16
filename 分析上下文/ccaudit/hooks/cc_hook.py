#!/usr/bin/env python3
"""
ccaudit hook — passive provenance recorder
==========================================

Claude Code invokes this once per lifecycle event (SessionStart,
UserPromptSubmit, UserPromptExpansion, PreToolUse, PostToolUse, PreCompact,
PostCompact, InstructionsLoaded, ...). Each invocation receives a JSON object
on stdin and we append one normalized line to a per-session log:

    <hooks-dir>/<session_id>.jsonl

This is the only source that records *when and why* context changed —
e.g. the moment CLAUDE.md was loaded, or a /slash command expanded, or a
compaction fired (and whether it was manual or auto). The transcript and the
proxy payload show the *result*; the hooks show the *trigger*.

Hard rules (so this can never disrupt a real Claude Code session):
  * Write only to the log file. NOTHING is ever printed to stdout — for
    UserPromptSubmit / UserPromptExpansion / SessionStart, stdout would be
    injected into the model's context, which is exactly what we must not do.
  * Any error is swallowed and we exit 0. A logging bug must not block a tool
    call or reject a prompt.
  * Large / sensitive fields (tool outputs, prompts) are truncated; we keep the
    full length so footprint is visible without storing everything.

Log dir resolution: argv[1]  ->  $CCAUDIT_HOOKS_DIR  ->  ~/.claude/ccaudit-hooks
"""

import sys


def _main():
    import json
    import os
    import time

    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        data = {"_unparsed": raw[:500]}

    if len(sys.argv) > 1 and sys.argv[1]:
        hooks_dir = sys.argv[1]
    elif os.environ.get("CCAUDIT_HOOKS_DIR"):
        hooks_dir = os.environ["CCAUDIT_HOOKS_DIR"]
    else:
        hooks_dir = os.path.expanduser("~/.claude/ccaudit-hooks")
    os.makedirs(hooks_dir, exist_ok=True)

    session_id = data.get("session_id") or "unknown"
    # Guard against path tricks in the (machine-supplied) session id.
    session_id = os.path.basename(str(session_id))
    event = data.get("hook_event_name") or "Unknown"

    def trunc(v, n):
        if v is None:
            return None, 0
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        return s[:n], len(s)

    # Keep a small, curated set of fields; truncate the big/sensitive ones.
    fields = {}
    for key, limit in (("prompt", 2000), ("expanded", 2000), ("command", 400),
                       ("message", 400), ("custom_instructions", 800),
                       ("reason", 400)):
        if key in data and data.get(key) is not None:
            t, full = trunc(data.get(key), limit)
            fields[key] = t
            fields[key + "_len"] = full
    for key in ("source", "trigger", "matcher", "permission_mode",
                "tool_name", "tool_use_id", "agent_type", "stop_hook_active"):
        if key in data:
            fields[key] = data.get(key)
    if "tool_input" in data:
        t, full = trunc(data.get("tool_input"), 600)
        fields["tool_input"] = t
        fields["tool_input_len"] = full
    if "tool_response" in data:
        t, full = trunc(data.get("tool_response"), 600)
        fields["tool_response"] = t
        fields["tool_response_len"] = full

    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "event": event,
        "session_id": session_id,
        "cwd": data.get("cwd"),
        "fields": fields,
    }

    path = os.path.join(hooks_dir, session_id + ".jsonl")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    try:
        _main()
    except Exception:
        # Never disrupt the host session; never emit anything to stdout.
        pass
    sys.exit(0)
