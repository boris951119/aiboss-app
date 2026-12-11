"""统一模型调用层：封装 local/cloud LLM 与本地 embedding。

上层模块只调用本模块的 chat() / embed()，不感知具体 provider。
"""
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
MODELS_CONFIG = PROJECT_ROOT / "config" / "models.yaml"

# 显式写明上下文长度，不依赖 Ollama 各版本的默认值。
# 中文在 qwen 的词表里大约 1 字 = 1 token：一份 1800 字简历 + 抽取指令约
# 2500 token，一篇 JD 更短，4096 足够。调到 8192 实测反而更慢——
# KV cache 翻倍后统一内存吃紧，单条抽取从 40 秒掉到 4 分钟，得不偿失。
OLLAMA_NUM_CTX = 4096

# 单次调用上限。14B 在本机正常情况：单条 JD 抽取 15-40 秒，
# 整份简历抽取 1-4 分钟（最长的一次）。240 秒够用；
# 再长只会让"模型卡住"时白等，判断不了是慢还是死。
LLM_TIMEOUT = 240.0

# 流式读取时**两次收到字节之间**的容忍上限。
#
# 流式的意义是"模型吐一个字就能看一眼用户点没点暂停"，可它挡不住模型
# 首 token 之前的沉默：那段时间一个字节都没有，`iter_lines()` 就卡在
# 网络读上。所以 read 超时这数值就是「点暂停后最坏要等多久」。
# 实测 14B 首 token 5-15 秒，给 90 秒留足余量；超过 90 秒没吐字节，
# 本来也等于卡死，宁可当超时重试，也不要静静挂 240 秒。
STREAM_READ_TIMEOUT = 90.0


def _stream_timeout() -> httpx.Timeout:
    return httpx.Timeout(LLM_TIMEOUT, read=STREAM_READ_TIMEOUT)


def _load_config() -> dict:
    import yaml
    with open(MODELS_CONFIG, encoding="utf-8") as f:
        return yaml.safe_load(f)


class LLMError(Exception):
    """LLM 调用失败"""


class LLMCancelled(BaseException):
    """用户中途叫停（暂停/停止），不是模型出错。

    故意不继承 Exception：上游到处是 `except Exception: 这张卡跳过、继续`
    ——那是把"模型判不出来"当失败继续跑；取消被那些分支吞掉，就会变成
    "点了暂停，程序还在往下投"。让它穿过所有 `except Exception`，
    只在 cdp_run 主流程显式接住。

    也**不能**继承 Exception 后再靠上层小心透传：调用链有 5 层
    （tagjudge → tags → llm），漏一层就出事，靠"记得"不可靠。
    """


# 取消钩子：由调用方（cdp_run）注册，返回 True = 现在就该停。
# 每次读流都会问一次，代价是 stat 一个文件。
_cancel_check: Callable[[], bool] | None = None
_cancel_polled = 0.0
CANCEL_POLL_SEC = 0.2


def set_cancel_check(fn: Callable[[], bool] | None) -> None:
    """注册/清除取消判定。传 None 清除（比如单测或一次性脚本）。"""
    global _cancel_check, _cancel_polled
    _cancel_check = fn
    _cancel_polled = 0.0


def _poll_cancel() -> None:
    """节流地问一次"要不要停"，命中就抛。

    节流不是抠性能而是必要：Ollama 一个 token 一行，一次 1500 token 的
    抽取会走到这里 1500 次，不解流就是 1500 次文件 stat。
    """
    global _cancel_polled
    if _cancel_check is None:
        return
    now = time.monotonic()
    if now - _cancel_polled < CANCEL_POLL_SEC:
        return
    _cancel_polled = now
    try:
        if _cancel_check():
            raise LLMCancelled("用户叫停")
    except LLMCancelled:
        raise
    except Exception:  # noqa: BLE001
        # 钩子自己坏了不该把投递带崩：当成"没叫停"，下一拍再问。
        logger.warning("取消钩子异常，本轮忽略", exc_info=True)


class LLMClient:
    def __init__(self, config: dict | None = None):
        self.config = config or _load_config()

    def _provider_config(self, provider: str | None = None) -> dict:
        p = provider or self.config.get("provider", "local")
        if p not in ("local", "cloud"):
            raise LLMError(f"未知 provider: {p}")
        cfg = self.config.get(p, {})
        if not cfg.get("base_url") or not cfg.get("model"):
            raise LLMError(f"provider {p} 配置不完整")
        return cfg

    def chat(
        self,
        messages: list[dict],
        response_format: str = "json",
        temperature: float = 0.1,
        max_retries: int = 1,
        model: BaseModel | None = None,
    ) -> dict | str:
        """调用生成模型。

        Args:
            messages: OpenAI 格式消息列表
            response_format: "json" 要求返回 JSON，否则为 "text"
            temperature: 采样温度
            max_retries: JSON 解析失败时的重试次数
            model: 可选 Pydantic 模型，传入则做结构校验

        Returns:
            response_format=json 时返回 dict；否则返回 str
        """
        providers = [self.config.get("provider", "local")]
        if self.config.get("fallback_to_local") and providers[0] == "cloud":
            providers.append("local")

        last_error = None
        for provider in providers:
            try:
                cfg = self._provider_config(provider)
                result = self._chat_once(cfg, messages, response_format, temperature)
                content = result["choices"][0]["message"]["content"]

                if response_format == "json":
                    content = self._clean_json(content)
                    for attempt in range(max_retries + 1):
                        try:
                            data = json.loads(content)
                            if model is not None:
                                data = model(**data).model_dump()
                            return data
                        except (json.JSONDecodeError, ValidationError) as e:
                            last_error = e
                            logger.warning("JSON 解析失败 (%s/%s): %s", attempt + 1, max_retries + 1, e)
                            if attempt < max_retries:
                                result = self._chat_once(cfg, messages, response_format, temperature)
                                content = self._clean_json(result["choices"][0]["message"]["content"])
                    raise LLMError(f"JSON 解析重试 {max_retries} 次后仍失败: {last_error}")
                return content

            except LLMCancelled:
                # 叫停不是"这个 provider 挂了"：不要重试、不要回退到 cloud，
                # 那是把用户按下的暂停又变成一次新调用。
                logger.info("用户叫停，中断本次模型调用（provider=%s）", provider)
                raise
            except LLMError as e:
                last_error = e
                logger.warning("provider=%s 调用失败: %s", provider, e)
                if provider == "cloud" and self.config.get("fallback_to_local"):
                    logger.info("回退到 local provider")
                    continue
                raise
            except httpx.HTTPError as e:
                last_error = e
                logger.warning("provider=%s HTTP 错误: %s", provider, e)
                if provider == "cloud" and self.config.get("fallback_to_local"):
                    continue
                raise LLMError(f"LLM 调用失败: {e}") from e

        raise LLMError(f"所有 provider 均失败: {last_error}")

    def _chat_once(self, cfg: dict, messages: list[dict], response_format: str, temperature: float) -> dict:
        base = (cfg.get("base_url") or "").rstrip("/")
        is_ollama = "11434" in base or cfg.get("api_key") == "ollama"

        if is_ollama:
            # 走 Ollama 原生接口，关键在 think=False：
            # qwen3 默认开启思考，会先生成几百字内部推理再吐结果——
            # 同一个 JD 抽取任务实测 165s（思考）vs 14s（不思考），
            # 而且思考内容一抖动，结论就跟着变，导致同一输入判断不一致。
            #
            # num_ctx 显式给：不依赖版本默认值，也避免有人调大后把内存拖垮。
            #
            # stream=True 不是为了省时间，是为了**能被叫停**：非流式是一整块
            # 响应，请求发出去就只能干等（实测点暂停后还跑了 145 秒），
            # 流式每来一个 token 都是一次可以回头看"用户点没点暂停"的机会。
            url = base.replace("/v1", "") + "/api/chat"
            payload = {
                "model": cfg["model"],
                "messages": messages,
                "stream": True,
                "think": False,
                "options": {"temperature": temperature, "num_ctx": OLLAMA_NUM_CTX},
            }
            if response_format == "json":
                payload["format"] = "json"
            parts: list[str] = []
            with httpx.Client(timeout=_stream_timeout()) as client:
                with client.stream("POST", url, json=payload) as resp:
                    resp.raise_for_status()
                    for line in resp.iter_lines():
                        _poll_cancel()
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        piece = (obj.get("message") or {}).get("content") or ""
                        if piece:
                            parts.append(piece)
                        if obj.get("done"):
                            break
            # 统一成 OpenAI 结构，下游无需改动
            return {"choices": [{"message": {"content": "".join(parts)}}]}

        payload = {
            "model": cfg["model"],
            "messages": messages,
            "stream": True,
            "options": {"temperature": temperature},
        }
        if response_format == "json":
            payload["format"] = "json"

        url = cfg["base_url"].rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        api_key = cfg.get("api_key", "")
        if api_key and api_key != "ollama":
            headers["Authorization"] = f"Bearer {api_key}"

        parts = []
        with httpx.Client(timeout=_stream_timeout()) as client:
            with client.stream("POST", url, json=payload, headers=headers) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    _poll_cancel()
                    line = line.strip()
                    # SSE：空行是分隔符，`data: [DONE]` 是结束标记。
                    if not line.startswith("data:"):
                        continue
                    chunk = line[5:].strip()
                    if chunk == "[DONE]":
                        break
                    if not chunk:
                        continue
                    try:
                        obj = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    delta = (((obj.get("choices") or [{}])[0].get("delta")
                              or {}).get("content") or "")
                    if delta:
                        parts.append(delta)
        return {"choices": [{"message": {"content": "".join(parts)}}]}

    @staticmethod
    def _clean_json(content: str) -> str:
        """去掉模型可能输出的 markdown 代码块包裹。"""
        content = content.strip()
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
        return content.strip()

    def embed(self, texts: list[str]) -> list[list[float]]:
        """用本地 bge-m3 生成 embedding，不切换 provider。"""
        cfg = self.config.get("embedding", {})
        base_url = cfg.get("base_url", "http://127.0.0.1:11434/v1")
        model = cfg.get("model", "bge-m3")

        url = base_url.rstrip("/") + "/embeddings"
        with httpx.Client(timeout=120.0) as client:
            resp = client.post(url, json={"model": model, "input": texts})
            resp.raise_for_status()
            data = resp.json()

        # OpenAI 兼容格式: {"data": [{"embedding": [...]}, ...]}
        items = sorted(data["data"], key=lambda x: x.get("index", 0))
        return [item["embedding"] for item in items]


# 模块级单例，供其他模块直接导入使用
_client: LLMClient | None = None


def get_client() -> LLMClient:
    global _client
    if _client is None:
        _client = LLMClient()
    return _client


def reset() -> None:
    """丢弃缓存的客户端，下次调用重新读 models.yaml。

    页面改完配置必须调它：单例是启动时按旧配置建的，
    不重置就会出现"保存成功、实际还在用旧模型"。
    """
    global _client
    _client = None


def chat(*args, **kwargs):
    return get_client().chat(*args, **kwargs)


def embed(*args, **kwargs):
    return get_client().embed(*args, **kwargs)
