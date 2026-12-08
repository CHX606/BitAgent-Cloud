"""BitAgent Cloud 统一同步 OpenAI 兼容模型客户端配置。"""

from __future__ import annotations

from functools import lru_cache
import os

from openai import OpenAI, Timeout

from bit_agent.cloud.paths import load_cloud_env

load_cloud_env()

MODEL_APIS = ("responses", "chat_completions")
DEFAULT_CONNECT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_RETRIES = 2
AUX_MODEL_ENV = "AUX_MODEL_NAME"


def _number(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        return default
    return min(max(value, low), high)


def model_timeout() -> Timeout:
    connect = _number("MODEL_CONNECT_TIMEOUT_SECONDS", DEFAULT_CONNECT_TIMEOUT_SECONDS, 1, 120)
    read_s = _number("MODEL_TIMEOUT_SECONDS", 120.0, 10, 600)
    return Timeout(read_s, connect=connect)


def model_max_retries() -> int:
    return int(_number("MODEL_MAX_RETRIES", DEFAULT_MAX_RETRIES, 0, 10))


@lru_cache(maxsize=8)
def _cached_client(api_key: str, base_url: str, connect_timeout: float, max_retries: int) -> OpenAI:
    return OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=Timeout(120.0, connect=connect_timeout),
        max_retries=max_retries,
    )


def get_configuration() -> tuple[OpenAI, str]:
    load_cloud_env()
    api_key = (os.getenv("API_KEY") or "").strip()
    base_url = (os.getenv("BASE_URL") or "").strip()
    model_name = (os.getenv("MODEL_NAME") or os.getenv("MODEL") or "deepseek-flash").strip()
    if not (api_key and base_url and model_name):
        raise RuntimeError("请先配置 API_KEY、BASE_URL 与 MODEL")
    return _cached_client(api_key, base_url, model_timeout().connect, model_max_retries()), model_name


def auxiliary_model_name() -> str:
    return (os.getenv(AUX_MODEL_ENV) or "").strip() or get_configuration()[1]


def model_api() -> str:
    value = (os.getenv("MODEL_API") or "chat_completions").strip().casefold()
    return value if value in MODEL_APIS else "chat_completions"


def __getattr__(name: str):
    if name == "client":
        return get_configuration()[0]
    if name == "model_name":
        return get_configuration()[1]
    raise AttributeError(name)
