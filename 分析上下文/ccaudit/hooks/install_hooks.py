#!/usr/bin/env python3
"""
ccaudit hook installer
======================

Wires the passive recorder (cc_hook.py) into Claude Code's lifecycle hooks.

By default this only PRINTS the settings snippet so you can paste it yourself —
nothing is modified. Pass --write to merge it into a settings.json.

    python3 install_hooks.py                       # print snippet only
    python3 install_hooks.py --write               # merge into ~/.claude/settings.json
    python3 install_hooks.py --write --project .    # merge into ./.claude/settings.json
    python3 install_hooks.py --uninstall --write    # remove ccaudit hooks

The hook command writes per-session logs into the hooks dir (default:
<this tool>/hooks-log), which `server.py --hooks-dir <dir>` then reads.
"""

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK_SCRIPT = os.path.join(HERE, "cc_hook.py")

# Events we record. Tool events get a "*" matcher so they fire for every tool.
TOOL_EVENTS = ["PreToolUse", "PostToolUse"]
PLAIN_EVENTS = ["SessionStart", "UserPromptSubmit", "UserPromptExpansion",
                "InstructionsLoaded", "PreCompact", "PostCompact",
                "SubagentStop", "SessionEnd"]


def build_hooks(hooks_dir):
    cmd = f'{json.dumps(sys.executable)} {json.dumps(HOOK_SCRIPT)} {json.dumps(hooks_dir)}'
    entry = {"type": "command", "command": cmd, "timeout": 10}
    hooks = {}
    for ev in TOOL_EVENTS:
        hooks[ev] = [{"matcher": "*", "hooks": [entry]}]
    for ev in PLAIN_EVENTS:
        hooks[ev] = [{"hooks": [entry]}]
    return hooks


def _is_ours(hook_entry):
    for h in hook_entry.get("hooks", []):
        if "cc_hook.py" in (h.get("command") or ""):
            return True
    return False


def merge(settings_path, hooks_dir, uninstall=False):
    os.makedirs(os.path.dirname(settings_path), exist_ok=True)
    data = {}
    if os.path.exists(settings_path):
        try:
            with open(settings_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            print(f"! 无法读取已有的 {settings_path}；为避免覆盖已中止。",
                  file=sys.stderr)
            return False
    existing = data.get("hooks") or {}

    if uninstall:
        for ev in list(existing.keys()):
            existing[ev] = [e for e in existing[ev] if not _is_ours(e)]
            if not existing[ev]:
                del existing[ev]
        data["hooks"] = existing
        action = "移除"
    else:
        ours = build_hooks(hooks_dir)
        for ev, entries in ours.items():
            cur = existing.get(ev, [])
            cur = [e for e in cur if not _is_ours(e)]  # replace any prior ccaudit entry
            cur.extend(entries)
            existing[ev] = cur
        data["hooks"] = existing
        action = "安装"

    with open(settings_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    print(f"✓ 已在 {settings_path} 中{action} ccaudit 钩子")
    return True


def main():
    ap = argparse.ArgumentParser(description="把 ccaudit 钩子安装进 Claude Code")
    ap.add_argument("--hooks-dir", default=os.path.join(HERE, "..", "hooks-log"),
                    help="每会话事件日志的写入位置")
    ap.add_argument("--write", action="store_true", help="真正修改 settings.json")
    ap.add_argument("--project", metavar="DIR",
                    help="写到 DIR/.claude/settings.json，而非 ~/.claude")
    ap.add_argument("--uninstall", action="store_true", help="移除 ccaudit 钩子")
    args = ap.parse_args()

    hooks_dir = os.path.abspath(os.path.expanduser(args.hooks_dir))

    if not args.write:
        snippet = {"hooks": build_hooks(hooks_dir)}
        print("# 把下面这段加进你的 Claude Code settings.json "
              "(~/.claude/settings.json 或 .claude/settings.json):\n")
        print(json.dumps(snippet, indent=2, ensure_ascii=False))
        print("\n# 每会话日志会写到:")
        print("#   " + hooks_dir)
        print("# 然后运行:  python3 server.py --hooks-dir " + json.dumps(hooks_dir))
        print("\n# 或给本安装器加 --write 自动并入。")
        return

    if args.project:
        settings_path = os.path.join(os.path.abspath(os.path.expanduser(args.project)),
                                     ".claude", "settings.json")
    else:
        settings_path = os.path.expanduser("~/.claude/settings.json")
    if merge(settings_path, hooks_dir, uninstall=args.uninstall):
        if not args.uninstall:
            os.makedirs(hooks_dir, exist_ok=True)
            print("  日志 ->", hooks_dir)
            print("  审计命令:  python3 server.py --hooks-dir", json.dumps(hooks_dir))


if __name__ == "__main__":
    main()
