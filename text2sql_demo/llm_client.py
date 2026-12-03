# -*- coding: utf-8 -*-
"""LLM 客户端(纯标准库, 不 import text2sql): API Key 读取 / 通用对话 / JSON 解析重试。

由 text2sql.py 薄包装后重导出; 包装层动态读取 text2sql 的 BASE_URL/MODEL/LOG,
并始终把 text2sql.llm_chat 作为 chat_fn 传入, 保证评测/CI 的 monkeypatch 桩不失效。
"""
import inspect
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

_USAGE = threading.local()
_USAGE_KEYS = ("calls", "prompt_tokens", "completion_tokens", "total_tokens")


def _new_usage() -> dict:
    return {k: 0 for k in _USAGE_KEYS}


def begin_usage() -> dict:
    """开始当前线程的一次统计(支持嵌套: 子 Agent 结束后自动并入父级)。"""
    stack = getattr(_USAGE, "stack", None)
    if stack is None:
        stack = []
        _USAGE.stack = stack
    sink = _new_usage()
    stack.append(sink)
    return sink


def end_usage() -> dict:
    """结束当前线程统计并返回快照; 有父级时把本次用量并入父级。"""
    stack = getattr(_USAGE, "stack", None)
    if not stack:
        return _new_usage()
    done = stack.pop()
    if stack:
        for k in _USAGE_KEYS:
            stack[-1][k] += int(done.get(k) or 0)
    return {k: int(done.get(k) or 0) for k in _USAGE_KEYS}


def usage_snapshot() -> dict:
    stack = getattr(_USAGE, "stack", None)
    if not stack:
        return _new_usage()
    return {k: int(stack[-1].get(k) or 0) for k in _USAGE_KEYS}


def record_usage(usage: dict | None):
    """记录一次调用的用量(供 llm_chat 内部以及自定义 chat_fn/测试模拟 provider 使用)。"""
    stack = getattr(_USAGE, "stack", None)
    if not stack:
        return
    sink = stack[-1]
    sink["calls"] += 1
    if isinstance(usage, dict):
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            sink[k] += int(usage.get(k) or 0)


def _warn(logger, msg, *args):
    if logger is not None:
        logger.warning(msg, *args)


def load_api_key(env_dir: Path | None = None) -> str:
    env = os.environ.get("LLM_API_KEY")
    if env:
        return env
    base = Path(env_dir) if env_dir is not None else Path(__file__).resolve().parent
    env_file = base / ".env.local"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("LLM_API_KEY="):
                return line.split("=", 1)[1].strip()
    print("[错误] 未找到 LLM_API_KEY。请在环境变量或 .env.local 中配置。", file=sys.stderr)
    sys.exit(1)


def llm_chat(system: str, user: str, api_key: str, max_tokens: int = 1500, *,
             base_url: str = "https://api.deepseek.com",
             model: str = "deepseek-v4-flash", logger=None,
             response_format: dict | None = None) -> str:
    """调用 OpenAI 兼容接口, 返回文本。M3.7: 超时/连接/429/5xx 指数退避重试(纯调用层, 不动状态机)。"""
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if response_format is not None:
        payload["response_format"] = response_format
    retryable_http = {429, 500, 502, 503, 504}
    max_attempts = 3
    for attempt in range(max_attempts):
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.load(resp)
            try:
                content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError) as e:
                raise RuntimeError(f"LLM 响应格式异常: {str(data)[:300]}") from e
            if content is None:
                content = ""
            record_usage(data.get("usage") or {})
            # M9: 空返回是野外最难发现的问题, 必须记 WARNING(不改行为: 仍返回空串)
            if isinstance(content, str) and not content.strip():
                _warn(logger, "[LLM 空返回] 模型返回空内容: model=%s max_tokens=%d 提示长度=%d",
                            model, max_tokens, len(user))
            return content.strip()
        except urllib.error.HTTPError as e:
            if e.code in (400, 422) and "response_format" in payload:
                # 某些第三方兼容网关不支持 response_format: 去掉后立即降级重试一次
                payload.pop("response_format", None)
                _warn(logger, "[LLM 降级] HTTP %d 不支持 response_format, 已去掉并立即重试", e.code)
                continue
            if e.code in retryable_http and attempt < max_attempts - 1:
                delay = 1.5 * (2 ** attempt)  # 1.5s / 3s 退避
                _warn(logger, "[LLM 重试] HTTP %d, 第 %d/%d 次尝试失败, %.1fs 后退避重试",
                            e.code, attempt + 1, max_attempts, delay)
                time.sleep(delay)
                continue
            body = e.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(f"LLM API HTTP {e.code}: {body}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < max_attempts - 1:
                delay = 1.5 * (2 ** attempt)
                _warn(logger, "[LLM 重试] 连接异常 %s, 第 %d/%d 次尝试失败, %.1fs 后退避重试",
                            type(e).__name__, attempt + 1, max_attempts, delay)
                time.sleep(delay)
                continue
            reason = getattr(e, "reason", e)
            raise RuntimeError(f"LLM API 连接失败: {reason}") from e


def extract_json(text: str):
    """从 LLM 输出中提取 JSON(容忍 markdown 代码块和前后杂讯)。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", t, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    raise ValueError(f"LLM 返回无法解析为 JSON: {text[:200]!r}")


def _accepts_response_format(chat) -> bool:
    """未知 chat_fn 只在显式声明 response_format 或 **kwargs 时才传, 避免 TypeError。"""
    try:
        params = inspect.signature(chat).parameters
    except (TypeError, ValueError):
        return False
    if "response_format" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def llm_json(system: str, user: str, api_key: str, max_tokens: int = 2000, *,
             chat_fn=None, base_url: str = "https://api.deepseek.com",
             model: str = "deepseek-v4-flash", logger=None,
             use_json_mode: bool = True) -> dict:
    """要求 LLM 输出 JSON 对象; 解析失败或非对象时带错误信息重试一次。"""
    chat = chat_fn or llm_chat
    response_format = ({"type": "json_object"}
                       if use_json_mode and _accepts_response_format(chat) else None)
    for attempt in range(2):
        kwargs = {"max_tokens": max_tokens}
        if chat is llm_chat:
            kwargs.update(base_url=base_url, model=model, logger=logger)
        if response_format is not None:
            kwargs["response_format"] = response_format
        raw = chat(system, user, api_key, **kwargs)
        try:
            data = extract_json(raw)
            if not isinstance(data, dict):
                raise ValueError(f"LLM 返回了 JSON 但类型是 {type(data).__name__}, 需要对象")
            return data
        except ValueError as e:
            if attempt == 0:
                _warn(logger, "[LLM JSON 解析失败] 带错误信息重试一次: %s", str(e)[:160])
                user = (f"{user}\n\n[系统] 你上次的输出无法解析为合法 JSON 对象(可能被截断): {e}\n"
                        f"上次输出(开头200字符): {raw[:200]}\n"
                        f"请重新输出一个【完整】的 JSON 对象。务必精简内容、不要多余文字、不要 markdown 代码块。")
                continue
            raise
    raise ValueError("LLM JSON 解析失败(重试后仍失败)")
