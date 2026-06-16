"""
ccaudit.hooks_parser
====================

Reads a per-session hook event log (written by cc_hook.py) and turns it into a
normalized "provenance" timeline: when context changed and why. This is the
layer that explains things the transcript and the proxy payload can't —
instruction loads (CLAUDE.md), slash-command expansions, and the trigger of a
compaction (manual vs auto).
"""

import json
import os

# event -> (display label, category used for coloring/trust)
# categories reuse the dashboard's source palette keys.
EVENT_META = {
    "SessionStart":        ("会话开始", "system_meta"),
    "SessionEnd":          ("会话结束", "system_meta"),
    "InstructionsLoaded":  ("指令已加载（CLAUDE.md / 记忆）", "system_prompt"),
    "UserPromptSubmit":    ("用户 prompt 提交", "user_prompt"),
    "UserPromptExpansion": ("prompt 已展开（斜杠 / 命令）", "injected_instructions"),
    "PreToolUse":          ("工具调用", "tool_call"),
    "PostToolUse":         ("工具结果", "tool_result_local"),
    "PreCompact":          ("压缩开始", "compaction_summary"),
    "PostCompact":         ("压缩完成", "compaction_summary"),
    "SubagentStop":        ("子代理停止", "system_meta"),
    "Stop":                ("轮次停止", "system_meta"),
}

UNTRUSTED_TOOLS = {"WebFetch", "WebSearch"}


def find_log(hooks_dir, session_id):
    if not hooks_dir or not session_id:
        return None
    p = os.path.join(hooks_dir, os.path.basename(session_id) + ".jsonl")
    return p if os.path.exists(p) else None


def has_log(hooks_dir, session_id):
    return find_log(hooks_dir, session_id) is not None


def parse_hook_log(path):
    records = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return {"provenance": [], "stats": {}}

    prov = []
    counts = {}
    stats = {
        "prompts": 0, "expansions": 0, "instruction_loads": 0,
        "compactions_manual": 0, "compactions_auto": 0,
        "tool_pre": 0, "tool_post": 0, "events": 0,
    }

    for i, r in enumerate(records, 1):
        ev = r.get("event") or "Unknown"
        f = r.get("fields") or {}
        label, category = EVENT_META.get(ev, (ev, "system_meta"))
        detail = ""
        trust = "model"

        if ev == "UserPromptSubmit":
            detail = (f.get("prompt") or "").strip()
            stats["prompts"] += 1
            trust = "trusted"
        elif ev == "UserPromptExpansion":
            detail = (f.get("expanded") or f.get("command") or "").strip()
            stats["expansions"] += 1
            trust = "system"
        elif ev == "InstructionsLoaded":
            detail = (f.get("source") or f.get("reason") or "指令文件已加载")
            stats["instruction_loads"] += 1
            trust = "system"
        elif ev in ("PreToolUse", "PostToolUse"):
            tname = f.get("tool_name") or "tool"
            label = f"{label} · {tname}"
            if ev == "PreToolUse":
                stats["tool_pre"] += 1
                detail = f.get("tool_input") or ""
            else:
                stats["tool_post"] += 1
                rl = f.get("tool_response_len")
                detail = f.get("tool_response") or ""
                if rl is not None:
                    detail = f"[{rl} 字符] " + detail
            if tname in UNTRUSTED_TOOLS or str(tname).startswith("mcp__"):
                category = ("tool_result_untrusted" if ev == "PostToolUse" else "tool_call")
                trust = "untrusted"
            else:
                trust = "local" if ev == "PostToolUse" else "model"
        elif ev in ("PreCompact", "PostCompact"):
            trig = (f.get("trigger") or f.get("matcher") or "").lower()
            if ev == "PreCompact":
                if "auto" in trig:
                    stats["compactions_auto"] += 1
                else:
                    stats["compactions_manual"] += 1
            detail = "触发: " + (trig or "manual")
        elif ev == "SessionStart":
            detail = "来源: " + str(f.get("source") or "startup")

        counts[ev] = counts.get(ev, 0) + 1
        stats["events"] += 1
        prov.append({
            "seq": i, "ts": r.get("ts"), "event": ev,
            "label": label, "category": category, "trust": trust,
            "detail": (detail or "")[:240],
            "tool_name": f.get("tool_name"),
        })

    stats["by_event"] = counts
    return {"provenance": prov, "stats": stats}
