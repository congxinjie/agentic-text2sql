# -*- coding: utf-8 -*-
"""LLM 客户端(纯标准库, 不 import text2sql): API Key 读取 / 通用对话 / JSON 解析重试。

由 text2sql.py 薄包装后重导出; 包装层动态读取 text2sql 的 BASE_URL/MODEL/LOG,
并始终把 text2sql.llm_chat 作为 chat_fn 传入, 保证评测/CI 的 monkeypatch 桩不失效。
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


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
             model: str = "deepseek-v4-flash", logger=None) -> str:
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
            # M9: 空返回是野外最难发现的问题, 必须记 WARNING(不改行为: 仍返回空串)
            if isinstance(content, str) and not content.strip():
                _warn(logger, "[LLM 空返回] 模型返回空内容: model=%s max_tokens=%d 提示长度=%d",
                            model, max_tokens, len(user))
            return content.strip()
        except urllib.error.HTTPError as e:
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


def llm_json(system: str, user: str, api_key: str, max_tokens: int = 2000, *,
             chat_fn=None, base_url: str = "https://api.deepseek.com",
             model: str = "deepseek-v4-flash", logger=None) -> dict:
    """要求 LLM 输出 JSON 对象; 解析失败或非对象时带错误信息重试一次。"""
    chat = chat_fn or llm_chat
    for attempt in range(2):
        if chat is llm_chat:
            raw = chat(system, user, api_key, max_tokens=max_tokens,
                       base_url=base_url, model=model, logger=logger)
        else:
            raw = chat(system, user, api_key, max_tokens=max_tokens)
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
