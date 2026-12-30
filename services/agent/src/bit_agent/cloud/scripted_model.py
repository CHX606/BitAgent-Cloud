"""脚本化工具调用模型：按预设脚本逐轮返回工具调用，不访问网络。

用于单元测试与并发压测：把“模型说什么”固定下来，测的是编排器、状态机、账本、
沙箱与调度器在真实数据库与真实 git worktree 上的行为，而不是模型能力。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
import json
import random
import secrets
from typing import Any

from agents import ModelResponse, Usage
from agents.models.interface import Model
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

ScriptStep = tuple[str, dict[str, Any]] | Callable[[Any], tuple[str, dict[str, Any]]]


class ScriptedToolModel(Model):
    """第 i 次调用返回脚本第 i 步的工具调用；脚本用完后返回一段文本作为最终输出。"""

    def __init__(
        self,
        steps: Sequence[ScriptStep],
        *,
        latency_s: tuple[float, float] = (0.0, 0.0),
        tokens_per_call: tuple[int, int] = (800, 120),
        cached_tokens_per_call: int = 0,
        final_text: str = "调查结论：未发现异常。",
        rng: random.Random | None = None,
    ) -> None:
        self.steps = list(steps)
        self.latency_s = latency_s
        self.tokens_per_call = tokens_per_call
        self.cached_tokens_per_call = cached_tokens_per_call
        self.final_text = final_text
        self.calls = 0
        self._rng = rng or random.Random()

    async def get_response(
        self,
        system_instructions: str | None,
        input: Any,
        model_settings: Any,
        tools: Any,
        output_schema: Any,
        handoffs: Any,
        tracing: Any,
        *,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any = None,
    ) -> ModelResponse:
        lo, hi = self.latency_s
        if hi > 0:
            await asyncio.sleep(self._rng.uniform(lo, hi))
        idx = self.calls
        self.calls += 1
        if idx < len(self.steps):
            step = self.steps[idx]
            name, args = step(input) if callable(step) else step
            output: list[Any] = [
                ResponseFunctionToolCall(
                    arguments=args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),  # 字符串原样发出，用来模拟写坏的参数
                    call_id=f"call_{secrets.token_hex(6)}",
                    name=name,
                    type="function_call",
                    id=f"fc_{secrets.token_hex(6)}",
                    status="completed",
                )
            ]
        else:
            output = [
                ResponseOutputMessage(
                    id=f"msg_{secrets.token_hex(6)}",
                    content=[ResponseOutputText(annotations=[], text=self.final_text, type="output_text")],
                    role="assistant",
                    status="completed",
                    type="message",
                )
            ]
        in_tok, out_tok = self.tokens_per_call
        usage = Usage(requests=1, input_tokens=in_tok, output_tokens=out_tok, total_tokens=in_tok + out_tok)
        usage.input_tokens_details.cached_tokens = self.cached_tokens_per_call
        return ModelResponse(output=output, usage=usage, response_id=None)

    def stream_response(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - 不使用流式
        raise NotImplementedError("ScriptedToolModel 只支持非流式调用")
