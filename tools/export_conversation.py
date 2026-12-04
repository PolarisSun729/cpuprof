#!/usr/bin/env python3
"""Export a Claude Code session transcript (.jsonl) to readable Markdown.

Keeps only the dialogue, verbatim: every user message and every assistant reply.
Tool calls, tool output, system reminders, injected skill bodies, task notifications and
interruption markers are left out; the user's e-mail address is masked.

usage: python tools/export_conversation.py [--insert FILE:PREFIX] <session.jsonl> [...] > docs/main_conversation_with_claude.md

--insert FILE:PREFIX  splice FILE (e.g. the design doc's comment threads, which live outside
                      the transcript) in just before the first user message starting with PREFIX
"""
import json
import re
import sys

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def clean(text):
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    return EMAIL.sub("<email>", text).strip()


def main(paths):
    print("# AI 对话完整导出\n")
    print("Claude Code 会话记录，由 `tools/export_conversation.py` 从原始 transcript 生成。"
          "只保留双方对话原文，不含工具调用与工具输出。\n")
    asked = {}   # AskUserQuestion tool_use id -> questions (their answers are dialogue too)
    for path in paths:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                t, m = d.get("type"), d.get("message")
                att = d.get("attachment") or {}
                if t == "attachment" and att.get("type") == "queued_command":
                    say_user(att.get("prompt", ""))       # a message sent while Claude was working
                    continue
                if t not in ("user", "assistant") or not isinstance(m, dict) or d.get("isMeta"):
                    continue
                content = m.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                for b in content or []:
                    bt = b.get("type")
                    if bt == "text":
                        (say_user if t == "user" else say_claude)(b.get("text", ""))
                    elif bt == "tool_use" and b.get("name") == "AskUserQuestion":
                        asked[b.get("id")] = (b.get("input") or {}).get("questions", [])
                    elif bt == "tool_result" and b.get("tool_use_id") in asked:
                        answer = b.get("content")
                        if isinstance(answer, list):
                            answer = "\n".join(x.get("text", "") for x in answer if isinstance(x, dict))
                        answer = str(answer or "")
                        if "have been answered" not in answer:
                            continue                            # dismissed by the user
                        qs = asked.pop(b.get("tool_use_id"))
                        lines = []
                        for q in qs:
                            lines.append("**%s**" % q.get("question", ""))
                            for o in q.get("options", []):
                                lines.append("- %s: %s" % (o.get("label", ""), o.get("description", "")))
                            lines.append("")
                        say_claude("\n".join(lines))
                        picked = re.findall(r'"([^"]+)"="([^"]*)"', answer)
                        say_user("\n".join("- %s → **%s**" % qa for qa in picked) or answer)


def tidy(text):
    if isinstance(text, list):   # text + image parts
        text = "\n".join(x.get("text", "") if x.get("type") == "text" else "[截图]"
                         for x in text if isinstance(x, dict))
    text = clean(str(text or ""))
    text = re.sub(r"<task-notification>.*?</task-notification>", "", text, flags=re.S)
    text = re.sub(r"\[Request interrupted by user[^\]]*\]", "", text)
    # a paste of an earlier version of this very export would repeat the whole dialogue
    text = re.sub(r"<pasted_content[^>]*>\s*# AI 对话完整导出.*?</pasted_content[^>]*>",
                  "（粘贴了上一版 docs/main_conversation_with_claude.md 的全文，此处省略）", text, flags=re.S)
    text = re.sub(r"</?pasted_content[^>]*>", "", text).strip()
    if text.startswith(("Base directory for this skill", "<command-", "<local-command",
                        "This session is being continued", "<system-reminder>")):
        return ""
    return text


INSERTS = []   # [(prefix, markdown)] spliced in before matching user messages


def say_user(text):
    text = tidy(text)
    for item in list(INSERTS):
        if text.startswith(item[0]):
            print(item[1])
            INSERTS.remove(item)
    if text:
        print("\n---\n\n## 👤 用户\n\n%s\n" % text)


def say_claude(text):
    text = tidy(text)
    if text:
        print("\n### 🤖 Claude\n\n%s\n" % text)

if __name__ == "__main__":
    args = sys.argv[1:]
    while args[:1] == ["--insert"]:
        path, prefix = args[1].split(":", 1)
        with open(path, encoding="utf-8") as f:
            INSERTS.append((prefix, f.read()))
        args = args[2:]
    if not args:
        sys.exit(__doc__)
    main(args)
