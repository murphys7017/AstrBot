from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from .persona_expression_types import PERSONA_TENDENCY_DIMENSIONS


def persona_response_shape(text: str) -> dict[str, Any]:
    stripped = text.lstrip()
    first_line = stripped.splitlines()[0] if stripped else ""
    return {
        "received_chars": len(text),
        "line_count": len(text.splitlines()),
        "blank_line_count": sum(not line.strip() for line in text.splitlines()),
        "starts_with_json_object": stripped.startswith("{"),
        "starts_with_markdown_fence": stripped.startswith("```"),
        "has_carriage_return": "\r" in text,
        "has_raw_control_chars": any(
            ord(char) < 0x20 and char not in "\n\r\t" for char in text
        ),
        "first_line_length": len(first_line),
    }


def build_persona_segment_stream_prompt(
    *, allowed_actions: Sequence[str], allow_action_only: bool,
) -> str:
    dimensions = ", ".join(PERSONA_TENDENCY_DIMENSIONS)
    action_choices = ", ".join(f'"{action}"' for action in allowed_actions)
    example = "\n".join(
        json.dumps(record, ensure_ascii=False)
        for record in (
            {"record": "header", "turn_action": "reply"},
            {
                "record": "segment_start",
                "actions": [],
                "tendency": dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 0),
            },
            {"record": "speech_delta", "text": "本段要说的话。"},
            {"record": "segment_end"},
            {"record": "finish", "effect_calls": []},
        )
    )
    return (
        "\n\n【本轮输出协议：segment_stream】"
        "只输出逐行 JSONL 记录，不要 Markdown、"
        "代码围栏、解释、空行或协议外文本。每条记录必须完整后再换行。"
        '第一条必须是 {"record":"header","turn_action":"..."}；'
        f"turn_action 必须从 {action_choices} 中选择，并遵守本轮回复规则。"
        '每段依次输出 {"record":"segment_start","actions":[],"tendency":{...}}，'
        "tendency 是可选的辅助情绪提示，缺失或格式不准确时按中性处理；"
        '零到多条 {"record":"speech_delta","text":"本段连续文本"}，'
        '再输出 {"record":"segment_end"}。'
        "若输出 tendency，建议使用八维整数，键为 "
        f"{dimensions}，取值 0 到 10；不应因该字段缺失或格式不准确而中断回复。"
        '最后必须且只能输出 {"record":"finish","effect_calls":[]}。'
        "每个 JSON 对象中的字段名只能出现一次；禁止重复键。"
        "同一 segment 内的 speech_delta 按原文顺序拼接。"
        "每个 segment 都必须包含非空文本：至少输出一条 speech_delta，且拼接后的文本去除首尾空白后不得为空。"
        "禁止只输出动作而没有对应文本的 segment；不要为了动作单独创建 segment。"
        "reply 时输出 Persona segment；silent 时只输出 header 和 finish，不输出 segment。"
        "effect_calls 必须为空；不要调用工具。"
        + (
            "即使调用方允许无语音的动作型回复，此流式协议仍要求每个动作附着在有非空文本的 segment 上。"
            if allow_action_only else "reply 时必须包含非空文本，每个 segment 均必须有非空文本。"
        )
        + "\n以下是完整 JSONL 格式示例；文本、动作和情绪按本轮事实生成，不要复述示例内容：\n"
        + example
        + "\n"
    )

__all__ = ["build_persona_segment_stream_prompt", "persona_response_shape"]
