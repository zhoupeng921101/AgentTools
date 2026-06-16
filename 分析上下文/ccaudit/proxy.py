#!/usr/bin/env python3
"""
ccaudit.proxy
=============

A transparent, capturing proxy that sits between Claude Code and the Anthropic
API. Point Claude Code at it:

    # terminal 1 — start the proxy
    python3 proxy.py --capture-dir captures

    # terminal 2 — run Claude Code through it
    ANTHROPIC_BASE_URL=http://127.0.0.1:7843 claude

Every /v1/messages request is logged to disk as a full context snapshot:
the `system` blocks, the `tools` schemas, and the `messages` array exactly as
sent — the parts the JSONL transcript never records. The response is streamed
straight back to Claude Code (no buffering of the client stream), while a copy
is parsed to pull the real token `usage`.

Design rules (so Claude Code keeps working):
  * All request headers are forwarded unchanged except Host / Accept-Encoding —
    in particular `anthropic-beta` is preserved (dropping it causes 400s).
  * The request body is forwarded byte-for-byte (no field stripping).
  * The response is piped chunk-by-chunk to the client, never collected first.
  * API keys / auth headers are NEVER written to the capture files.

Captures are grouped into a "session" by a hash of the first user message, so
all turns of one conversation land together.
"""

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}


def _first_user_text(messages):
    for m in messages or []:
        if m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "text":
                    return b.get("text") or ""
    return ""


def _group_id(messages):
    txt = _first_user_text(messages)
    # Strip injected reminder spans so the group key is the real first prompt.
    core = re.sub(r"<system-reminder>.*?</system-reminder>", "", txt, flags=re.S)
    core = core.strip()[:2000]
    if not core:
        return "misc"
    return hashlib.sha1(core.encode("utf-8", "replace")).hexdigest()[:12]


def _title(messages):
    txt = _first_user_text(messages)
    txt = re.sub(r"<system-reminder>.*?</system-reminder>", "", txt, flags=re.S)
    return " ".join(txt.split())[:80] or "(no prompt)"


def _parse_usage(raw_bytes):
    """Pull token usage from an SSE stream or a plain JSON response."""
    usage = {"input_tokens": 0, "output_tokens": 0,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    text = raw_bytes.decode("utf-8", "replace")
    found = False
    # SSE: many "data: {json}" lines
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "message_start":
            u = (obj.get("message") or {}).get("usage") or {}
            for k in usage:
                if k in u:
                    usage[k] = u[k]
            found = True
        elif obj.get("type") == "message_delta":
            u = obj.get("usage") or {}
            if "output_tokens" in u:
                usage["output_tokens"] = u["output_tokens"]
            found = True
    if found:
        return usage
    # Non-streaming JSON response
    try:
        obj = json.loads(text)
        u = obj.get("usage") or {}
        for k in usage:
            if k in u:
                usage[k] = u[k]
    except json.JSONDecodeError:
        pass
    return usage


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream = None         # (scheme, host, port)
    capture_dir = None

    def log_message(self, fmt, *args):
        pass  # we print our own concise lines

    # ---- both GET and POST go through the same relay ----
    def do_GET(self):
        self._relay("GET")

    def do_POST(self):
        self._relay("POST")

    def do_DELETE(self):
        self._relay("DELETE")

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _relay(self, method):
        body = self._read_body()
        scheme, host, port = self.upstream

        # Build forwarded headers: keep everything except Host / Accept-Encoding
        # / hop-by-hop. Force identity so we can read the SSE for usage.
        fwd = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in HOP_BY_HOP or lk in ("host", "accept-encoding", "content-length"):
                continue
            fwd[k] = v
        fwd["Host"] = host if not _default_port(scheme, port) else f"{host}:{port}"
        fwd["Accept-Encoding"] = "identity"

        t0 = time.time()
        try:
            conn = (http.client.HTTPSConnection(host, port, timeout=900)
                    if scheme == "https"
                    else http.client.HTTPConnection(host, port, timeout=900))
            conn.request(method, self.path, body=body, headers=fwd)
            resp = conn.getresponse()
        except Exception as exc:  # noqa: BLE001
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            msg = json.dumps({"error": {"type": "proxy_error", "message": str(exc)}}).encode()
            self.send_header("Content-Length", str(len(msg)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(msg)
            self.close_connection = True
            self._capture(method, body, b"", 0, error=str(exc))
            print(f"  ! {method} {self.path} -> 上游错误: {exc}", file=sys.stderr)
            return

        # Relay status + headers (drop hop-by-hop + length/encoding; close-delimit)
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            lk = k.lower()
            if lk in HOP_BY_HOP or lk in ("content-length", "content-encoding"):
                continue
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()

        # Stream chunks straight to the client; tee into a buffer for usage.
        buf = bytearray()
        try:
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                buf.extend(chunk)
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()
            self.close_connection = True

        latency = int((time.time() - t0) * 1000)
        self._capture(method, body, bytes(buf), latency)
        print(f"  · {method} {self.path} {resp.status} {latency}ms", file=sys.stderr)

    def _capture(self, method, body, resp_bytes, latency, error=None):
        if not self.capture_dir:
            return
        # Only snapshot Messages-style requests carrying a messages array.
        try:
            req = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return
        if not isinstance(req, dict) or "messages" not in req:
            return
        messages = req.get("messages") or []
        gid = _group_id(messages)
        gdir = os.path.join(self.capture_dir, gid)
        os.makedirs(gdir, exist_ok=True)
        seq = len([f for f in os.listdir(gdir) if f.endswith(".json")]) + 1
        snapshot = {
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "seq": seq,
            "latency_ms": latency,
            "path": self.path,
            "model": req.get("model"),
            "system": req.get("system"),
            "tools": req.get("tools"),
            "messages": messages,
            "metadata": req.get("metadata"),
            "stream": req.get("stream"),
            "usage": _parse_usage(resp_bytes) if resp_bytes else None,
            "title": _title(messages),
            "error": error,
        }
        path = os.path.join(gdir, f"req-{seq:04d}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, ensure_ascii=False)
        # Tiny group index for the auditor's session list.
        idx = os.path.join(gdir, "_group.json")
        meta = {"group": gid, "title": snapshot["title"], "updated": snapshot["captured_at"]}
        with open(idx, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)


def _default_port(scheme, port):
    return (scheme == "https" and port == 443) or (scheme == "http" and port == 80)


def main():
    ap = argparse.ArgumentParser(description="Claude Code 抓包代理")
    ap.add_argument("--port", type=int, default=7843)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--upstream", default="https://api.anthropic.com",
                    help="真实 API 地址 (默认 https://api.anthropic.com)。"
                         "若你用网关，指向你的网关。")
    ap.add_argument("--capture-dir", default="captures",
                    help="上下文快照的写入目录 (默认 ./captures)")
    args = ap.parse_args()

    u = urlsplit(args.upstream)
    scheme = u.scheme or "https"
    host = u.hostname
    port = u.port or (443 if scheme == "https" else 80)
    cap = os.path.abspath(os.path.expanduser(args.capture_dir))
    os.makedirs(cap, exist_ok=True)

    ProxyHandler.upstream = (scheme, host, port)
    ProxyHandler.capture_dir = cap

    httpd = ThreadingHTTPServer((args.host, args.port), ProxyHandler)
    print("ccaudit proxy — 正在捕获 Claude Code <-> Anthropic 流量")
    print(f"  上游     : {scheme}://{host}:{port}")
    print(f"  捕获目录 : {cap}")
    print(f"  让 Claude Code 走代理: ANTHROPIC_BASE_URL=http://{args.host}:{args.port}")
    print("  (Ctrl-C 停止)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n再见")


if __name__ == "__main__":
    main()
