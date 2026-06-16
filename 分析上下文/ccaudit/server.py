#!/usr/bin/env python3
"""
ccaudit.server
==============

A zero-dependency local web server for auditing Claude Code session context.

    python3 server.py                 # reads ~/.claude/projects
    python3 server.py --demo          # reads the bundled sample_projects
    python3 server.py --projects-dir /path/to/projects --port 7842

It serves a single-page dashboard and two JSON endpoints:

    GET /api/sessions                 -> list of sessions (lightweight scan)
    GET /api/session?id=<id>          -> full audit model for one session,
                                         parsed *on demand* when selected.

Nothing is precomputed or cached to disk; selecting a session reads and parses
its transcript live, so the view always reflects the current file.
"""

import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import parser as ccparser
import proxy_parser
import hooks_parser

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")


class Handler(BaseHTTPRequestHandler):
    projects_dir = None  # set on the class before serving
    captures_dir = None
    hooks_dir = None

    def log_message(self, fmt, *args):
        sys.stderr.write("  %s\n" % (fmt % args))

    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, ctype):
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            self.send_error(404, "Not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        route = u.path

        if route == "/" or route == "/index.html":
            idx = os.path.join(STATIC, "index.html")
            if not os.path.exists(idx):
                idx = os.path.join(HERE, "index.html")  # tolerate flat layout
            return self._send_file(idx, "text/html; charset=utf-8")

        if route == "/api/sessions":
            try:
                transcripts = ccparser.list_sessions(self.projects_dir)
                for s in transcripts:
                    s["source"] = "transcript"
                    s["has_hooks"] = hooks_parser.has_log(self.hooks_dir, s["id"])
                captures = proxy_parser.list_capture_groups(self.captures_dir)
            except Exception as exc:  # noqa: BLE001 - surface to client
                return self._send_json({"error": str(exc)}, status=500)
            merged = captures + transcripts
            merged.sort(key=lambda s: s.get("mtime", 0), reverse=True)
            # Strip absolute paths from the client payload; the server resolves
            # ids back to files/dirs itself.
            safe = [{k: v for k, v in s.items() if k not in ("file", "dir")} for s in merged]
            return self._send_json({
                "projects_dir": self.projects_dir,
                "captures_dir": self.captures_dir,
                "count": len(safe),
                "sessions": safe,
            })

        if route == "/api/session":
            q = parse_qs(u.query)
            sid = (q.get("id") or [None])[0]
            source = (q.get("source") or ["transcript"])[0]
            if not sid:
                return self._send_json({"error": "缺少会话 id"}, status=400)
            try:
                if source == "proxy":
                    gdir = self._resolve_group(sid)
                    if not gdir:
                        return self._send_json({"error": "未找到该捕获分组"}, status=404)
                    audit = proxy_parser.parse_capture_group(gdir)
                else:
                    target = self._resolve(sid)
                    if not target:
                        return self._send_json({"error": "未找到该会话"}, status=404)
                    audit = ccparser.parse_session(target)
                    # Enrich with hook provenance if a log exists for this session.
                    log = hooks_parser.find_log(self.hooks_dir, sid)
                    if log:
                        h = hooks_parser.parse_hook_log(log)
                        audit["provenance"] = h["provenance"]
                        audit["prov_stats"] = h["stats"]
            except Exception as exc:  # noqa: BLE001
                return self._send_json({"error": str(exc)}, status=500)
            # `_full`（每段完整原文）只供 /api/segment 取用，主响应剥掉以精简负载。
            for e in audit.get("events", []):
                e.pop("_full", None)
            return self._send_json(audit)

        if route == "/api/segment":
            q = parse_qs(u.query)
            sid = (q.get("id") or [None])[0]
            source = (q.get("source") or ["transcript"])[0]
            try:
                seq = int((q.get("seq") or [""])[0])
            except ValueError:
                seq = None
            if not sid or seq is None:
                return self._send_json({"error": "缺少参数（id / seq）"}, status=400)
            try:
                if source == "proxy":
                    gdir = self._resolve_group(sid)
                    if not gdir:
                        return self._send_json({"error": "未找到该捕获分组"}, status=404)
                    audit = proxy_parser.parse_capture_group(gdir)
                else:
                    target = self._resolve(sid)
                    if not target:
                        return self._send_json({"error": "未找到该会话"}, status=404)
                    audit = ccparser.parse_session(target)
                ev = next((e for e in audit.get("events", []) if e.get("seq") == seq), None)
                if not ev:
                    return self._send_json({"error": "未找到该上下文段（seq=%s）" % seq}, status=404)
                # ev 含 `_full`（完整原文），抽屉前端按需取用并渲染。
                return self._send_json({"segment": ev})
            except Exception as exc:  # noqa: BLE001
                return self._send_json({"error": str(exc)}, status=500)

        self.send_error(404, "Not found")

    def _resolve(self, sid):
        """Map a transcript session id to a file path, guarding traversal."""
        sid = os.path.basename(sid)  # no path tricks
        for s in ccparser.list_sessions(self.projects_dir):
            if s["id"] == sid:
                return s["file"]
        return None

    def _resolve_group(self, gid):
        """Map a proxy capture group id to its dir, guarding traversal."""
        gid = os.path.basename(gid)
        for g in proxy_parser.list_capture_groups(self.captures_dir):
            if g["id"] == gid:
                return g["dir"]
        return None


def main():
    ap = argparse.ArgumentParser(description="Claude Code 上下文审计")
    ap.add_argument("--projects-dir", default=None,
                    help="Claude Code projects 目录的路径 "
                         "(默认: ~/.claude/projects, 或 $CLAUDE_CONFIG_DIR)")
    ap.add_argument("--captures-dir", default=None,
                    help="代理捕获目录的路径 (默认: 若存在则用 ./captures)")
    ap.add_argument("--hooks-dir", default=None,
                    help="钩子事件日志目录的路径 (默认: 若存在则用 ./hooks-log)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 7842)))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--demo", action="store_true",
                    help="使用自带的 sample_projects + sample_captures + sample_hooks 样例")
    args = ap.parse_args()

    if args.demo:
        projects = os.path.join(HERE, "sample_projects")
        captures = os.path.join(HERE, "sample_captures")
        hooks = os.path.join(HERE, "sample_hooks")
    else:
        if args.projects_dir:
            projects = os.path.expanduser(args.projects_dir)
        else:
            cfg = os.environ.get("CLAUDE_CONFIG_DIR")
            base = os.path.expanduser(cfg) if cfg else os.path.expanduser("~/.claude")
            projects = os.path.join(base, "projects")
        if args.captures_dir:
            captures = os.path.expanduser(args.captures_dir)
        else:
            local = os.path.join(os.getcwd(), "captures")
            captures = local if os.path.isdir(local) else os.path.join(HERE, "captures")
        if args.hooks_dir:
            hooks = os.path.expanduser(args.hooks_dir)
        else:
            lh = os.path.join(os.getcwd(), "hooks-log")
            hooks = lh if os.path.isdir(lh) else os.path.join(HERE, "hooks-log")

    if not os.path.isdir(projects) and not os.path.isdir(captures):
        print(f"! 既没找到 projects 目录 ({projects})，也没找到 captures 目录 "
              f"({captures})。", file=sys.stderr)
        print("  请用 --projects-dir / --captures-dir 指定，或用 --demo 运行。",
              file=sys.stderr)

    Handler.projects_dir = projects
    Handler.captures_dir = captures
    Handler.hooks_dir = hooks
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print("ccaudit — Claude Code 上下文审计")
    print(f"  对话记录 : {projects}")
    print(f"  代理捕获 : {captures}")
    print(f"  钩子日志 : {hooks}")
    print(f"  打开地址 : {url}")
    print("  (Ctrl-C 停止)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n再见")


if __name__ == "__main__":
    main()
