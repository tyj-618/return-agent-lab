import asyncio
import json
import os


class LLMError(Exception):
    pass


def load_env_file(path=".env"):
    """极简 KEY=VALUE 解析；已存在的环境变量不覆盖。"""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)


class _Client:
    sdk_class = "OpenAI"

    def __init__(self, model=None, base_url=None, api_key=None, timeout=30.0, max_retries=0):
        """重试由 Agent 在剩余时间预算内负责，客户端默认不重试。"""
        api_key = api_key or os.environ.get("OPENAI_API_KEY")
        model = model or os.environ.get("MODEL_NAME")
        base_url = base_url or os.environ.get("OPENAI_BASE_URL") or None
        missing = [
            name for name, value in (("OPENAI_API_KEY", api_key), ("MODEL_NAME", model))
            if not value
        ]
        if missing:
            raise LLMError(f"缺少环境变量：{', '.join(missing)}")

        try:
            import openai
        except ImportError as e:
            raise LLMError("未安装 openai，请先 pip install -r requirements.txt") from e

        self.model = model
        self._openai = openai
        self._client = getattr(openai, self.sdk_class)(
            api_key=api_key, base_url=base_url, timeout=timeout, max_retries=max_retries
        )

    def _options(self, messages, tools, timeout):
        kwargs = {"model": self.model, "messages": messages, "tools": tools}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return kwargs

    @staticmethod
    def _error(exc):
        status = getattr(exc, "status_code", None)
        detail = type(exc).__name__
        if isinstance(status, int):
            detail += f" (HTTP {status})"
        return LLMError(f"模型调用失败：{detail}")


class LLMClient(_Client):
    def chat(self, messages, tools, timeout=None):
        try:
            response = self._client.chat.completions.create(**self._options(messages, tools, timeout))
        except self._openai.OpenAIError as exc:
            raise self._error(exc) from None
        return _normalize(response)


class AsyncLLMClient(_Client):
    sdk_class = "AsyncOpenAI"

    def __init__(self, *args, **kwargs):
        self._loop = asyncio.get_running_loop()
        super().__init__(*args, **kwargs)

    def _check_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("AsyncLLMClient belongs to another event loop")

    async def close(self):
        self._check_loop()
        await self._client.close()

    async def chat(self, messages, tools, timeout=None):
        self._check_loop()
        try:
            response = await self._client.chat.completions.create(**self._options(messages, tools, timeout))
        except self._openai.APITimeoutError:
            raise TimeoutError("模型响应超时") from None
        except self._openai.OpenAIError as exc:
            raise self._error(exc) from None
        return _normalize(response)


def _normalize(response):
    choice = response.choices[0]
    message = choice.message
    tool_calls = []
    for call in message.tool_calls or []:
        raw = call.function.arguments
        item = {"id": call.id, "name": call.function.name, "arguments_raw": raw}
        try:
            item["arguments"] = json.loads(raw or "{}")
        except (json.JSONDecodeError, TypeError):
            item["arguments"] = None
            item["parse_error"] = True
        tool_calls.append(item)

    return {
        "text": message.content,
        "tool_calls": tool_calls,
        "finish_reason": choice.finish_reason,
        "usage": usage_fields(response.usage),
    }


def usage_fields(usage):
    """Retain available totals and included subsets without assuming missing details are zero."""
    def field(obj, name):
        return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)

    result = {key: field(usage, key) for key in ("prompt_tokens", "completion_tokens")}
    for key, group in (("total_tokens", None), ("cached_tokens", "prompt_tokens_details"),
                       ("reasoning_tokens", "completion_tokens_details")):
        value = field(usage, key)
        if value is None and group:
            value = field(field(usage, group), key)
        if value is not None:
            result[key] = value
    return result
