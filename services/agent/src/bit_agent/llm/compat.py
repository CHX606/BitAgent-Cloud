"""让 Agent 自动适配不同模型的接口差异，换模型时不用改代码。

新一代推理模型常见的三处不兼容：
- 不接受 temperature=0（只允许默认值）；
- Chat Completions 里不接受 max_tokens；
- Chat Completions 里不能用工具调用，必须走 Responses 接口。

MODEL_API=auto（默认）时先按 Chat Completions 发（兼容只提供这个接口的网关），
模型明确拒绝时自动改走 Responses / 去掉 temperature 重发，并按“网关地址 + 模型名”记住，
之后的请求直接用对的方式，不再多花一次往返。MODEL_API=responses / chat_completions 时固定用对应接口。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import dataclasses
import hashlib
import logging
import os
import threading
from typing import Any

from agents import OpenAIChatCompletionsModel, OpenAIResponsesModel
from agents.model_settings import ModelSettings
from agents.models.interface import Model
from openai import APIConnectionError, APITimeoutError, AsyncOpenAI, AuthenticationError, BadRequestError, RateLimitError

log = logging.getLogger(__name__)
_lock = threading.Lock()
_RESPONSES_ONLY: set[str] = set()
_NO_TEMPERATURE: set[str] = set()


def agent_model_api() -> str:
    value = (os.getenv("MODEL_API") or "auto").strip().casefold()
    return value if value in {"auto", "responses", "chat_completions"} else "auto"


def rejects_temperature(exc: Exception) -> bool:
    text = str(exc).casefold()
    return "temperature" in text and ("unsupported" in text or "not support" in text)


def needs_responses_api(exc: Exception) -> bool:
    text = str(exc).casefold()
    return "/v1/responses" in text or "max_completion_tokens" in text


# 回答半路断掉时，隔几秒原样再问（同一轮对话，前面的进度都在）
FLAKY_WAITS = (2.0, 6.0, 15.0)


def is_flaky(exc: Exception) -> bool:
    """模型服务偶发的“回答没说完就结束了”。写满输出上限的不算：原样重问还是会写满。

    连接失败、限流、5xx 由 OpenAI 客户端自己重试（MODEL_MAX_RETRIES），不在这里重复。"""
    text = str(exc)
    return "ended with terminal event" in text and "max_output_tokens" not in text and "content_filter" not in text


def readable_error(exc: BaseException) -> str:
    """给用户看的失败原因；认不出来的照原样，方便排查。"""
    if isinstance(exc, Exception) and "ended with terminal event" in str(exc):
        if "max_output_tokens" in str(exc):
            return "模型一次回答写得太长被截断了，可以把任务拆小一点再试"
        return "模型服务连续几次返回不完整的回答，可能暂时不稳定，过一会儿再试"
    if isinstance(exc, (APITimeoutError, APIConnectionError)):
        return "连不上模型服务，已经自动重试过；请稍后再试，或联系管理员检查模型网关"
    if isinstance(exc, RateLimitError):
        return "模型服务限流或额度用完了，请稍后再试，或联系管理员"
    if isinstance(exc, AuthenticationError):
        return "模型服务的密钥无效，请联系管理员"
    return str(exc)


def reset_learned() -> None:
    """测试用：清空学到的模型特性。"""
    with _lock:
        _RESPONSES_ONLY.clear()
        _NO_TEMPERATURE.clear()


class AdaptiveAgentModel(Model):
    def __init__(self, model: str, client: AsyncOpenAI, api: str | None = None) -> None:
        self.model = model
        self.api = api or agent_model_api()
        self._key = f"{client.base_url}|{model}"
        self._chat = OpenAIChatCompletionsModel(model=model, openai_client=client)
        self._responses = OpenAIResponsesModel(model=model, openai_client=client)

    def _pick(self) -> Model:
        if self.api == "responses" or (self.api == "auto" and self._key in _RESPONSES_ONLY):
            return self._responses
        return self._chat

    def _settings(self, settings: ModelSettings, model: Model | None = None, system_instructions: str | None = None) -> ModelSettings:
        if settings.temperature is not None and self._key in _NO_TEMPERATURE:
            settings = dataclasses.replace(settings, temperature=None)
        extra = dict(settings.extra_args or {})
        if model is self._responses and system_instructions and "prompt_cache_key" not in extra:
            # SDK 只对官方 OpenAI 地址自动带缓存键；经网关时不带，请求会被分到不同后端，缓存永远不命中。
            # 同样的系统提示用同一个键：同一任务的多轮、同一项目的多个任务都能复用前缀缓存。
            extra["prompt_cache_key"] = "bitagent-" + hashlib.sha1(system_instructions.encode("utf-8")).hexdigest()[:16]
            settings = dataclasses.replace(settings, extra_args=extra)
        return settings

    def _learn(self, exc: BadRequestError, used_chat: bool, settings: ModelSettings) -> bool:
        """从拒绝信息里学到怎么改，返回 True 表示换个方式值得重发。
        并发时别的请求可能已经先学到了同一件事：这次用的还是旧方式，照样要重发（不能因为“已经学过”就放弃）。"""
        with _lock:
            if settings.temperature is not None and rejects_temperature(exc):
                _NO_TEMPERATURE.add(self._key)
                return True
            if used_chat and self.api == "auto" and needs_responses_api(exc):
                _RESPONSES_ONLY.add(self._key)
                return True
        return False

    async def get_response(self, *args: Any, **kwargs: Any):  # noqa: ANN201
        for wait in (*FLAKY_WAITS, None):
            try:
                return await self._ask(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                if wait is None or not is_flaky(exc):
                    raise
                log.warning("模型回答不完整，%s 秒后重试：%s", wait, exc)
                await asyncio.sleep(wait)

    async def _ask(self, system_instructions, input, model_settings, *args: Any, **kwargs: Any):  # noqa: A002, ANN001, ANN202
        for _ in range(3):  # 最多学两样（接口、temperature），第三次还错就照实抛出
            model = self._pick()
            settings = self._settings(model_settings, model, system_instructions)
            try:
                return await model.get_response(system_instructions, input, settings, *args, **kwargs)
            except BadRequestError as exc:
                if not self._learn(exc, model is self._chat, settings):
                    raise
        model = self._pick()
        return await model.get_response(
            system_instructions, input, self._settings(model_settings, model, system_instructions), *args, **kwargs
        )

    async def stream_response(self, system_instructions, input, model_settings, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:  # noqa: A002, ANN001
        model = self._pick()
        async for event in model.stream_response(
            system_instructions, input, self._settings(model_settings, model, system_instructions), *args, **kwargs
        ):
            yield event
