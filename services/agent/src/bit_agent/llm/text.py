"""不需要工具的单轮文本请求（上下文摘要、记忆提炼），默认通过 Chat Completions 兼容网关执行。"""

from __future__ import annotations

import json
from typing import Any

from bit_agent.llm.client import model_api


def create_text(
    client: Any,
    *,
    model: str,
    instructions: str,
    content: str | list[dict[str, Any]],
    timeout: float,
    api: str | None = None,
) -> str:
    user_payload = (
        content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    )
    if (api or model_api()) == "chat_completions" and hasattr(client, "chat"):
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": instructions},
                {"role": "user", "content": user_payload},
            ],
            timeout=timeout,
        )
        return response.choices[0].message.content or ""
    response = client.responses.create(
        model=model,
        input=[
            {"role": "developer", "content": instructions},
            {"role": "user", "content": content},
        ],
        timeout=timeout,
    )
    return response.output_text
