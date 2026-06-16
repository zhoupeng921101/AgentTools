"""
ccaudit.parser
==============

Reads a single Claude Code session transcript (.jsonl) and turns it into a
structured "context audit" model: typed segments, a provenance graph, per-turn
token series, and aggregate stats.

The transcript schema (verified against Claude Code docs / real transcripts):

  Each line is one JSON record with a shared envelope:
    type        : "user" | "assistant" | "summary" | "system" | ...
    uuid        : str
    parentUuid  : str | None         (links records into a DAG)
    timestamp   : ISO-8601 str
    sessionId   : str
    cwd         : str
    gitBranch   : str
    version     : str
    isSidechain : bool               (true => subagent message)
    isMeta      : bool               (true => system/meta message)
    message     : {
        role    : "user" | "assistant",
        content : str | [ block, ... ],
        model   : str,
        usage   : { input_tokens, output_tokens,
                    cache_creation_input_tokens, cache_read_input_tokens }
    }

  Content blocks: {type:"text"}, {type:"thinking"}, {type:"tool_use", id,name,input},
  {type:"tool_result", tool_use_id, content, is_error}

What the transcript does NOT contain: the base system prompt and the tool
schemas as actually sent to the model. So this audits the conversation-side
context only. We flag that limitation in the model (`coverage`).
"""

import json
import os
import re

# ---------------------------------------------------------------------------
# Source typing + trust
# ---------------------------------------------------------------------------

# Tools whose *results* are external content the model did not author and that
# can carry injected instructions -> untrusted (the injection surface).
UNTRUSTED_TOOLS = {"WebFetch", "WebSearch"}

# Local tools: results come from the user's own machine/repo. Lower risk than
# the open web, but still data, not commands.
LOCAL_TOOLS = {
    "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob",
    "Grep", "Bash", "BashOutput", "LS", "TodoWrite", "Task",
}

SOURCE_COLORS = {
    "user_prompt": "user",
    "assistant_text": "assistant",
    "thinking": "thinking",
    "tool_call": "tool_call",
    "tool_result_local": "result_local",
    "tool_result_untrusted": "result_untrusted",
    "compaction_summary": "compaction",
    "system_meta": "system",
}


def _est_tokens(text):
    """Rough token estimate (~4 chars/token). Labeled as estimate in the UI."""
    if not text:
        return 0
    return max(1, round(len(text) / 4))


def _as_text(content):
    """Flatten a content value (str or list of blocks) to plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for b in content:
        if isinstance(b, str):
            parts.append(b)
        elif isinstance(b, dict):
            if "text" in b and isinstance(b["text"], str):
                parts.append(b["text"])
            elif b.get("type") == "tool_result":
                parts.append(_as_text(b.get("content")))
    return "\n".join(parts)


def _trust_for_tool(name):
    if not name:
        return "unknown"
    if name in UNTRUSTED_TOOLS or name.startswith("mcp__"):
        return "untrusted"
    if name in LOCAL_TOOLS:
        return "local"
    return "unknown"


def _tool_target(name, tool_input):
    """Pull the resource a tool acted on, for the relationship graph."""
    if not isinstance(tool_input, dict):
        return None, None
    if name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        p = tool_input.get("file_path") or tool_input.get("notebook_path")
        if p:
            return "file", p
    if name == "WebFetch":
        u = tool_input.get("url")
        if u:
            return "url", u
    if name == "WebSearch":
        q = tool_input.get("query")
        if q:
            return "search", q[:60]
    if name and name.startswith("mcp__"):
        return "mcp", name
    if name == "Bash":
        cmd = tool_input.get("command", "")
        return "command", (cmd[:48] + "…") if len(cmd) > 48 else cmd
    return None, None


# ---------------------------------------------------------------------------
# Main parse
# ---------------------------------------------------------------------------

def parse_session(path):
    records = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    session = {
        "id": None, "cwd": None, "gitBranch": None,
        "version": None, "model": None,
        "started": None, "ended": None,
        "num_records": len(records),
    }

    # First pass: index every tool_use id -> (name, input, seq)
    tool_index = {}
    for rec in records:
        msg = rec.get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tool_index[b.get("id")] = {
                        "name": b.get("name"),
                        "input": b.get("input"),
                    }

    events = []
    turns = []          # per assistant turn: real usage numbers
    nodes = {}          # graph nodes by id
    edges = []
    by_source = {}      # source_type -> est tokens
    counters = {
        "tool_calls": 0, "files_read": 0, "web_calls": 0,
        "mcp_calls": 0, "compactions": 0, "untrusted_tokens": 0,
        "subagent_msgs": 0,
    }
    peak_context = 0
    seq = 0
    turn_no = 0

    def add_node(nid, ntype, label, source_type=None, trust=None, tokens=0):
        if nid not in nodes:
            nodes[nid] = {
                "id": nid, "type": ntype, "label": label,
                "source_type": source_type, "trust": trust, "tokens": tokens,
            }
        return nodes[nid]

    for rec in records:
        rtype = rec.get("type")
        msg = rec.get("message") or {}
        role = msg.get("role")
        ts = rec.get("timestamp")
        uuid = rec.get("uuid")
        parent = rec.get("parentUuid")
        is_meta = bool(rec.get("isMeta"))
        is_side = bool(rec.get("isSidechain"))

        if session["id"] is None and rec.get("sessionId"):
            session["id"] = rec.get("sessionId")
        for k in ("cwd", "gitBranch", "version"):
            if not session.get(k) and rec.get(k):
                session[k] = rec.get(k)
        if not session.get("model") and msg.get("model"):
            session["model"] = msg.get("model")
        if ts:
            session["started"] = session["started"] or ts
            session["ended"] = ts
        if is_side:
            counters["subagent_msgs"] += 1

        content = msg.get("content")

        # ---- compaction summary -------------------------------------------
        if rtype == "summary":
            counters["compactions"] += 1
            txt = rec.get("summary") or _as_text(content)
            toks = _est_tokens(txt)
            seq += 1
            events.append(_event(
                seq, uuid, parent, ts, "compaction_summary",
                "上下文已压缩", toks, "model", flags=["compaction"],
                preview=txt, sidechain=is_side))
            by_source["compaction_summary"] = by_source.get("compaction_summary", 0) + toks
            continue

        # ---- system / meta -------------------------------------------------
        if rtype == "system" or is_meta:
            txt = _as_text(content)
            toks = _est_tokens(txt)
            seq += 1
            events.append(_event(
                seq, uuid, parent, ts, "system_meta",
                "系统 / 元信息", toks, "system", flags=[],
                preview=txt, sidechain=is_side))
            by_source["system_meta"] = by_source.get("system_meta", 0) + toks
            continue

        # ---- assistant -----------------------------------------------------
        if rtype == "assistant" or role == "assistant":
            usage = msg.get("usage") or {}
            in_tok = usage.get("input_tokens") or 0
            out_tok = usage.get("output_tokens") or 0
            cache_r = usage.get("cache_read_input_tokens") or 0
            cache_c = usage.get("cache_creation_input_tokens") or 0
            ctx_total = in_tok + cache_r + cache_c
            if ctx_total > peak_context:
                peak_context = ctx_total
            turn_no += 1
            turns.append({
                "turn": turn_no, "ts": ts,
                "input_tokens": in_tok, "output_tokens": out_tok,
                "cache_read": cache_r, "cache_creation": cache_c,
                "context_total": ctx_total,
            })
            assistant_node_id = "a:" + (uuid or str(seq))
            blocks = content if isinstance(content, list) else (
                [{"type": "text", "text": content}] if content else [])
            made_node = False
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "thinking":
                    txt = b.get("thinking") or b.get("text") or ""
                    toks = _est_tokens(txt)
                    seq += 1
                    events.append(_event(
                        seq, uuid, parent, ts, "thinking",
                        "思考", toks, "model", flags=[],
                        preview=txt, sidechain=is_side))
                    by_source["thinking"] = by_source.get("thinking", 0) + toks
                elif bt == "text":
                    txt = b.get("text") or ""
                    toks = _est_tokens(txt)
                    seq += 1
                    events.append(_event(
                        seq, uuid, parent, ts, "assistant_text",
                        "助手", toks, "model", flags=[],
                        preview=txt, sidechain=is_side))
                    by_source["assistant_text"] = by_source.get("assistant_text", 0) + toks
                    if not made_node:
                        add_node(assistant_node_id, "assistant",
                                 "第 " + str(turn_no) + " 轮", "assistant_text",
                                 "model", toks)
                        made_node = True
                elif bt == "tool_use":
                    name = b.get("name")
                    tinput = b.get("input")
                    toks = _est_tokens(json.dumps(tinput, ensure_ascii=False))
                    counters["tool_calls"] += 1
                    if name in UNTRUSTED_TOOLS:
                        counters["web_calls"] += 1
                    if name and name.startswith("mcp__"):
                        counters["mcp_calls"] += 1
                    seq += 1
                    events.append(_event(
                        seq, uuid, parent, ts, "tool_call",
                        name or "工具", toks, "model", flags=[],
                        tool_name=name, tool_use_id=b.get("id"),
                        preview=json.dumps(tinput, ensure_ascii=False),
                        sidechain=is_side))
                    by_source["tool_call"] = by_source.get("tool_call", 0) + toks
                    # graph: assistant -> tool_call -> target
                    if not made_node:
                        add_node(assistant_node_id, "assistant",
                                 "第 " + str(turn_no) + " 轮", "assistant_text",
                                 "model", 0)
                        made_node = True
                    call_id = "t:" + (b.get("id") or str(seq))
                    add_node(call_id, "tool_call", name or "工具",
                             "tool_call", "model", toks)
                    edges.append({"from": assistant_node_id, "to": call_id, "kind": "issues"})
                    kind, target = _tool_target(name, tinput)
                    if target:
                        tgt_id = kind + ":" + target
                        ttrust = _trust_for_tool(name)
                        add_node(tgt_id, kind, target, None, ttrust, 0)
                        edges.append({"from": call_id, "to": tgt_id, "kind": "targets"})
                        if kind == "file":
                            counters["files_read"] += 1

        # ---- user (prompt OR tool_result) ---------------------------------
        elif rtype == "user" or role == "user":
            # tool_result blocks arrive as user-role messages
            if isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result"
                    for b in content):
                for b in content:
                    if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                        continue
                    tuid = b.get("tool_use_id")
                    origin = tool_index.get(tuid, {})
                    name = origin.get("name")
                    trust = _trust_for_tool(name)
                    txt = _as_text(b.get("content"))
                    toks = _est_tokens(txt)
                    is_err = bool(b.get("is_error"))
                    stype = ("tool_result_untrusted" if trust == "untrusted"
                             else "tool_result_local")
                    flags = []
                    if trust == "untrusted":
                        flags.append("untrusted")
                        counters["untrusted_tokens"] += toks
                    if is_err:
                        flags.append("error")
                    if toks > 2000:
                        flags.append("large")
                    seq += 1
                    events.append(_event(
                        seq, uuid, parent, ts, stype,
                        (name or "工具") + " 结果", toks, trust, flags=flags,
                        tool_name=name, tool_use_id=tuid,
                        preview=txt, sidechain=is_side))
                    by_source[stype] = by_source.get(stype, 0) + toks
                    # graph: tool_call -> result
                    res_id = "r:" + (tuid or str(seq))
                    add_node(res_id, "tool_result", (name or "工具") + " ◂",
                             stype, trust, toks)
                    if tuid:
                        edges.append({"from": "t:" + tuid, "to": res_id, "kind": "returns"})
            else:
                txt = _as_text(content)
                toks = _est_tokens(txt)
                seq += 1
                events.append(_event(
                    seq, uuid, parent, ts, "user_prompt",
                    "用户 prompt", toks, "trusted", flags=[],
                    preview=txt, sidechain=is_side))
                by_source["user_prompt"] = by_source.get("user_prompt", 0) + toks
                pid = "u:" + (uuid or str(seq))
                add_node(pid, "user_prompt", txt[:40] or "提问",
                         "user_prompt", "trusted", toks)

    total_est = sum(by_source.values())
    stats = {
        "total_est_tokens": total_est,
        "peak_context_tokens": peak_context,
        "by_source": by_source,
        "untrusted_tokens": counters["untrusted_tokens"],
        "untrusted_pct": (round(100 * counters["untrusted_tokens"] / total_est, 1)
                          if total_est else 0),
        "tool_calls": counters["tool_calls"],
        "files_read": counters["files_read"],
        "web_calls": counters["web_calls"],
        "mcp_calls": counters["mcp_calls"],
        "compactions": counters["compactions"],
        "subagent_msgs": counters["subagent_msgs"],
        "num_turns": turn_no,
        "num_events": len(events),
    }

    coverage = {
        "captured": ["user_prompt", "assistant_text", "thinking", "tool_call",
                     "tool_result", "compaction_summary", "system_meta"],
        "missing": ["base_system_prompt", "tool_schemas"],
        "note": ("transcript 不记录基础 system prompt，也不记录发给模型的工具定义。"
                 "那些需要代理捕获（ANTHROPIC_BASE_URL）。下面的 token 总量仅为"
                 "对话侧；每段计数为估算值，而每轮的上下文大小是精确的"
                 "（message.usage）。"),
    }

    return {
        "session": session,
        "stats": stats,
        "coverage": coverage,
        "events": events,
        "turns": turns,
        "graph": {"nodes": list(nodes.values()), "edges": edges},
    }


def _event(seq, uuid, parent, ts, source_type, label, tokens, trust,
           flags=None, tool_name=None, tool_use_id=None, preview="",
           sidechain=False):
    # `preview` 传入的是完整原文：截断后给列表展示，完整文本另存 `_full`，
    # 供 /api/segment 按需取出。主响应 /api/session 会剥掉 `_full` 以保持精简。
    full = preview or ""
    return {
        "seq": seq, "uuid": uuid, "parentUuid": parent, "ts": ts,
        "source_type": source_type, "label": label, "tokens": tokens,
        "trust": trust, "flags": flags or [],
        "tool_name": tool_name, "tool_use_id": tool_use_id,
        "preview": full[:240], "sidechain": sidechain, "_full": full,
    }


# ---------------------------------------------------------------------------
# Session discovery (lightweight; full parse happens on demand)
# ---------------------------------------------------------------------------

_CMD_NAME_RE = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)


def _msg_text(msg):
    """First text block of a message (str content or a list of blocks)."""
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        for b in c:
            if isinstance(b, dict) and b.get("type") == "text":
                return b.get("text") or ""
    return ""


def _title_from_text(text):
    """Mirror what Claude Code shows when no AI/custom title exists: a
    slash-command start is shown as the command (e.g. "/init"); caveat /
    continuation / command-output boilerplate returns "" so the caller keeps
    scanning for the real first prompt."""
    t = (text or "").strip()
    if not t:
        return ""
    m = _CMD_NAME_RE.search(t)
    if m:
        return m.group(1).strip()
    if t.startswith(("Caveat:", "This session is being continued",
                     "<local-command-stdout>")):
        return ""
    return t


def _scan_meta(path):
    """Return (title, cwd, gitBranch) for one transcript, matching the name
    Claude Code itself shows in /resume.

    Title source priority (verified against real transcripts under
    ~/.claude/projects):
      1. `custom-title` record  -> the user-set name (e.g. via rename). Wins,
         and the *last* one wins since the user can rename more than once.
      2. `ai-title` record      -> Claude Code's auto-generated short title
         (e.g. "Check Claude Code CLI version updates"). Stable: it is written
         once and re-emitted unchanged, so the first one seen is authoritative.
      3. first real user prompt -> only when neither title record exists
         (short / very old sessions), mirroring the previous behaviour.

    These title records are NOT confined to the head of the file: ai-title
    typically lands within the first ~20 lines, but a custom-title (rename) can
    appear anywhere -- a user may rename mid-session, or rename more than once
    (e.g. "流程管线" -> "Agent流水管线"), and only the final value is the name
    Claude Code shows. So we must stream the whole file rather than stop at the
    first title seen. To keep listing 200+ sessions fast we cheap-pre-filter
    each line with a substring test before paying for json.loads (a full pass
    over all transcripts, ~16 MB at most, measured at ~2 ms/file).
    """
    custom_title = ""        # type 2->1: user rename (last wins)
    ai_title = ""            # auto title (first wins; stable)
    first_prompt = ""        # fallback
    cwd, branch = None, None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                # Cheap pre-filter: only json.loads lines that can matter.
                has_custom = '"custom-title"' in line
                has_ai = (not ai_title) and '"ai-title"' in line
                need_meta = (cwd is None) or (branch is None)
                need_prompt = (not first_prompt) and '"user"' in line
                if not (has_custom or has_ai or need_meta or need_prompt):
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rtype = rec.get("type")
                if rtype == "custom-title":
                    ct = (rec.get("customTitle") or "").strip()
                    if ct:
                        custom_title = ct      # last custom-title wins
                    continue
                if rtype == "ai-title":
                    if not ai_title:
                        at = (rec.get("aiTitle") or "").strip()
                        if at:
                            ai_title = at      # first (stable) ai-title
                    continue
                if cwd is None and rec.get("cwd"):
                    cwd = rec.get("cwd")
                if branch is None and rec.get("gitBranch"):
                    branch = rec.get("gitBranch")
                msg = rec.get("message") or {}
                if not first_prompt \
                        and (rtype == "user" or msg.get("role") == "user") \
                        and not rec.get("isMeta"):
                    first_prompt = _title_from_text(_msg_text(msg))
                # No early break: a later custom-title (rename) must win, so we
                # have to reach EOF. The substring pre-filter keeps this cheap.
    except OSError:
        pass
    title = custom_title or ai_title or first_prompt
    return title, cwd, branch


def list_sessions(projects_dir):
    out = []
    if not os.path.isdir(projects_dir):
        return out
    for proj in sorted(os.listdir(projects_dir)):
        pdir = os.path.join(projects_dir, proj)
        if not os.path.isdir(pdir):
            continue
        for fn in os.listdir(pdir):
            if not fn.endswith(".jsonl"):
                continue
            fpath = os.path.join(pdir, fn)
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            title, cwd, branch = _scan_meta(fpath)
            # Fall back to decoding the folder name if cwd absent.
            decoded = cwd or re.sub(r"^-", "/", proj).replace("-", "/")
            out.append({
                "id": fn[:-6],
                "file": fpath,
                "project": proj,
                "project_path": decoded,
                "git_branch": branch or "",
                "is_subagent": fn.startswith("agent-"),
                "title": (title[:80] or "(no prompt)"),
                "mtime": st.st_mtime,
                "size": st.st_size,
            })
    out.sort(key=lambda s: s["mtime"], reverse=True)
    return out
