"""
ccaudit.proxy_parser
====================

Turns a group of proxy-captured request snapshots into the same audit model
shape the JSONL parser produces, so the existing dashboard renders it unchanged.

The crucial difference from the transcript: a captured request is the *full
payload as sent to the model*, so we can now audit the two things the JSONL
never contains —

    * the base `system` prompt blocks, and
    * the `tools` schemas (each tool's name/description/input_schema).

A capture "group" is one conversation: several snapshots (one per API call),
each a superset of the previous. We read real per-call token usage from every
snapshot (for the growth chart) and decompose the *last, most complete*
snapshot into segments.
"""

import json
import os
import re

from parser import (
    _est_tokens, _as_text, _trust_for_tool, _tool_target, _event,
)

REMINDER_RE = re.compile(r"<system-reminder>(.*?)</system-reminder>", re.S)


def _load_group(group_dir):
    snaps = []
    for fn in sorted(os.listdir(group_dir)):
        if fn.startswith("req-") and fn.endswith(".json"):
            try:
                with open(os.path.join(group_dir, fn), "r", encoding="utf-8") as fh:
                    snaps.append(json.load(fh))
            except (OSError, json.JSONDecodeError):
                continue
    snaps.sort(key=lambda s: s.get("seq", 0))
    return snaps


def parse_capture_group(group_dir):
    snaps = _load_group(group_dir)
    gid = os.path.basename(group_dir.rstrip("/"))
    if not snaps:
        return {"session": {"id": gid, "source": "proxy"}, "stats": {},
                "coverage": {}, "events": [], "turns": [],
                "graph": {"nodes": [], "edges": []}}

    last = snaps[-1]
    # ---- per-call token series (real usage) ----
    turns = []
    peak = 0
    for i, s in enumerate(snaps, 1):
        u = s.get("usage") or {}
        inp = u.get("input_tokens") or 0
        cr = u.get("cache_read_input_tokens") or 0
        cc = u.get("cache_creation_input_tokens") or 0
        total = inp + cr + cc
        peak = max(peak, total)
        turns.append({
            "turn": i, "ts": s.get("captured_at"),
            "input_tokens": inp, "output_tokens": u.get("output_tokens") or 0,
            "cache_read": cr, "cache_creation": cc, "context_total": total,
        })

    events = []
    by_source = {}
    nodes = {}
    edges = []
    counters = {"tool_calls": 0, "web_calls": 0, "mcp_calls": 0, "files_read": 0,
                "untrusted_tokens": 0, "tool_schemas": 0, "compactions": 0}
    seq = 0

    def add_node(nid, ntype, label, source_type=None, trust=None, tokens=0):
        nodes.setdefault(nid, {"id": nid, "type": ntype, "label": label,
                               "source_type": source_type, "trust": trust, "tokens": tokens})

    def emit(source_type, label, tokens, trust, **kw):
        nonlocal seq
        seq += 1
        ev = _event(seq, None, None, last.get("captured_at"), source_type,
                    label, tokens, trust, **kw)
        events.append(ev)
        by_source[source_type] = by_source.get(source_type, 0) + tokens
        return ev

    # ---- system blocks (the base prompt — invisible in the transcript) ----
    system = last.get("system")
    sys_blocks = []
    if isinstance(system, str):
        sys_blocks = [system]
    elif isinstance(system, list):
        sys_blocks = [b.get("text", "") if isinstance(b, dict) else str(b) for b in system]
    for i, txt in enumerate(sys_blocks):
        toks = _est_tokens(txt)
        ident = ("claude.ai/code" in txt.lower() or "you are claude code" in txt.lower())
        label = ("system · 身份/规则" if (i == 0 and ident)
                 else f"system 块 {i + 1}")
        emit("system_prompt", label, toks, "system", preview=txt)

    # ---- tool schemas (each tool definition's footprint) ----
    tools = last.get("tools") or []
    called_names = set()
    for m in last.get("messages") or []:
        c = m.get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    called_names.add(b.get("name"))
    for t in tools:
        if not isinstance(t, dict):
            continue
        name = t.get("name", "tool")
        toks = _est_tokens(json.dumps(t, ensure_ascii=False))
        counters["tool_schemas"] += 1
        trust = "untrusted" if (name in ("WebFetch", "WebSearch") or str(name).startswith("mcp__")) else "definition"
        emit("tool_schema", name, toks, "definition",
             tool_name=name, preview=(t.get("description") or ""),
             flags=(["untrusted-source"] if trust == "untrusted" else []))
        # graph: show schemas for tools that were actually called
        if name in called_names:
            add_node("ts:" + name, "tool_schema", name, "tool_schema", "definition", toks)

    # ---- messages (same decomposition as the transcript) ----
    tool_index = {}
    for m in last.get("messages") or []:
        c = m.get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tool_index[b.get("id")] = b.get("name")

    turn_no = 0
    for m in last.get("messages") or []:
        role = m.get("role")
        content = m.get("content")
        if role == "user":
            if isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                for b in content:
                    if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                        continue
                    name = tool_index.get(b.get("tool_use_id"))
                    trust = _trust_for_tool(name)
                    txt = _as_text(b.get("content"))
                    toks = _est_tokens(txt)
                    stype = "tool_result_untrusted" if trust == "untrusted" else "tool_result_local"
                    flags = []
                    if trust == "untrusted":
                        flags.append("untrusted"); counters["untrusted_tokens"] += toks
                    if b.get("is_error"):
                        flags.append("error")
                    if toks > 2000:
                        flags.append("large")
                    emit(stype, (name or "工具") + " 结果", toks, trust,
                         flags=flags, tool_name=name, tool_use_id=b.get("tool_use_id"),
                         preview=txt)
                    rid = "r:" + (b.get("tool_use_id") or str(seq))
                    add_node(rid, "tool_result", (name or "工具") + " ◂", stype, trust, toks)
                    if b.get("tool_use_id"):
                        edges.append({"from": "t:" + b["tool_use_id"], "to": rid, "kind": "returns"})
            else:
                txt = _as_text(content)
                # split out injected <system-reminder> spans
                reminders = REMINDER_RE.findall(txt)
                core = REMINDER_RE.sub("", txt).strip()
                for rm in reminders:
                    emit("injected_instructions", "system-reminder", _est_tokens(rm),
                         "system", flags=["injected"], preview=rm)
                if core:
                    toks = _est_tokens(core)
                    emit("user_prompt", "用户 prompt", toks, "trusted", preview=core)
                    add_node("u:" + str(seq), "user_prompt", core[:40] or "提问",
                             "user_prompt", "trusted", toks)
        elif role == "assistant":
            turn_no += 1
            anode = "a:" + str(turn_no)
            blocks = content if isinstance(content, list) else (
                [{"type": "text", "text": content}] if content else [])
            made = False
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "thinking":
                    txt = b.get("thinking") or b.get("text") or ""
                    emit("thinking", "思考", _est_tokens(txt), "model", preview=txt)
                elif bt == "text":
                    txt = b.get("text") or ""
                    emit("assistant_text", "助手", _est_tokens(txt), "model", preview=txt)
                    if not made:
                        add_node(anode, "assistant", "第 " + str(turn_no) + " 轮", "assistant_text", "model", 0)
                        made = True
                elif bt == "tool_use":
                    name = b.get("name")
                    toks = _est_tokens(json.dumps(b.get("input"), ensure_ascii=False))
                    counters["tool_calls"] += 1
                    if name in ("WebFetch", "WebSearch"):
                        counters["web_calls"] += 1
                    if name and str(name).startswith("mcp__"):
                        counters["mcp_calls"] += 1
                    emit("tool_call", name or "工具", toks, "model",
                         tool_name=name, tool_use_id=b.get("id"),
                         preview=json.dumps(b.get("input"), ensure_ascii=False))
                    if not made:
                        add_node(anode, "assistant", "第 " + str(turn_no) + " 轮", "assistant_text", "model", 0)
                        made = True
                    cid = "t:" + (b.get("id") or str(seq))
                    add_node(cid, "tool_call", name or "工具", "tool_call", "model", toks)
                    edges.append({"from": anode, "to": cid, "kind": "issues"})
                    if ("ts:" + str(name)) in nodes:
                        edges.append({"from": "ts:" + name, "to": cid, "kind": "defines"})
                    kind, target = _tool_target(name, b.get("input"))
                    if target:
                        tg = kind + ":" + target
                        add_node(tg, kind, target, None, _trust_for_tool(name), 0)
                        edges.append({"from": cid, "to": tg, "kind": "targets"})
                        if kind == "file":
                            counters["files_read"] += 1

    total_est = sum(by_source.values())
    sys_tokens = by_source.get("system_prompt", 0)
    schema_tokens = by_source.get("tool_schema", 0)
    stats = {
        "total_est_tokens": total_est,
        "peak_context_tokens": peak,
        "by_source": by_source,
        "untrusted_tokens": counters["untrusted_tokens"],
        "untrusted_pct": round(100 * counters["untrusted_tokens"] / total_est, 1) if total_est else 0,
        "system_prompt_tokens": sys_tokens,
        "tool_schema_tokens": schema_tokens,
        "tool_schemas": counters["tool_schemas"],
        "tool_calls": counters["tool_calls"],
        "files_read": counters["files_read"],
        "web_calls": counters["web_calls"],
        "mcp_calls": counters["mcp_calls"],
        "compactions": counters["compactions"],
        "subagent_msgs": 0,
        "num_turns": len(turns),
        "num_events": len(events),
    }
    coverage = {
        "captured": ["system_prompt", "tool_schema", "injected_instructions",
                     "user_prompt", "assistant_text", "thinking", "tool_call",
                     "tool_result"],
        "missing": [],
        "note": ("已在代理处捕获全量负载：包含 system prompt 和每个工具 schema"
                 "——这就是发给模型的真实上下文。每轮上下文大小是精确的"
                 "（response usage）；每段 token 计数为估算值。"),
    }
    session = {
        "id": gid, "source": "proxy",
        "model": last.get("model"),
        "cwd": None, "gitBranch": None,
        "version": None,
        "started": snaps[0].get("captured_at"),
        "ended": last.get("captured_at"),
        "num_records": len(snaps),
        "num_api_calls": len(snaps),
    }
    return {"session": session, "stats": stats, "coverage": coverage,
            "events": events, "turns": turns,
            "graph": {"nodes": list(nodes.values()), "edges": edges}}


def list_capture_groups(capture_dir):
    out = []
    if not capture_dir or not os.path.isdir(capture_dir):
        return out
    for gid in sorted(os.listdir(capture_dir)):
        gdir = os.path.join(capture_dir, gid)
        if not os.path.isdir(gdir):
            continue
        reqs = [f for f in os.listdir(gdir) if f.startswith("req-") and f.endswith(".json")]
        if not reqs:
            continue
        title, updated = gid, None
        idx = os.path.join(gdir, "_group.json")
        if os.path.exists(idx):
            try:
                meta = json.load(open(idx, encoding="utf-8"))
                title = meta.get("title", gid); updated = meta.get("updated")
            except (OSError, json.JSONDecodeError):
                pass
        try:
            mtime = max(os.stat(os.path.join(gdir, f)).st_mtime for f in reqs)
            size = sum(os.stat(os.path.join(gdir, f)).st_size for f in reqs)
        except OSError:
            mtime, size = 0, 0
        out.append({
            "id": gid, "dir": gdir, "source": "proxy",
            "project": "proxy captures", "project_path": "proxy captures",
            "git_branch": "", "is_subagent": False,
            "title": title, "api_calls": len(reqs),
            "mtime": mtime, "size": size,
        })
    out.sort(key=lambda s: s["mtime"], reverse=True)
    return out
