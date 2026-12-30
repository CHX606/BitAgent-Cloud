"""换模型不用改代码：模型拒绝 Chat Completions 工具调用 / temperature 时自动改走 Responses 或去掉参数。"""

from __future__ import annotations

import asyncio

from agents.model_settings import ModelSettings
import httpx
from openai import AsyncOpenAI, BadRequestError

from bit_agent.llm import compat


def _bad_request(message: str) -> BadRequestError:
    req = httpx.Request("POST", "http://gw/v1/chat/completions")
    return BadRequestError(message, response=httpx.Response(400, request=req), body=None)


class _Fake:
    def __init__(self, name: str, errors: list[Exception]) -> None:
        self.name, self.errors, self.calls = name, errors, []

    async def get_response(self, system_instructions, input, settings, *args, **kwargs):  # noqa: A002, ANN001, ANN201
        self.calls.append(settings.temperature)
        if self.errors:
            raise self.errors.pop(0)
        return self.name


def _model(chat_errors, resp_errors, api="auto"):  # noqa: ANN001, ANN202
    compat.reset_learned()
    m = compat.AdaptiveAgentModel("m1", AsyncOpenAI(api_key="x", base_url="http://gw/v1"), api=api)
    m._chat, m._responses = _Fake("chat", chat_errors), _Fake("responses", resp_errors)
    return m


def _ask(m):  # noqa: ANN001, ANN202
    return asyncio.run(m.get_response(None, "hi", ModelSettings(temperature=0.0), [], None, [], None))


def test_switches_to_responses_and_remembers() -> None:
    m = _model([_bad_request("Function tools ... not supported in /v1/chat/completions. use /v1/responses")], [])
    assert _ask(m) == "responses"
    assert _ask(m) == "responses" and len(m._chat.calls) == 1  # 记住了，不再先试一次 chat


def test_drops_temperature_and_remembers() -> None:
    m = _model([_bad_request("Unsupported value: 'temperature' does not support 0 with this model.")], [])
    assert _ask(m) == "chat" and m._chat.calls == [0.0, None]
    assert _ask(m) == "chat" and m._chat.calls[-1] is None


def test_other_errors_are_not_swallowed() -> None:
    m = _model([_bad_request("context length exceeded")], [])
    try:
        _ask(m)
    except BadRequestError:
        pass
    else:
        raise AssertionError("应照实抛出")
    assert len(m._chat.calls) == 1 and not m._responses.calls


def test_fixed_api_is_respected() -> None:
    m = _model([_bad_request("use /v1/responses")], [], api="chat_completions")
    try:
        _ask(m)
    except BadRequestError:
        pass
    assert not m._responses.calls


def test_concurrent_first_calls_all_recover() -> None:
    """4 个任务同时第一次调用、都被拒：先学到的那个不能让其余 3 个直接失败。"""
    compat.reset_learned()
    client = AsyncOpenAI(api_key="x", base_url="http://gw/v1")
    models = []
    for _ in range(4):
        m = compat.AdaptiveAgentModel("m1", client, api="auto")
        m._chat, m._responses = _Fake("chat", [_bad_request("Use 'max_completion_tokens' instead.")]), _Fake("responses", [])
        models.append(m)

    async def all_at_once():  # noqa: ANN202
        return await asyncio.gather(*(
            m.get_response(None, "hi", ModelSettings(temperature=0.0), [], None, [], None) for m in models))

    # 让 4 个请求都先发出 chat 再失败：模拟真实并发
    async def slow_chat(self, *a, **k):  # noqa: ANN001, ANN202
        self.calls.append("chat")
        await asyncio.sleep(0.01)
        raise _bad_request("Use 'max_completion_tokens' instead.")

    for m in models:
        m._chat.get_response = slow_chat.__get__(m._chat)
    assert asyncio.run(all_at_once()) == ["responses"] * 4


def test_responses_requests_carry_a_stable_cache_key() -> None:
    """经网关时 SDK 不带缓存键，缓存永远不命中：Responses 请求按系统提示带固定键，Chat 请求不加（有的网关不认）。"""
    seen: list[dict] = []

    class _Rec(_Fake):
        async def get_response(self, system_instructions, input, settings, *args, **kwargs):  # noqa: A002, ANN001, ANN201
            seen.append(dict(settings.extra_args or {}))
            return self.name

    m = _model([], [], api="responses")
    m._responses = _Rec("responses", [])
    for _ in range(2):
        asyncio.run(m.get_response("系统提示 A", "hi", ModelSettings(), [], None, [], None))
    asyncio.run(m.get_response("系统提示 B", "hi", ModelSettings(), [], None, [], None))
    keys = [s["prompt_cache_key"] for s in seen]
    assert keys[0] == keys[1] != keys[2]

    c = _model([], [], api="chat_completions")
    c._chat = _Rec("chat", [])
    asyncio.run(c.get_response("系统提示 A", "hi", ModelSettings(), [], None, [], None))
    assert "prompt_cache_key" not in seen[-1]


_CUT = "Responses stream ended with terminal event `response.incomplete`. status=incomplete; incomplete_details=IncompleteDetails(reason=%r)."


def test_half_finished_answer_is_asked_again(monkeypatch) -> None:  # noqa: ANN001
    waits: list[float] = []

    async def no_sleep(s: float) -> None:
        waits.append(s)

    monkeypatch.setattr(compat.asyncio, "sleep", no_sleep)
    m = _model([RuntimeError(_CUT % "max_messages"), RuntimeError(_CUT % "max_messages")], [])
    assert _ask(m) == "chat" and waits == [2.0, 6.0]

    # 写满输出上限：原样重问没有用，直接报错，并给出人能看懂的说明
    waits.clear()
    err = RuntimeError(_CUT % "max_output_tokens")
    try:
        _ask(_model([err], []))
        raise AssertionError("应当报错")
    except RuntimeError as exc:
        assert exc is err and waits == []
    assert "拆小" in compat.readable_error(err)


def test_readable_error_hides_technical_noise() -> None:
    from openai import APIConnectionError

    assert "模型服务" in compat.readable_error(RuntimeError(_CUT % "max_messages"))
    assert compat.readable_error(APIConnectionError(request=httpx.Request("POST", "http://gw"))).startswith("连不上模型服务")
    assert compat.readable_error(ValueError("负责人不存在")) == "负责人不存在"
