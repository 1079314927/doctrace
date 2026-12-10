"""最小的大模型调用客户端。只负责发请求、收结果，不做任何业务判断。

为什么自己带一份：R2 早期是复用另一个项目里的 `llm_client`，路径写死成
`fastapi-learn/eval`——仓库公开后别人 clone 下来那一步必崩。
这里改成仓库内自带，只依赖 `requests`，不引入额外 SDK。

配置项（都在环境变量里，不写进代码）：
    LLM_API_KEY   必填。DeepSeek 的 key。
    LLM_API_URL   选填。默认 `https://api.deepseek.com/chat/completions`；
                  换兼容 OpenAI 协议的服务时改这个即可。
"""

from __future__ import annotations

import os
import time

import requests

DEFAULT_API_URL = "https://api.deepseek.com/chat/completions"


def chat(
    messages: list[dict],
    model: str = "deepseek-chat",
    temperature: float = 0.3,
    api_key: str | None = None,
    api_url: str | None = None,
    response_format: dict | None = None,
    timeout: int = 120,
) -> str:
    """发一轮对话，返回模型的文本内容。

    读超时/连接断开会重试三次（等 2 秒、4 秒），三次都失败才抛出去——
    网络抖动不该让整批评测中断，但真错了也不能吞掉。
    """
    key = api_key or os.getenv("LLM_API_KEY")
    if not key:
        raise ValueError("LLM_API_KEY 未设置：请先 setx LLM_API_KEY <你的 key>，再开新终端")

    url = api_url or os.getenv("LLM_API_URL") or DEFAULT_API_URL
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if response_format is not None:
        payload["response_format"] = response_format

    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
        except requests.exceptions.HTTPError as exc:
            # 4xx/5xx 里 401（key 错）和 402（没钱）重试也没用，直接抛
            body = ""
            try:
                body = exc.response.text[:300]
            except Exception:
                pass
            raise RuntimeError(f"接口返回 {exc.response.status_code}：{body}") from exc

    raise RuntimeError(f"连不上模型接口（已重试 3 次）：{last_exc}")
