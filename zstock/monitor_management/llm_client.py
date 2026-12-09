"""最小的 LLM 调用封装：给一段 prompt，要求模型只回一个固定结构的 JSON。

repo 里没有现成的"调 LLM 拿文本回来"封装，所以这里从零写，接阿里百炼的
OpenAI 兼容接口（.env 里 DASHSCOPE_URL 指向 .../compatible-mode/v1，和
DeepSeek 一样是标准 chat/completions 形状，所以直接复用同一套请求逻辑）。
没配 DASHSCOPE_API_KEY 时，这个脚本仍能跑通整条数据收集链路，只是到
"调用 LLM 分析"这一步会跳过，不是 bug，是没配置。
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是量化交易系统的盘前风控助手。你会收到三类信息：
1. 昨晚计算出的今日调仓目标（持仓、市场灯色、仓位状态）
2. 系统昨晚到现在的运行日志摘要（数据同步、下单桥、Web 后端的报错/警告）
3. 最新的国内外财经快讯

你的任务：判断今天开盘前，有没有值得人现在就看一眼、可能影响交易决策或系统
安全的问题。只看会实际影响今天交易的东西，不要为了找茬硬凑风险。

只输出一个 JSON 对象，不要任何其他文字、不要代码块标记，字段严格如下：
{
  "risk_level": "none" | "low" | "medium" | "high",
  "summary": "一两句话总结今天的情况",
  "issues": ["具体问题1", "具体问题2", ...],
  "recommendation": "给人的具体建议，没有问题就说明一切正常"
}

risk_level 判定参考：
- none: 系统运行正常，调仓目标新鲜可信，没有需要关注的新闻
- low: 有轻微异常（比如个别警告日志）但不影响今天交易
- medium: 有明确问题需要人关注，但还不到必须暂停交易的程度
  （比如调仓目标是几天前的旧数据、下单桥报过错、重大但非直接相关的新闻事件）
- high: 有问题可能导致今天的交易决策错误或系统无法正常下单，建议人工介入后再开盘
"""


class LLMUnavailable(Exception):
    """没配置 key，或请求失败/返回格式不对，调用方应当把这当成"跳过 AI 分析"处理，
    而不是让整个盘前体检脚本崩掉。"""


def _dashscope_config() -> Optional[Dict[str, str]]:
    api_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        return None
    base_url = os.environ.get(
        "DASHSCOPE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ).strip().rstrip("/")
    model = os.environ.get("DASHSCOPE_MODEL", "qwen-max").strip()
    return {"api_key": api_key, "base_url": base_url, "model": model}


def analyze(prompt: str, *, timeout: float = 60.0) -> Dict[str, Any]:
    """调一次阿里百炼 chat completion，解析出固定结构的 JSON。

    没配置 DASHSCOPE_API_KEY、请求失败、或者模型没按格式回复，都抛
    LLMUnavailable，调用方捕获后把"AI 分析"这一步标记为跳过。
    """
    cfg = _dashscope_config()
    if cfg is None:
        raise LLMUnavailable("未配置 DASHSCOPE_API_KEY，跳过 AI 分析")

    try:
        import requests
    except ImportError as e:
        raise LLMUnavailable(f"requests 未安装: {e}") from e

    url = f"{cfg['base_url']}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    body = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        # 2026-12-09 实测：真实输入（几十条新闻+日志摘要）下 1500 token 经常
        # 不够，模型在 issues 数组中间被截断，返回的不是合法 JSON，整次分析
        # 白做。提到 4000，JSON 本身很短，这个上限只是给模型留够把 issues/
        # recommendation 写完整的空间。
        "max_tokens": 4000,
    }
    try:
        resp = requests.post(url, headers=headers, json=body, timeout=timeout)
    except Exception as e:
        raise LLMUnavailable(f"调用 LLM 失败: {e}") from e

    if resp.status_code != 200:
        raise LLMUnavailable(f"LLM 返回 HTTP {resp.status_code}: {resp.text[:300]}")

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except Exception as e:
        raise LLMUnavailable(f"LLM 响应格式不对: {e}") from e

    parsed = _extract_json(content)
    if parsed is None:
        raise LLMUnavailable(f"LLM 没有返回合法 JSON，原文: {content[:300]}")

    risk_level = str(parsed.get("risk_level") or "").lower()
    if risk_level not in {"none", "low", "medium", "high"}:
        raise LLMUnavailable(f"LLM 返回的 risk_level 不合法: {risk_level!r}")

    return {
        "risk_level": risk_level,
        "summary": str(parsed.get("summary") or ""),
        "issues": [str(x) for x in (parsed.get("issues") or [])],
        "recommendation": str(parsed.get("recommendation") or ""),
    }


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """模型有时会把 JSON 包在 ```json ... ``` 里，或者前后带几句废话，尽量兜底。"""
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except Exception:
        return None
