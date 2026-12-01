#!/usr/bin/env python3
"""Drill down from a KG message to its full text in the session JSONL.

Usage: drill.py <hasSourceFile or path> <message URI> [fallback phrase]

The message URI's last segment is the JSONL record id (claude-code `uuid`,
pi `id`, codex payload `id`, cursor `id` or `<session>-L<line>`). Prints that
message in full, the user prompt before it and the next turn after it.
If the id is not found, a distinctive phrase from the KG snippet is used.
"""
import json
import os
import re
import sys
from urllib.parse import unquote

PREFIXES = {
    "/claude-sessions/": "~/.claude/projects/",
    "/pi-sessions/": "~/.pi/agent/sessions/",
    "/codex-sessions/": "~/.codex/sessions/",
    "/cursor-sessions/projects/": "~/.cursor/projects/",
}


def resolve(source_file):
    path = source_file
    for prefix, local in PREFIXES.items():
        if source_file.startswith(prefix):
            path = os.path.expanduser(local + source_file[len(prefix):])
            break
    stem = path.removesuffix(".jsonl")                          # older ingests appended .jsonl
    return stem if not os.path.isfile(path) and os.path.isfile(stem) else path


def turn(d, n):
    """(id, role, text) for a user/assistant turn in any supported format, else None."""
    p = d.get("payload") or {}
    if d.get("type") == "response_item":                        # codex
        if p.get("type") != "message":
            return None
        rid, role, content = p.get("id"), p.get("role"), p.get("content")
    else:                                                       # claude-code, pi, cursor
        m = d.get("message") if isinstance(d.get("message"), dict) else {}
        rid = d.get("uuid") or d.get("id") or m.get("id") or f"-L{n}"
        role, content = m.get("role") or d.get("role"), m.get("content")
    if role not in ("user", "assistant"):
        return None
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
        return None
    text = " ".join(b.get("text") or "" for b in blocks
                    if isinstance(b, dict) and b.get("type") in ("text", "input_text", "output_text"))
    text = re.sub(r"^\s*<timestamp>.*?</timestamp>|</?user_query>", "", text, flags=re.S)  # cursor prompt wrapper
    text = re.sub(r"\s+", " ", text).strip()
    return (rid, role, text) if text else None


def find(path, is_hit):
    prev = hit = nxt = None
    with open(path) as f:
        for n, line in enumerate(f, 1):
            try:
                t = turn(json.loads(line), n)
            except Exception:
                continue
            if not t:
                continue
            if not hit and is_hit(t):
                hit = (n, *t)
                continue
            if t[2].startswith("<"):                            # system/tool wrappers, not people
                continue
            if hit:
                nxt = (n, *t)
                break
            if t[1] == "user":                                  # the prompt behind the message
                prev = (n, *t)
    return prev, hit, nxt


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    path = resolve(sys.argv[1])
    target = unquote(sys.argv[2].rsplit("/", 1)[-1])
    phrase = sys.argv[3].lower() if len(sys.argv) > 3 else None
    if not os.path.isfile(path):
        sys.exit(f"PRUNED: {path} is not on disk; reconstruct from the KG (extractedInSession).")
    prev, hit, nxt = find(path, lambda t: t[0] == target or (t[0].startswith("-L") and target.endswith(t[0])))
    if not hit and phrase:
        prev, hit, nxt = find(path, lambda t: phrase in t[2].lower())
    if not hit:
        sys.exit("message not found in file (id" + (" or phrase" if phrase else "") + ")")
    for tag, item, limit in (("BEFORE", prev, 1500), ("MESSAGE", hit, 6000), ("AFTER", nxt, 1500)):
        if item:
            print(f"-- {tag} [line {item[0]} | {item[2]}]\n{item[3][:limit]}\n")


if __name__ == "__main__":
    main()
