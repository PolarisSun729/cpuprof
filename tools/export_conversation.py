#!/usr/bin/env python3
"""Export a Claude Code session transcript (.jsonl) to readable Markdown.

Keeps every user prompt and every assistant reply in full; tool calls are shown as one
line each (tool + command/description), tool results are trimmed to a few lines.
System reminders, injected skill bodies and the user's e-mail address are left out.

usage: python tools/export_conversation.py <session.jsonl> [more.jsonl ...] > docs/conversation.md
"""
import json
import re
import sys

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
RESULT_LINES = 12


def clean(text):
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    return EMAIL.sub("<email>", text).strip()


def tool_line(b):
    inp = b.get("input") or {}
    name = b.get("name", "?").replace("mcp__claude_ai_Claude_Docs__", "docs.")
    desc = inp.get("description") or ""
    detail = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("skill") or ""
    if not detail and inp:
        detail = json.dumps(inp, ensure_ascii=False)
    detail = clean(str(detail))
    if len(detail) > 600:
        detail = detail[:600] + " …"
    head = "**%s**%s" % (name, (" (%s)" % desc) if desc else "")
    if "\n" in detail:
        return "%s\n\n```\n%s\n```" % (head, detail)
    return "%s `%s`" % (head, detail) if detail else head


def result_text(b):
    c = b.get("content")
    if isinstance(c, list):
        c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
    lines = clean(str(c or "")).splitlines()
    more = len(lines) - RESULT_LINES
    out = "\n".join(lines[:RESULT_LINES])
    if more > 0:
        out += "\n… (%d more lines)" % more
    return out


def main(paths):
    print("# AI 对话完整导出\n")
    print("Claude Code 会话记录，由 `tools/export_conversation.py` 从原始 transcript 生成。"
          "用户消息与 AI 回复全文保留；工具调用每次一行，工具输出截取前 %d 行。\n" % RESULT_LINES)
    for path in paths:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                t, m = d.get("type"), d.get("message")
                if t not in ("user", "assistant") or not isinstance(m, dict) or d.get("isMeta"):
                    continue
                content = m.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                for b in content or []:
                    bt = b.get("type")
                    if bt == "text":
                        text = clean(b.get("text", ""))
                        if not text or text.startswith("Base directory for this skill") \
                                or text.startswith("<command-") or text.startswith("This session is being continued"):
                            continue
                        if t == "user":
                            print("\n---\n\n## 👤 用户\n\n%s\n" % text)
                        else:
                            print("\n### 🤖 Claude\n\n%s\n" % text)
                    elif bt == "tool_use":
                        print("\n> 🔧 %s\n" % tool_line(b).replace("\n", "\n> "))
                    elif bt == "tool_result":
                        r = result_text(b)
                        if r:
                            print("<details><summary>结果</summary>\n\n```\n%s\n```\n</details>\n" % r.replace("```", "ʼʼʼ"))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
