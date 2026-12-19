#!/usr/bin/env python3
"""Local Claude stream fixture. No model, tools, prompt logging or network."""

import json
import sys
import time


def emit(**record):
    print(json.dumps(record, ensure_ascii=False), flush=True)


def preview(text):
    emit(type="stream_event", event={
        "type": "content_block_delta", "delta": {"type": "text_delta", "text": text},
    })


if __name__ == "__main__":
    if "--include-partial-messages" not in sys.argv:
        sys.exit("Use only as CLAUDE_BIN for the Feishu P0 rehearsal.")
    prompt = sys.stdin.read()
    question = prompt.partition("用户消息：")[2].split("\n", 1)[0]
    mode = question.split()[-1] if question else ""
    answer = "测试完成"
    if mode in {"慢", "失败", "长", "超时"}:
        preview("测试中")
        time.sleep(2)
        preview("…")
        if mode == "失败":
            sys.exit(1)
        if mode == "长":
            emit(type="user", message={"content": [
                {"type": "tool_result", "content": "TOOL_ONLY" + "x" * 1_200_000},
            ]})
            answer = "甲" * 3500 + "乙" * 3500 + "终"
        else:
            time.sleep(60 if mode == "超时" else 15)
    elif mode == "历史":
        history = prompt.partition("聊天历史摘录（")[2]
        answer = "标记 " + "".join("1" if m in history else "0" for m in ("样本甲", "样本乙", "样本丙"))
    emit(type="result", subtype="success", result=answer)
